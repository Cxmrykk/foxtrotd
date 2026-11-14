"""On-demand VNC viewer for one browser.

The browser always runs on Xvfb. When a viewer is opened from /admin, x11vnc is attached
to the running display and listens on a Unix socket in the browser's run directory. The
manager then serves noVNC and a WebSocket-to-RFB bridge on the browser's viewer port,
behind basic auth (the VNC user and the browser's effective VNC password).
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import logging
import secrets
import shutil
import ssl
import subprocess
import time
from pathlib import Path

import aiohttp
from aiohttp import web

from .errors import Problem

log = logging.getLogger("foxtrotd.viewer")

START_TIMEOUT_S = 10


class Viewer:
    def __init__(self, browser):
        self.b = browser
        self.cfg = browser.cfg
        self.socket = browser.run / "vnc.sock"
        self.lock = asyncio.Lock()  # serialises start() and stop()
        self.proc = None  # x11vnc
        self.runner = None  # the web server on the viewer port
        self.ticket = None  # lets the links made by /admin open the WebSocket without basic auth
        self.clients = set()  # connected viewer WebSockets
        self.idle_since = time.monotonic()

    # ---- state ----------------------------------------------------------------

    @property
    def started(self) -> bool:
        return self.runner is not None or self.proc is not None

    @property
    def running(self) -> bool:
        return self.runner is not None and self.proc is not None and self.proc.returncode is None

    def idle_seconds(self) -> float:
        """Seconds since the last viewer disconnected (or since the start); 0 while one is connected."""
        if self.clients:
            return 0.0
        return time.monotonic() - self.idle_since

    # ---- lifecycle ------------------------------------------------------------

    async def start(self):
        async with self.lock:
            if self.running:
                self.idle_since = time.monotonic()
                return
            await self._stop()
            try:
                await self._start()
            except Problem:
                await self._stop()
                raise
            except Exception as e:  # noqa: BLE001 - any failure is reported to the caller
                log.exception("browser %s: the viewer failed to start", self.b.id)
                await self._stop()
                raise Problem("viewer_failed", f"could not start the viewer: {e}") from None

    async def stop(self):
        async with self.lock:
            await self._stop()

    def _ssl(self):
        if not self.cfg.vnc_tls:
            return None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.cfg.vnc_cert, self.cfg.vnc_key)
        return ctx

    async def _start(self):
        b = self.b
        if not b.display or b.pgid is None or b._log is None:
            raise Problem("browser_not_ready", f"browser is {b.state}")
        tool = self.cfg.x11vnc or shutil.which("x11vnc")
        if not tool:
            raise Problem("viewer_failed", "x11vnc is not installed")
        if not (Path(self.cfg.novnc_www) / "vnc.html").is_file():
            raise Problem("viewer_failed", f"noVNC was not found in {self.cfg.novnc_www}")
        ssl_ctx = self._ssl()

        with contextlib.suppress(OSError):
            self.socket.unlink()
        # No TCP port at all: RFB is only reachable through the Unix socket, whose directory
        # is private to the browser's user. RFB-level security is off; the web port below
        # is the only entry point and it requires basic auth.
        cmd = [tool, "-display", b.display, "-auth", str(b.xauth),
               "-rfbport", "0", "-localhost", "-unixsock", str(self.socket),
               "-forever", "-shared", "-nopw", "-norc", "-quiet"]
        # The process joins the browser's process group, so it dies with the browser.
        # It is not added to b.procs: a viewer that exits must not restart the browser.
        self.proc = await asyncio.create_subprocess_exec(
            *cmd, env=b.x_env(), cwd=str(b.home),
            stdin=subprocess.DEVNULL, stdout=b._log, stderr=b._log,
            process_group=b.pgid, **b._user_kwargs())
        deadline = time.monotonic() + START_TIMEOUT_S
        while not self.socket.exists():
            if self.proc.returncode is not None:
                raise Problem("viewer_failed", "x11vnc exited while starting; see the browser's log")
            if time.monotonic() > deadline:
                raise Problem("viewer_failed", "x11vnc did not open its socket in time")
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.2)  # bind() creates the file a moment before listen()

        app = web.Application()
        app.router.add_get("/", self._index)
        app.router.add_get("/websockify", self._ws)
        app.router.add_get("/{tail:.+}", self._static)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        self.runner = runner
        await web.TCPSite(runner, "0.0.0.0", b.vnc_port, ssl_context=ssl_ctx).start()
        self.ticket = secrets.token_urlsafe(24)
        self.idle_since = time.monotonic()
        log.info("browser %s: viewer started on port %s", b.id, b.vnc_port)

    async def _stop(self):
        """Idempotent; every step can be repeated if a previous call was interrupted."""
        was_started = self.started
        self.ticket = None
        for ws in list(self.clients):
            with contextlib.suppress(Exception):
                await ws.close(code=1001, message=b"the viewer was stopped")
        self.clients.clear()
        if self.runner is not None:
            with contextlib.suppress(Exception):
                await self.runner.cleanup()
            self.runner = None
        if self.proc is not None:
            proc = self.proc
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 3)
                except asyncio.TimeoutError:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await proc.wait()
            self.proc = None
        with contextlib.suppress(OSError):
            self.socket.unlink()
        if was_started:
            log.info("browser %s: viewer stopped", self.b.id)

    # ---- the web server on the viewer port --------------------------------------

    def _authorised(self, request, ticket_ok=False) -> bool:
        if ticket_ok and self.ticket:
            supplied = request.query.get("ticket", "")
            if supplied and hmac.compare_digest(supplied.encode(), self.ticket.encode()):
                return True
        header = request.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:].strip()).decode()
        except (ValueError, UnicodeDecodeError):
            return False
        user, _, password = raw.partition(":")
        # The password is read on every request, so a rotated password applies at once.
        user_ok = hmac.compare_digest(user.encode(), self.cfg.vnc_user.encode())
        password_ok = hmac.compare_digest(password.encode(), self.b.vnc_secret.encode())
        return user_ok and password_ok

    @staticmethod
    def _denied():
        return web.Response(
            status=401, text="A VNC login is required.",
            headers={"WWW-Authenticate": 'Basic realm="foxtrotd viewer"', "Cache-Control": "no-store"})

    async def _index(self, request):
        if not self._authorised(request):
            return self._denied()
        return web.Response(status=302, headers={"Location": "vnc.html?autoconnect=true&resize=scale"})

    async def _static(self, request):
        if not self._authorised(request):
            return self._denied()
        parts = request.match_info["tail"].split("/")
        if any(p in ("", ".", "..") or "\\" in p or "\x00" in p for p in parts):
            return web.Response(status=404, text="not found")
        path = Path(self.cfg.novnc_www).joinpath(*parts)
        if not path.is_file():
            return web.Response(status=404, text="not found")
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    async def _ws(self, request):
        """Bridge one noVNC WebSocket to x11vnc's Unix socket."""
        if not self._authorised(request, ticket_ok=True):
            return self._denied()
        ws = web.WebSocketResponse(protocols=("binary",), heartbeat=30, compress=False)
        await ws.prepare(request)
        try:
            reader, writer = await asyncio.open_unix_connection(str(self.socket))
        except OSError:
            await ws.close(code=1011, message=b"the VNC server is not running")
            return ws
        self.clients.add(ws)

        async def downstream():
            try:
                while True:
                    data = await reader.read(65536)
                    if not data:
                        break
                    await ws.send_bytes(data)
            except (ConnectionError, RuntimeError, OSError):
                pass
            finally:
                with contextlib.suppress(Exception):
                    await ws.close()

        task = asyncio.create_task(downstream())
        try:
            async for m in ws:
                if m.type == aiohttp.WSMsgType.BINARY:
                    writer.write(m.data)
                    await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            self.clients.discard(ws)
            self.idle_since = time.monotonic()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            with contextlib.suppress(Exception):
                writer.close()
        return ws

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import time
import uuid
from collections import deque
from pathlib import Path

from . import PROTOCOL, provision
from .errors import Problem
from .input import Input
from .store import check_name, check_vnc_password

log = logging.getLogger("foxtrotd.browser")

LINE_LIMIT = 256 * 1024 * 1024
MAX_TIMEOUT_MS = 10 * 60 * 1000
INTERNAL_PREFIXES = ("agent", "session", "hello", "chunk")
CREATE_KEYS = {"profile", "screen", "proxy", "prefs", "extensions", "modules",
               "resistFingerprinting", "dialogs", "downloads", "idleTimeoutS", "vnc"}
# KasmVNC also opens a native RFB port. It sits this far above the web port and
# is not published by docker-compose. It has no RFB-level authentication (the
# web client cannot answer a VncAuth challenge), so it must never be published:
# the web port, with basic auth, is the only authenticated entry point.
# (Do not add -localhost to bind it to loopback: together with -interface
# KasmVNC then binds the web port twice and fails with "Address already in use".)
RFB_PORT_OFFSET = 1000


def _read_display(fd: int) -> str:
    """Blocking: read the display number the X server writes to -displayfd."""
    try:
        buf = b""
        while not buf.endswith(b"\n"):
            part = os.read(fd, 64)
            if not part:
                break
            buf += part
        return buf.decode().strip()
    finally:
        os.close(fd)


def _unlock_tree(path: Path):
    """Make every directory below `path` (and `path` itself) accessible, so it can be deleted.
    Symlinks are never followed."""
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
    for root, dirs, _files in os.walk(path):
        for name in dirs:
            full = os.path.join(root, name)
            if not os.path.islink(full):
                with contextlib.suppress(OSError):
                    os.chmod(full, 0o700)


def wipe_tree(path) -> bool:
    """Remove a file or directory tree completely. Blocking; run in an executor.
    Returns True when nothing is left. Symlinks are removed, never followed."""
    path = Path(path)
    if not os.path.lexists(path):
        return True
    if path.is_symlink() or not path.is_dir():
        with contextlib.suppress(OSError):
            path.unlink()
        return not os.path.lexists(path)
    shutil.rmtree(path, ignore_errors=True)
    if os.path.lexists(path):
        # The browser may have left read-only directories behind: open them up and try again.
        _unlock_tree(path)
        shutil.rmtree(path, ignore_errors=True)
    return not os.path.lexists(path)


class AgentLink:
    """Client of the native host's Unix socket; reconnects until closed."""

    def __init__(self, path, on_message, on_down):
        self.path = str(path)
        self.on_message = on_message
        self.on_down = on_down
        self.writer = None
        self.pending = {}
        self.closed = False
        self.task = None

    def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._run())

    async def close(self):
        self.closed = True
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
            self.task = None

    @property
    def connected(self):
        return self.writer is not None

    async def _run(self):
        while not self.closed:
            try:
                reader, writer = await asyncio.open_unix_connection(self.path, limit=LINE_LIMIT)
            except OSError:
                await asyncio.sleep(0.25)
                continue
            self.writer = writer
            try:
                while True:
                    line = await reader.readline()
                    if not line:
                        break
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(msg, dict):
                        self._dispatch(msg)
            except (OSError, ValueError, asyncio.IncompleteReadError) as e:
                log.warning("agent link %s: %s", self.path, e)
            finally:
                self.writer = None
                with contextlib.suppress(Exception):
                    writer.close()
                for fut in self.pending.values():
                    if not fut.done():
                        fut.set_exception(Problem("browser_not_ready", "the browser disconnected"))
                self.pending.clear()
                if not self.closed:
                    self.on_down()
            await asyncio.sleep(0.25)

    def _dispatch(self, msg):
        mid = msg.get("id")
        if mid is None:
            self.on_message(msg)
        elif isinstance(mid, str):
            fut = self.pending.get(mid)
            if fut and not fut.done():
                fut.set_result(msg)

    async def request(self, env: dict, timeout: float) -> dict:
        if not self.writer:
            raise Problem("browser_not_ready", "the agent is not connected")
        rid = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        try:
            # write() is synchronous, so commands leave in the order they arrive.
            self.writer.write(json.dumps({**env, "id": rid}, separators=(",", ":")).encode() + b"\n")
            await self.writer.drain()
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise Problem("timeout", f"no reply to {env.get('type')} in {timeout:.0f} s") from None
        except OSError as e:
            raise Problem("browser_not_ready", str(e)) from None
        finally:
            self.pending.pop(rid, None)


class Session:
    """One WebSocket to one browser."""

    def __init__(self):
        self.id = uuid.uuid4().hex
        self.queue = asyncio.Queue(maxsize=10000)
        self.on_overflow = None

    def push(self, msg: dict):
        try:
            self.queue.put_nowait(msg)
        except asyncio.QueueFull:
            if self.on_overflow:
                self.on_overflow()


class Browser:
    def __init__(self, reg, app: dict, bid: str, spec: dict):
        self.reg = reg
        self.cfg = reg.cfg
        self.store = reg.store
        self.app = app
        self.id = bid
        self.spec = spec
        self.dir = self.store.app_dir(app["name"]) / "browsers" / bid
        self.home = self.dir / "home"
        # Dedicated download directory, outside $HOME. Finished files are served from /admin
        # and the REST API, and are deleted after FOXTROTD_DOWNLOAD_TTL_S seconds.
        self.downloads = self.dir / "downloads"
        self.ephemeral = spec["profile"] is None
        self.profile = self.dir / "profile" if self.ephemeral else self.store.profile_dir(app["name"], spec["profile"])
        self.run = Path(self.cfg.run_dir) / bid
        self.socket = self.run / "agent.sock"
        self.xauth = self.run / "Xauthority"
        self.screen = spec["screen"]
        self.state = "starting"
        self.created = time.time()
        self.last_error = None
        self.last_activity = time.monotonic()
        self.display = None
        self.pgid = None
        self.procs = []
        self.uid = None
        self.vnc_port = None
        self.vnc_password = None  # per-browser override; None means the application's password
        self.hello = None
        self.seq = 0
        self.events = deque(maxlen=self.cfg.event_buffer)
        self.sessions = set()
        self.tab_locks = {}
        self.failures = deque()
        self.lifecycle = asyncio.Lock()  # serialises restart() so two clicks cannot interleave
        self.link = AgentLink(self.socket, self._on_agent, self._on_link_down)
        self.input = Input(self)
        self._task = None
        self._log = None
        self._bg = set()

    # ---- description ----------------------------------------------------------

    @property
    def vnc_secret(self) -> str:
        """The effective VNC password: the browser's own, else the application's."""
        return self.vnc_password or self.app["vncPassword"]

    def info(self) -> dict:
        out = {
            "id": self.id,
            "state": self.state,
            "profile": self.spec["profile"],
            "ephemeral": self.ephemeral,
            "screen": {"width": self.screen[0], "height": self.screen[1]},
            "created": self.created,
            "sessions": len(self.sessions),
            "seq": self.seq,
        }
        if self.last_error:
            out["lastError"] = self.last_error
        if self.vnc_port:
            out["vnc"] = {
                "port": self.vnc_port,
                "scheme": "https" if self.cfg.vnc_tls else "http",
                "username": self.cfg.vnc_user,
                "password": self.vnc_secret,
            }
        return out

    def x_env(self) -> dict:
        return {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(self.home),
            "DISPLAY": self.display or "",
            "XAUTHORITY": str(self.xauth),
        }

    def touch(self):
        self.last_activity = time.monotonic()

    # ---- downloads ------------------------------------------------------------
    # The browser may run under another uid and controls this directory, so nothing
    # here follows symlinks: the directory is opened with O_NOFOLLOW and every entry is
    # handled relative to that file descriptor.
    #
    # Age is measured from st_ctime, not st_mtime: Firefox can stamp a download with the
    # server's Last-Modified time, which would make a fresh file look expired, while the
    # rename of the finished .part file always updates ctime.

    def _downloads_fd(self):
        try:
            return os.open(self.downloads, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return None

    def list_downloads(self) -> list:
        """Finished, unexpired downloads: [{name, size, modified, expires?}]."""
        dfd = self._downloads_fd()
        if dfd is None:
            return []
        ttl = self.cfg.download_ttl_s
        now = time.time()
        out = []
        try:
            for name in sorted(os.listdir(dfd)):
                if name.endswith(".part"):
                    continue  # still being written
                try:
                    name.encode("utf-8")
                except UnicodeEncodeError:
                    continue  # a name that cannot go into a URL or JSON
                try:
                    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if ttl and now - st.st_ctime > ttl:
                    continue
                item = {"name": name, "size": st.st_size, "modified": st.st_mtime}
                if ttl:
                    item["expires"] = st.st_ctime + ttl
                out.append(item)
        finally:
            os.close(dfd)
        return out

    def open_download(self, name):
        """Open a finished, unexpired download. Returns (fd, stat_result); the caller closes fd."""
        def missing():
            return Problem("not_found", "no such download")

        if (not isinstance(name, str) or name in ("", ".", "..") or name != Path(name).name
                or name.endswith(".part") or "\x00" in name):
            raise missing()
        dfd = self._downloads_fd()
        if dfd is None:
            raise missing()
        try:
            # O_NONBLOCK: a FIFO planted by the browser must not hang the manager.
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        except (OSError, ValueError):
            raise missing() from None
        finally:
            os.close(dfd)
        try:
            st = os.fstat(fd)
            ttl = self.cfg.download_ttl_s
            if not stat.S_ISREG(st.st_mode) or (ttl and time.time() - st.st_ctime > ttl):
                raise missing()
        except BaseException:
            os.close(fd)
            raise
        return fd, st

    def purge_downloads(self):
        """Delete downloads (and stale .part files) older than the TTL. Blocking; run in an executor."""
        ttl = self.cfg.download_ttl_s
        if not ttl:
            return
        dfd = self._downloads_fd()
        if dfd is None:
            return
        now = time.time()
        try:
            for name in os.listdir(dfd):
                try:
                    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                    if not stat.S_ISDIR(st.st_mode) and now - st.st_ctime > ttl:
                        os.unlink(name, dir_fd=dfd)
                except OSError:
                    continue
        finally:
            os.close(dfd)

    # ---- events ---------------------------------------------------------------

    def _publish(self, msg: dict):
        target = msg.pop("session", None)
        self.seq += 1
        msg["seq"] = self.seq
        msg["v"] = PROTOCOL
        msg.setdefault("ts", int(time.time() * 1000))
        if target is None:
            self.events.append(msg)  # only broadcast events can be replayed
        for s in list(self.sessions):
            if target is None or s.id == target:
                s.push(msg)

    def _set_state(self, state: str, error=None):
        if error:
            self.last_error = error
        if state == self.state:
            return
        self.state = state
        event = {"type": "browser.state", "state": state}
        if error:
            event["error"] = error
        self._publish(event)

    def _spawn_bg(self, coro):
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    def _on_agent(self, msg: dict):
        if msg.get("type") == "hello":
            self.hello = {k: v for k, v in msg.items() if k not in ("type", "v")}
            self._spawn_bg(self._after_hello())
        self._publish(msg)

    def _on_link_down(self):
        if self.state == "ready":
            self._set_state("starting")

    async def _after_hello(self):
        """Per-browser configuration; runs each time the add-on (re)connects."""
        try:
            proxy = self.spec.get("proxy") or {}
            configure = {
                "type": "agent.configure",
                "dialogs": self.spec["dialogs"],
                "downloads": self.spec["downloads"],
                "proxyAuth": {"username": proxy["username"], "password": proxy.get("password", "")}
                if proxy.get("username") else None,
            }
            await self.agent(configure, 15)
            for module in self.spec["modules"]:
                await self.agent({**module, "type": "module.load", "persist": False}, 30)
            self.failures.clear()
            self._set_state("ready")
        except Problem as e:
            log.error("browser %s: configuration failed: %s %s", self.id, e.code, e.detail)
            self._set_state("starting", f"configuration failed: {e.code}: {e.detail}")

    # ---- processes ------------------------------------------------------------

    def _user_kwargs(self) -> dict:
        if self.uid is None:
            return {}
        return {"user": self.uid, "group": self.uid, "extra_groups": []}

    def _write_kasmpasswd(self):
        """Write $HOME/.kasmpasswd with the effective VNC password (basic auth for the web viewer)."""
        tool = shutil.which("kasmvncpasswd")
        if not tool:
            raise RuntimeError("kasmvncpasswd is not installed")
        (self.home / ".vnc").mkdir(parents=True, exist_ok=True)
        path = self.home / ".kasmpasswd"
        path.unlink(missing_ok=True)  # the tool appends users, so always start clean
        secret = self.vnc_secret
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": str(self.home)}
        try:
            subprocess.run([tool, "-u", self.cfg.vnc_user, "-wo"], input=f"{secret}\n{secret}\n".encode(),
                           env=env, capture_output=True, check=True)
        except subprocess.CalledProcessError as e:
            detail = (e.stderr or e.stdout or b"").decode(errors="replace").strip()
            raise RuntimeError(f"kasmvncpasswd failed: {detail}") from None
        if not path.is_file():
            raise RuntimeError("kasmvncpasswd did not create .kasmpasswd")
        os.chmod(path, 0o600)

    def _provision(self):
        for d in (self.dir, self.home, self.downloads, self.profile, self.run):
            d.mkdir(parents=True, exist_ok=True)
        for d in (self.dir, self.profile, self.run, self.downloads):
            os.chmod(d, 0o700)
        provision.clean_locks(self.profile)
        provision.install_xpi(self.profile, self.cfg.addon_xpi, self.cfg.addon_id)
        for gecko_id, path in self.spec["extensions"]:
            provision.install_xpi(self.profile, path, gecko_id)
        provision.force_rescan(self.profile)
        provision.write_prefs(self.profile, self.home, provision.build_prefs(self.spec, self.downloads))
        provision.write_native_manifest(self.home, self.cfg)
        provision.write_xauthority(self.xauth)
        if self.vnc_port:
            self._write_kasmpasswd()  # runs on every start, so a rotated password applies on restart
        self.socket.unlink(missing_ok=True)
        if self.uid is not None:
            for d in (self.dir, self.profile, self.run):
                provision.chown_tree(d, self.uid)

    async def _spawn(self, cmd, extra_env, pass_fds=(), group=None):
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(self.home),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "XAUTHORITY": str(self.xauth),
            **extra_env,
        }
        if os.environ.get("TZ"):
            env.setdefault("TZ", os.environ["TZ"])
        proc = await asyncio.create_subprocess_exec(
            *cmd, env=env, cwd=str(self.home),
            stdin=subprocess.DEVNULL, stdout=self._log, stderr=self._log,
            pass_fds=pass_fds, process_group=self.pgid if group is None else group,
            **self._user_kwargs())
        self.procs.append(proc)
        return proc

    async def _launch(self):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._provision)
        self._log = open(self.dir / "browser.log", "ab")
        width, height = self.screen
        r_fd, w_fd = os.pipe()
        if self.vnc_port:
            xvnc = self.cfg.xvnc or shutil.which("Xkasmvnc") or shutil.which("Xvnc")
            if not xvnc:
                os.close(r_fd)
                os.close(w_fd)
                raise RuntimeError("KasmVNC is not installed (no Xkasmvnc or Xvnc)")
            cmd = [xvnc, "-displayfd", str(w_fd), "-geometry", f"{width}x{height}", "-depth", "24",
                   # The web client authenticates with basic auth (.kasmpasswd) and cannot answer an
                   # RFB password challenge, so RFB-level security is off. Never publish the RFB port.
                   "-SecurityTypes", "None",
                   "-rfbport", str(self.vnc_port + RFB_PORT_OFFSET),
                   "-websocketPort", str(self.vnc_port),
                   "-httpd", self.cfg.kasm_www,
                   "-interface", "0.0.0.0",
                   "-KasmPasswordFile", str(self.home / ".kasmpasswd"),
                   "-AlwaysShared",
                   "-auth", str(self.xauth), "-nolisten", "tcp"]
            if self.cfg.vnc_tls:
                cmd += ["-sslOnly", "-cert", self.cfg.vnc_cert, "-key", self.cfg.vnc_key]
        else:
            cmd = ["Xvfb", "-displayfd", str(w_fd), "-screen", "0", f"{width}x{height}x24",
                   "-auth", str(self.xauth), "-nolisten", "tcp", "-noreset"]
        try:
            xproc = await self._spawn(cmd, {}, pass_fds=(w_fd,), group=0)
        except BaseException:
            os.close(r_fd)
            raise
        finally:
            os.close(w_fd)
        self.pgid = xproc.pid  # the X server leads the browser's process group
        number = await asyncio.wait_for(loop.run_in_executor(None, _read_display, r_fd), 20)
        if not number.isdigit():
            raise RuntimeError("the X server did not report a display")
        self.display = f":{number}"

        await self._spawn(["openbox", "--config-file", str(self.cfg.openbox_rc), "--sm-disable"],
                          {"DISPLAY": self.display})
        await asyncio.sleep(0.3)
        env = {
            "DISPLAY": self.display,
            "FOXTROTD_SOCKET": str(self.socket),
            "XDG_RUNTIME_DIR": str(self.run),
            "MOZ_CRASHREPORTER_DISABLE": "1",
            "MOZ_ENABLE_WAYLAND": "0",
            "LIBGL_ALWAYS_SOFTWARE": "1",
            **self.cfg.browser_env,
        }
        await self._spawn(["dbus-run-session", "--", self.cfg.librewolf, "--no-remote", "--new-instance",
                           "-profile", str(self.profile)], env)

    async def _wait_any(self):
        waits = [asyncio.create_task(p.wait()) for p in self.procs]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in waits:
                t.cancel()

    async def _kill_procs(self):
        procs, self.procs = self.procs, []
        if self.pgid:
            for sig, grace in ((signal.SIGTERM, 5), (signal.SIGKILL, 2)):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.pgid, sig)
                alive = [p for p in procs if p.returncode is None]
                if alive:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(asyncio.gather(*(p.wait() for p in alive)), grace)
        self.pgid = None
        self.display = None
        self.input.reset()
        if self._log:
            self._log.close()
            self._log = None
        with contextlib.suppress(OSError):
            self.socket.unlink()

    async def _supervise(self):
        while True:
            try:
                await self._launch()
                await self._wait_any()
                error = "a browser process exited"
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - any launch failure counts
                log.exception("browser %s: launch failed", self.id)
                error = f"launch failed: {e}"
            await self._kill_procs()
            now = time.monotonic()
            self.failures.append(now)
            while self.failures and now - self.failures[0] > 60:
                self.failures.popleft()
            if len(self.failures) >= 5:
                self._set_state("crashed", error)
                return
            self._set_state("restarting", error)
            await asyncio.sleep(min(0.5 * 2 ** (len(self.failures) - 1), 8))

    def start(self):
        self.failures.clear()
        self.state = "starting"
        self.touch()
        self.link.start()
        self._task = asyncio.create_task(self._supervise())

    async def stop(self):
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
        await self._kill_procs()
        self._set_state("stopped")

    async def restart(self):
        async with self.lifecycle:
            await self.stop()
            self.start()

    async def destroy(self, wipe_profile: bool = False):
        """Stop the browser and delete everything it left on disk: the working tree (home,
        downloads, ephemeral profile, extensions, log) and the run directory (socket,
        Xauthority). With wipe_profile, a persistent profile is deleted too."""
        async with self.lifecycle:
            await self.stop()
            await self.link.close()
            for task in list(self._bg):
                task.cancel()
            paths = [self.dir, self.run]
            if wipe_profile and not self.ephemeral:
                paths.append(self.profile)
            loop = asyncio.get_running_loop()
            for path in paths:
                clean = await loop.run_in_executor(None, wipe_tree, path)
                if not clean:
                    log.error("browser %s: could not remove everything under %s", self.id, path)

    # ---- commands -------------------------------------------------------------

    async def agent(self, env: dict, timeout: float = 30) -> dict:
        """Internal request to the add-on; raises Problem on an error reply."""
        reply = await self.link.request({"v": PROTOCOL, **env}, timeout)
        if reply.get("type") == "error":
            raise Problem(reply.get("error") or "exception", reply.get("detail") or "")
        return reply

    def _tab_lock(self, tab_id: int) -> asyncio.Lock:
        if len(self.tab_locks) > 256:
            for k in [k for k, v in self.tab_locks.items() if not v.locked()]:
                del self.tab_locks[k]
        return self.tab_locks.setdefault(tab_id, asyncio.Lock())

    async def close_session(self, session_id: str):
        self.touch()
        if self.link.connected:
            with contextlib.suppress(Problem):
                await self.link.request({"v": PROTOCOL, "type": "session.close", "session": session_id}, 10)

    async def command(self, env, session_id=None, allow_blocking=True) -> dict:
        """Run one client envelope; always returns a reply envelope."""
        cid = env.get("id") if isinstance(env, dict) else None
        try:
            if not isinstance(env, dict) or not isinstance(env.get("type"), str):
                raise Problem("bad_request", "an envelope is an object with a string type")
            self.touch()
            reply = await self._route(env, session_id, allow_blocking)
        except Problem as e:
            reply = {"type": "error", "error": e.code, "detail": e.detail}
        except Exception:  # noqa: BLE001
            log.exception("browser %s: command failed", self.id)
            reply = {"type": "error", "error": "internal", "detail": "the manager failed to run this command"}
        reply["v"] = PROTOCOL
        if cid is not None:
            reply["id"] = cid
        return reply

    async def _route(self, env: dict, session_id, allow_blocking: bool) -> dict:
        kind = env["type"]
        if kind.split(".")[0] in INTERNAL_PREFIXES:
            raise Problem("forbidden", f"{kind} is reserved for the manager")
        timeout_ms = env.get("timeoutMs", self.cfg.default_timeout_ms)
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, (int, float)) or not 0 < timeout_ms <= MAX_TIMEOUT_MS:
            raise Problem("bad_request", f"timeoutMs must be between 1 and {MAX_TIMEOUT_MS}")
        if kind == "ext.subscribe" and env.get("blocking") and not allow_blocking:
            raise Problem("bad_request", "blocking subscriptions need a WebSocket session")
        if kind == "browser.info":
            return {"type": "browser.info.result", "browser": self.info()}
        if self.state != "ready":
            raise Problem("browser_not_ready", f"browser is {self.state}")
        if kind.startswith("input."):
            return await self.input.handle(env)

        out = self.store.inline_blobs(self.app["name"], env)
        out["v"] = PROTOCOL
        out["session"] = session_id
        out.pop("id", None)
        wait = timeout_ms / 1000 + 3  # the add-on's own timeout should fire first
        tab_id = env.get("tabId")
        if kind.startswith("page.") and isinstance(tab_id, int):
            async with self._tab_lock(tab_id):  # page.* is ordered per tab
                reply = await self.link.request(out, wait)
        else:
            reply = await self.link.request(out, wait)
        reply = dict(reply)
        reply.pop("id", None)
        if env.get("asBlob") is True and reply.get("type") != "error":
            self.store.externalise(self.app, reply)
        return reply


class Registry:
    """All browsers of all apps."""

    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self.browsers = {}
        self.free_uids = list(range(cfg.uid_base, cfg.uid_base + cfg.uid_count)) if cfg.isolation == "uid" else []
        self.free_vnc = list(range(cfg.vnc_port_base, cfg.vnc_port_base + cfg.vnc_port_count))
        self._reaper = None

    def start(self):
        Path(self.cfg.run_dir).mkdir(parents=True, exist_ok=True)
        self._reaper = asyncio.create_task(self._reap())

    async def shutdown(self):
        if self._reaper:
            self._reaper.cancel()
        # Persistent profiles are kept when the manager shuts down.
        for b in list(self.browsers.values()):
            with contextlib.suppress(Exception):
                await self.destroy(b)

    async def _reap(self):
        loop = asyncio.get_running_loop()
        while True:
            await asyncio.sleep(5)
            now = time.monotonic()
            for b in list(self.browsers.values()):
                idle = b.spec["idleTimeoutS"]
                if b.sessions:
                    b.touch()
                elif idle and b.state not in ("stopped", "crashed") and now - b.last_activity > idle:
                    log.info("browser %s: idle for %s s, stopping", b.id, idle)
                    with contextlib.suppress(Exception):
                        await b.stop()
                if self.cfg.download_ttl_s:
                    with contextlib.suppress(Exception):
                        await loop.run_in_executor(None, b.purge_downloads)

    # ---- lookup ---------------------------------------------------------------

    def get(self, app: dict, bid: str) -> Browser:
        b = self.browsers.get(bid)
        if not b or b.app["name"] != app["name"]:
            raise Problem("not_found", "no such browser")
        return b

    def list(self, app: dict):
        return [b for b in self.browsers.values() if b.app["name"] == app["name"]]

    def profile_in_use(self, app_name: str, name: str) -> bool:
        return any(b.app["name"] == app_name and b.spec["profile"] == name for b in self.browsers.values())

    # ---- creation -------------------------------------------------------------

    def _normalise(self, app: dict, opts):
        """Validate create options. Returns (spec, extension sources, vnc)."""
        if opts is None:
            opts = {}
        if not isinstance(opts, dict):
            raise Problem("bad_request", "create options must be an object")
        unknown = set(opts) - CREATE_KEYS
        if unknown:
            raise Problem("bad_request", f"unknown create options: {', '.join(sorted(unknown))}")

        profile = opts.get("profile")
        if profile is not None:
            check_name(profile, "profile")

        screen = opts.get("screen") or {"width": 1280, "height": 800}
        if isinstance(screen, str):
            m = re.match(r"^(\d+)x(\d+)$", screen)
            if not m:
                raise Problem("bad_request", "screen must be 'WxH' or {width, height}")
            width, height = int(m.group(1)), int(m.group(2))
        elif isinstance(screen, dict):
            width, height = screen.get("width"), screen.get("height")
        else:
            raise Problem("bad_request", "screen must be 'WxH' or {width, height}")
        if not (isinstance(width, int) and isinstance(height, int) and 320 <= width <= 7680 and 240 <= height <= 4320):
            raise Problem("bad_request", "screen must be between 320x240 and 7680x4320")

        proxy = opts.get("proxy")
        if proxy is not None:
            ok = (isinstance(proxy, dict) and proxy.get("type") in ("http", "socks4", "socks5")
                  and isinstance(proxy.get("host"), str) and proxy["host"]
                  and isinstance(proxy.get("port"), int) and 0 < proxy["port"] < 65536)
            if not ok:
                raise Problem("bad_request", "proxy needs type (http, socks4, socks5), host and port")
            bypass = proxy.get("bypass", [])
            if not isinstance(bypass, list) or not all(isinstance(x, str) for x in bypass):
                raise Problem("bad_request", "proxy.bypass must be a list of strings")
            for key in ("username", "password"):
                if key in proxy and not isinstance(proxy[key], str):
                    raise Problem("bad_request", f"proxy.{key} must be a string")
            proxy = {k: proxy[k] for k in ("type", "host", "port", "username", "password", "bypass") if k in proxy}

        prefs = provision.validate_client_prefs(opts.get("prefs"))

        modules = opts.get("modules") or []
        if not isinstance(modules, list) or not all(isinstance(m, dict) and isinstance(m.get("name"), str) for m in modules):
            raise Problem("bad_request", "modules must be a list of {name, background, contentScripts, config}")

        sources = []
        extensions = opts.get("extensions") or []
        if not isinstance(extensions, list):
            raise Problem("bad_request", "extensions must be a list")
        for item in extensions:
            if not isinstance(item, dict):
                raise Problem("bad_request", "each extension is {blob} or {xpiB64}, with an optional id")
            if isinstance(item.get("blob"), str):
                data = self.store.blob_read(app["name"], item["blob"])
            elif isinstance(item.get("xpiB64"), str):
                try:
                    data = base64.b64decode(item["xpiB64"], validate=True)
                except ValueError:
                    raise Problem("bad_request", "xpiB64 is not valid base64") from None
            else:
                raise Problem("bad_request", "each extension is {blob} or {xpiB64}, with an optional id")
            gecko_id = item.get("id")
            if gecko_id is not None and not isinstance(gecko_id, str):
                raise Problem("bad_request", "extension id must be a string")
            sources.append((gecko_id, data))

        rfp = opts.get("resistFingerprinting")
        if rfp is not None and not isinstance(rfp, bool):
            raise Problem("bad_request", "resistFingerprinting must be a boolean")
        dialogs = opts.get("dialogs", "native")
        if dialogs not in ("native", "accept", "dismiss"):
            raise Problem("bad_request", "dialogs must be native, accept or dismiss")
        downloads = opts.get("downloads", "allow")
        if downloads not in ("allow", "deny"):
            raise Problem("bad_request", "downloads must be allow or deny")
        idle = opts.get("idleTimeoutS")
        if idle is not None and (isinstance(idle, bool) or not isinstance(idle, (int, float)) or idle < 0):
            raise Problem("bad_request", "idleTimeoutS must be a non-negative number")
        # False: no viewer. True or {}: viewer with the application's password.
        # {"password": "..."}: viewer with a password of its own.
        vnc = opts.get("vnc")
        if vnc is None:
            vnc = False
        if vnc is not True and vnc is not False:
            if not isinstance(vnc, dict) or not set(vnc) <= {"password"}:
                raise Problem("bad_request", "vnc must be true or {password}")
            if vnc.get("password") is not None:
                check_vnc_password(vnc["password"])

        spec = {
            "profile": profile,
            "screen": (width, height),
            "proxy": proxy,
            "prefs": prefs,
            "extensions": [],
            "modules": modules,
            "resistFingerprinting": rfp,
            "dialogs": dialogs,
            "downloads": downloads,
            "idleTimeoutS": idle,
        }
        return spec, sources, vnc

    def _release(self, b: Browser):
        if b.uid is not None:
            self.free_uids.append(b.uid)
            b.uid = None
        if b.vnc_port:
            self.free_vnc.append(b.vnc_port)
            b.vnc_port = None

    async def create(self, app: dict, opts) -> Browser:
        spec, sources, vnc = self._normalise(app, opts)
        if len(self.list(app)) >= app["quotas"]["maxBrowsers"]:
            raise Problem("quota_exceeded", "maxBrowsers reached")
        if spec["profile"]:
            if self.profile_in_use(app["name"], spec["profile"]):
                raise Problem("conflict", "a browser is already using this profile")
            self.store.ensure_profile(app, spec["profile"])
        bid = "b" + secrets.token_hex(6)
        b = Browser(self, app, bid, spec)
        try:
            if sources:
                ext_dir = b.dir / "ext"
                ext_dir.mkdir(parents=True, exist_ok=True)
                for i, (gecko_id, data) in enumerate(sources):
                    path = ext_dir / f"{i}.xpi"
                    path.write_bytes(data)
                    gecko_id = gecko_id or provision.xpi_gecko_id(path)
                    if not gecko_id:
                        raise Problem("bad_request", "the XPI declares no gecko id; pass one as 'id'")
                    if not provision.GECKO_ID_RE.match(gecko_id) or gecko_id == self.cfg.addon_id:
                        raise Problem("bad_request", f"add-on id not allowed: {gecko_id!r}")
                    spec["extensions"].append((gecko_id, path))
            if self.cfg.isolation == "uid":
                if not self.free_uids:
                    raise Problem("quota_exceeded", "no free uid for another browser")
                b.uid = self.free_uids.pop(0)
            if vnc is not False:
                if not self.free_vnc:
                    raise Problem("quota_exceeded", "no free VNC port")
                b.vnc_port = self.free_vnc.pop(0)
                if isinstance(vnc, dict):
                    b.vnc_password = vnc.get("password")  # None keeps the application's password
        except BaseException:
            self._release(b)
            shutil.rmtree(b.dir, ignore_errors=True)
            raise
        self.browsers[bid] = b
        b.start()
        return b

    async def destroy(self, b: Browser, wipe_profile: bool = False):
        """Stop a browser and delete its files. With wipe_profile, a persistent profile it
        used is deleted as well (used by the delete endpoints, not by manager shutdown)."""
        self.browsers.pop(b.id, None)
        for s in list(b.sessions):
            if s.on_overflow:
                s.on_overflow()  # closes the session's WebSocket
        try:
            await b.destroy(wipe_profile=wipe_profile)
        finally:
            self._release(b)

    async def destroy_app(self, app_name: str):
        """Wipe every browser of an application, including their persistent profiles."""
        for b in [b for b in self.browsers.values() if b.app["name"] == app_name]:
            await self.destroy(b, wipe_profile=True)

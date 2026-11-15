"""Section 9: the HTTP + WebSocket API."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
from urllib.parse import quote

import aiohttp
from aiohttp import web

from . import PROTOCOL, __version__
from .browser import Registry, Session
from .errors import Problem
from .store import Store, check_name

log = logging.getLogger("foxtrotd.api")

PAGE_ACTIONS = {"query", "click", "type", "press", "scroll", "select", "upload", "wait_for", "text", "html", "eval"}
ENVELOPE_KEYS = ("v", "type", "id")


def _json(data, status=200):
    return web.json_response(data, status=status)


def _attachment(name: str) -> str:
    """Content-Disposition value that forces a download and survives odd file names."""
    fallback = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def _size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


@web.middleware
async def errors(request, handler):
    try:
        return await handler(request)
    except Problem as e:
        return _json({"error": e.code, "detail": e.detail}, e.status)
    except web.HTTPException:
        raise
    except Exception:  # noqa: BLE001
        log.exception("%s %s failed", request.method, request.path)
        return _json({"error": "internal", "detail": "unexpected error"}, 500)


async def _body(request) -> dict:
    text = await request.text()
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        raise Problem("bad_request", "the body must be JSON") from None
    if not isinstance(data, dict):
        raise Problem("bad_request", "the body must be a JSON object")
    return data


def _token(request):
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        return header[7:].strip()
    return request.query.get("access_token")  # for WebSocket clients that cannot set headers


def _page_token(request):
    """Token for the /admin pages: the password of a Basic login, or a Bearer token."""
    header = request.headers.get("Authorization", "")
    if header.startswith("Basic "):
        try:
            raw = base64.b64decode(header[6:].strip()).decode()
        except (ValueError, UnicodeDecodeError):
            return None
        user, _, password = raw.partition(":")
        return password or user  # tolerate the token being typed into the user name field
    if header.startswith("Bearer "):
        return header[7:].strip()
    return None


class Api:
    def __init__(self, cfg, store: Store, reg: Registry):
        self.cfg = cfg
        self.store = store
        self.reg = reg

    # ---- auth and lookup ------------------------------------------------------

    def _app(self, request) -> dict:
        token = _token(request)
        app = self.store.by_token(token) if token else None
        if not app:
            raise Problem("unauthorized", "missing or invalid bearer token")
        return app

    def _admin(self, request):
        token = _token(request)
        if not token or not hmac.compare_digest(token.encode(), self.cfg.admin_token.encode()):
            raise Problem("unauthorized", "missing or invalid admin token")

    def _browser(self, request):
        return self.reg.get(self._app(request), request.match_info["b"])

    @staticmethod
    def _tab(request) -> int:
        try:
            return int(request.match_info["t"])
        except ValueError:
            raise Problem("bad_request", "tab id must be an integer") from None

    async def _run(self, request, kind: str, fields: dict) -> dict:
        """REST mapping: build an envelope, run it, return the reply's fields."""
        b = self._browser(request)
        env = {**fields, "type": kind}
        env.pop("id", None)
        reply = await b.command(env, None, allow_blocking=False)
        if reply.get("type") == "error":
            raise Problem(reply.get("error") or "exception", reply.get("detail") or "")
        return {k: v for k, v in reply.items() if k not in ENVELOPE_KEYS}

    # ---- the /admin pages -------------------------------------------------------

    @staticmethod
    def _login_required():
        return web.Response(
            status=401,
            text="<!doctype html><title>foxtrotd</title><p>A token is required. "
                 "Enter the admin token or an application token as the password.</p>",
            content_type="text/html",
            charset="utf-8",
            headers={"WWW-Authenticate": 'Basic realm="foxtrotd (the password is your token)"',
                     "Cache-Control": "no-store"})

    def _page_auth(self, request):
        """(is_admin, app or None, token) for the /admin pages, or None when the login is missing or wrong."""
        token = _page_token(request)
        if not token:
            return None
        if hmac.compare_digest(token.encode(), self.cfg.admin_token.encode()):
            return True, None, token
        app = self.store.by_token(token)
        if app:
            return False, app, token
        return None

    def _page_browser(self, auth, bid: str):
        """The browser, if this login may see it. The admin token sees every app's browsers."""
        is_admin, app, _ = auth
        b = self.reg.browsers.get(bid)
        if not b or (not is_admin and b.app["name"] != app["name"]):
            raise Problem("not_found", "no such browser")
        return b

    def _csrf(self, token: str, bid: str) -> str:
        """Stateless CSRF token for the restart link. Browsers resend cached Basic credentials on
        cross-site requests, so the credentials alone do not prove the user meant the request.
        The token is an HMAC bound to the browser and the login, so it cannot be guessed."""
        msg = f"restart:{bid}:{token}".encode()
        return hmac.new(self.cfg.admin_token.encode(), msg, hashlib.sha256).hexdigest()

    @staticmethod
    def _vnc_urls(vnc: dict, host: str):
        """(plain URL, URL with the login embedded)."""
        base = f"{vnc['scheme']}://"
        where = f"{host}:{vnc['port']}/"
        login = f"{quote(vnc['username'], safe='')}:{quote(vnc['password'], safe='')}@"
        return base + where, base + login + where

    async def root(self, request):
        raise web.HTTPFound("/admin")

    async def admin_page(self, request):
        auth = self._page_auth(request)
        if not auth:
            return self._login_required()
        is_admin, app, token = auth
        apps = list(self.store.apps.values()) if is_admin else [app]

        host = self.cfg.vnc_host or request.url.host or "localhost"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"  # IPv6 literal
        esc = html.escape
        ttl = self.cfg.download_ttl_s

        scope = "all applications" if is_admin else "application " + esc(apps[0]["name"])
        parts = [
            "<!doctype html>",
            '<html lang="en"><head><meta charset="utf-8"><title>foxtrotd</title></head><body>',
            "<h1>foxtrotd</h1>",
            f'<p>Showing {scope}. <a href="/admin">Refresh</a></p>',
        ]
        if ttl:
            parts.append(f"<p>Downloaded files are kept for {ttl // 60 if ttl >= 60 else ttl} "
                         f"{'minutes' if ttl >= 60 else 'seconds'} and then deleted.</p>")
        if not apps:
            parts.append("<p>No applications.</p>")
        for a in apps:
            parts.append(f"<h2>{esc(a['name'])}</h2>")
            parts.append(
                f"<p>VNC login for this application's browsers: user <code>{esc(self.cfg.vnc_user)}</code>, "
                f"password <code>{esc(a['vncPassword'])}</code></p>")
            browsers = self.reg.list(a)
            if not browsers:
                parts.append("<p>No browsers.</p>")
                continue
            parts.append('<table border="1" cellpadding="4" cellspacing="0">')
            parts.append("<tr><th>Browser</th><th>State</th><th>Profile</th><th>Screen</th>"
                         "<th>VNC</th><th>Downloads</th><th>Actions</th></tr>")
            for b in browsers:
                info = b.info()
                vnc = info.get("vnc")
                actions = []
                if vnc:
                    plain, direct = self._vnc_urls(vnc, host)
                    cell = f"<code>{esc(plain)}</code>"
                    if b.vnc_password:
                        cell += f" &middot; own password: <code>{esc(b.vnc_password)}</code>"
                    actions.append(f'<a href="{esc(direct)}" target="_blank" rel="noopener noreferrer">open</a>')
                else:
                    cell = "no VNC"
                profile = esc(info["profile"]) if info["profile"] else "(ephemeral)"
                size = f"{info['screen']['width']}x{info['screen']['height']}"

                files = b.list_downloads()
                if files:
                    items = []
                    for f in files:
                        href = f"/admin/downloads/{quote(b.id, safe='')}/{quote(f['name'], safe='')}"
                        note = _size(f["size"])
                        if "expires" in f:
                            note += ", expires " + time.strftime("%H:%M:%S", time.gmtime(f["expires"])) + " UTC"
                        items.append(f'<li><a href="{esc(href)}">{esc(f["name"])}</a> ({esc(note)})</li>')
                    downloads = "<ul>" + "".join(items) + "</ul>"
                else:
                    downloads = "none"

                restart_href = f"/admin/browsers/{quote(b.id, safe='')}/restart?csrf={self._csrf(token, b.id)}"
                actions.append(f'<a href="{esc(restart_href)}">restart</a>')
                parts.append(
                    f"<tr><td><code>{esc(info['id'])}</code></td><td>{esc(info['state'])}</td>"
                    f"<td>{profile}</td><td>{size}</td><td>{cell}</td><td>{downloads}</td>"
                    f"<td>{' &middot; '.join(actions)}</td></tr>")
            parts.append("</table>")
        parts.append("</body></html>")
        # The page carries VNC logins and CSRF tokens: never cache it and never leak it through a Referer.
        return web.Response(text="\n".join(parts), content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    async def admin_restart(self, request):
        """Restart one browser. Reached by the "restart" link on /admin (GET) or by a POST form;
        both must carry the CSRF token, as `csrf` in the query (GET) or in the form body (POST)."""
        if request.method not in ("GET", "POST"):
            raise web.HTTPMethodNotAllowed(request.method, ["GET", "POST"])
        auth = self._page_auth(request)
        if not auth:
            return self._login_required()
        b = self._page_browser(auth, request.match_info["b"])
        if request.method == "GET":
            supplied = request.query.get("csrf", "")
        else:
            form = await request.post()
            supplied = str(form.get("csrf", ""))
        if not hmac.compare_digest(supplied.encode(), self._csrf(auth[2], b.id).encode()):
            raise Problem("forbidden", "missing or invalid CSRF token; reload /admin and try again")
        log.info("browser %s: restart requested from /admin", b.id)
        await b.restart()
        raise web.HTTPSeeOther("/admin")

    async def admin_download(self, request):
        auth = self._page_auth(request)
        if not auth:
            return self._login_required()
        b = self._page_browser(auth, request.match_info["b"])
        return await self._send_download(request, b, request.match_info["name"])

    # ---- admin ----------------------------------------------------------------

    async def admin_list(self, request):
        self._admin(request)
        return _json({"apps": [self.store.public(a) for a in self.store.apps.values()]})

    async def admin_create(self, request):
        self._admin(request)
        body = await _body(request)
        token = self.store.create_app(body.get("name"), body.get("quotas"))
        app = self.store.apps[body["name"]]
        return _json({"app": self.store.public(app), "token": token, "vncPassword": app["vncPassword"]}, 201)

    async def admin_delete(self, request):
        """Delete an application: every browser is stopped and wiped (working directory and
        profile), then the application's remaining data is removed."""
        self._admin(request)
        name = request.match_info["app"]
        if name not in self.store.apps:
            raise Problem("not_found", "no such app")
        await self.reg.destroy_app(name)
        self.store.delete_app(name)
        return _json({})

    async def admin_rotate(self, request):
        self._admin(request)
        return _json({"token": self.store.rotate_token(request.match_info["app"])})

    async def admin_rotate_vnc(self, request):
        """Set (body {"password"}) or regenerate the application's VNC password.
        Running browsers pick it up the next time they start."""
        self._admin(request)
        body = await _body(request)
        return _json({"vncPassword": self.store.set_vnc_password(request.match_info["app"], body.get("password"))})

    # ---- browsers -------------------------------------------------------------

    async def browsers_list(self, request):
        return _json({"browsers": [b.info() for b in self.reg.list(self._app(request))]})

    async def browsers_create(self, request):
        app = self._app(request)
        b = await self.reg.create(app, await _body(request))
        return _json({"browser": b.info()}, 201)

    async def browser_get(self, request):
        return _json({"browser": self._browser(request).info()})

    async def browser_delete(self, request):
        """Stop the browser and wipe it completely: working directory, downloads, run files
        and, when it used one, its persistent profile."""
        await self.reg.destroy(self._browser(request), wipe_profile=True)
        return _json({})

    async def browser_restart(self, request):
        b = self._browser(request)
        await b.restart()
        return _json({"browser": b.info()})

    async def capabilities(self, request):
        b = self._browser(request)
        if not b.hello:
            raise Problem("browser_not_ready", f"browser is {b.state}")
        return _json(b.hello)

    async def rpc(self, request):
        b = self._browser(request)
        return _json(await b.command(await _body(request), None, allow_blocking=False))

    async def session(self, request):
        b = self._browser(request)
        since = request.query.get("since")
        if since is not None and not since.isdigit():
            raise Problem("bad_request", "since must be a sequence number")
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=self.cfg.max_message * 2)
        await ws.prepare(request)

        s = Session()
        closing = False

        def close_now():
            nonlocal closing
            if not closing:
                closing = True
                asyncio.ensure_future(ws.close(code=1013, message=b"session closed by the manager"))

        s.on_overflow = close_now
        s.push({"v": PROTOCOL, "type": "session.open", "session": s.id, "browser": b.info()})
        if since is not None:
            for event in list(b.events):
                if event["seq"] > int(since):
                    s.push(event)
        b.sessions.add(s)

        async def writer():
            with contextlib.suppress(ConnectionError, RuntimeError):
                while True:
                    msg = await s.queue.get()
                    await ws.send_str(json.dumps(msg, separators=(",", ":")))

        async def run(env):
            s.push(await b.command(env, s.id))

        wtask = asyncio.create_task(writer())
        tasks = set()
        try:
            async for m in ws:
                if m.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    env = json.loads(m.data)
                except ValueError:
                    s.push({"v": PROTOCOL, "type": "error", "error": "bad_request", "detail": "not JSON"})
                    continue
                # One task per envelope, so replies to blocking events can
                # overtake commands that are still running.
                task = asyncio.create_task(run(env))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        finally:
            b.sessions.discard(s)
            for task in list(tasks):
                task.cancel()
            wtask.cancel()
            await b.close_session(s.id)
        return ws

    # ---- tabs -----------------------------------------------------------------

    async def tabs_list(self, request):
        return _json(await self._run(request, "tab.list", {}))

    async def tabs_open(self, request):
        return _json(await self._run(request, "tab.open", await _body(request)), 201)

    async def tab_get(self, request):
        return _json(await self._run(request, "tab.get", {"tabId": self._tab(request)}))

    async def tab_close(self, request):
        return _json(await self._run(request, "tab.close", {"tabId": self._tab(request)}))

    async def tab_screenshot(self, request):
        q = request.query
        fields = {
            "tabId": self._tab(request),
            "format": q.get("format", "png"),
            "fullPage": q.get("fullPage", "") in ("1", "true"),
        }
        reply = await self._run(request, "tab.screenshot", fields)
        return web.Response(body=base64.b64decode(reply["dataB64"]), content_type=reply["mime"])

    async def tab_action(self, request):
        action = request.match_info["action"]
        fields = {**(await _body(request)), "tabId": self._tab(request)}
        if action == "navigate":
            kind = "tab.navigate"
        elif action == "exec":
            kind = "tab.exec"
        elif action in PAGE_ACTIONS:
            kind = f"page.{action}"
        else:
            raise Problem("not_found", f"unknown tab action: {action}")
        return _json(await self._run(request, kind, fields))

    # ---- cookies, contexts, scripts, modules, input -----------------------------

    async def cookies_get(self, request):
        fields = {k: request.query[k] for k in ("url", "name", "domain", "cookieStoreId") if k in request.query}
        return _json(await self._run(request, "cookies.get", fields))

    async def cookies_set(self, request):
        body = await _body(request)
        fields = body if "cookie" in body else {"cookie": body}
        return _json(await self._run(request, "cookies.set", fields))

    async def cookies_remove(self, request):
        fields = {k: request.query[k] for k in ("url", "name", "domain", "cookieStoreId") if k in request.query}
        fields.update(await _body(request))
        kind = "cookies.remove" if "name" in fields else "cookies.clear"
        return _json(await self._run(request, kind, fields))

    async def contexts_list(self, request):
        return _json(await self._run(request, "context.list", {}))

    async def contexts_create(self, request):
        return _json(await self._run(request, "context.create", await _body(request)), 201)

    async def context_remove(self, request):
        return _json(await self._run(request, "context.remove", {"cookieStoreId": request.match_info["c"]}))

    async def scripts_list(self, request):
        return _json(await self._run(request, "script.list", {}))

    async def scripts_register(self, request):
        return _json(await self._run(request, "script.register", await _body(request)), 201)

    async def script_unregister(self, request):
        return _json(await self._run(request, "script.unregister", {"script": request.match_info["s"]}))

    async def modules_list(self, request):
        return _json(await self._run(request, "module.list", {}))

    async def modules_load(self, request):
        return _json(await self._run(request, "module.load", await _body(request)), 201)

    async def module_unload(self, request):
        return _json(await self._run(request, "module.unload", {"name": request.match_info["name"]}))

    async def module_call(self, request):
        fields = {**(await _body(request)), "name": request.match_info["name"]}
        return _json(await self._run(request, "module.call", fields))

    async def input_action(self, request):
        return _json(await self._run(request, f"input.{request.match_info['action']}", await _body(request)))

    # ---- downloads ------------------------------------------------------------

    async def _send_download(self, request, b, name: str):
        """Stream one finished download. Files are untrusted web content and are served from the
        same origin as /admin, so they are always attachments, never sniffed and sandboxed."""
        fd, st = b.open_download(name)
        try:
            resp = web.StreamResponse(headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(st.st_size),
                "Content-Disposition": _attachment(name),
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
                "Cache-Control": "no-store",
            })
            await resp.prepare(request)
            loop = asyncio.get_running_loop()
            left = st.st_size
            while left > 0:
                chunk = await loop.run_in_executor(None, os.read, fd, min(left, 1 << 20))
                if not chunk:
                    break
                left -= len(chunk)
                await resp.write(chunk)
            await resp.write_eof()
            return resp
        finally:
            os.close(fd)

    async def downloads_list(self, request):
        return _json({"downloads": self._browser(request).list_downloads()})

    async def download_get(self, request):
        return await self._send_download(request, self._browser(request), request.match_info["name"])

    # ---- profiles -------------------------------------------------------------

    async def profiles_list(self, request):
        app = self._app(request)
        return _json({"profiles": [{"name": n, "inUse": self.reg.profile_in_use(app["name"], n)}
                                   for n in self.store.profiles(app["name"])]})

    async def profiles_create(self, request):
        app = self._app(request)
        name = check_name((await _body(request)).get("name"), "profile name")
        self.store.ensure_profile(app, name)
        return _json({"profile": {"name": name, "inUse": False}}, 201)

    async def profile_delete(self, request):
        app = self._app(request)
        name = request.match_info["name"]
        if self.reg.profile_in_use(app["name"], name):
            raise Problem("conflict", "a browser is using this profile")
        self.store.delete_profile(app["name"], name)
        return _json({})

    # ---- blobs ----------------------------------------------------------------

    async def blobs_list(self, request):
        return _json({"blobs": self.store.blob_list(self._app(request)["name"])})

    async def blobs_create(self, request):
        app = self._app(request)
        data = await request.read()
        if len(data) > self.cfg.max_message:
            raise Problem("too_large", "blobs are capped at 64 MB")
        return _json({"blob": self.store.blob_put(app, data, request.content_type)}, 201)

    async def blob_get(self, request):
        app = self._app(request)
        blob_id = request.match_info["id"]
        meta = self.store.blob_meta(app["name"], blob_id)
        return web.Response(body=self.store.blob_read(app["name"], blob_id), content_type=meta["mime"])

    async def blob_delete(self, request):
        self.store.blob_delete(self._app(request)["name"], request.match_info["id"])
        return _json({})


def build_app(cfg) -> web.Application:
    store = Store(cfg)
    reg = Registry(cfg, store)
    api = Api(cfg, store, reg)
    app = web.Application(middlewares=[errors], client_max_size=cfg.max_message * 2)

    async def on_startup(_app):
        reg.start()

    async def on_cleanup(_app):
        await reg.shutdown()

    async def healthz(_request):
        return _json({"ok": True, "version": __version__, "protocol": PROTOCOL})

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    r = app.router
    r.add_get("/healthz", healthz)

    r.add_get("/", api.root)
    r.add_get("/admin", api.admin_page)
    r.add_get("/admin/", api.admin_page)
    # The restart link on /admin is a GET that carries the CSRF token. HEAD must not be
    # routed here, or a HEAD request would restart the browser.
    r.add_get("/admin/browsers/{b}/restart", api.admin_restart, allow_head=False)
    r.add_post("/admin/browsers/{b}/restart", api.admin_restart)
    r.add_get("/admin/downloads/{b}/{name}", api.admin_download, allow_head=False)

    r.add_get("/v1/admin/apps", api.admin_list)
    r.add_post("/v1/admin/apps", api.admin_create)
    r.add_delete("/v1/admin/apps/{app}", api.admin_delete)
    r.add_post("/v1/admin/apps/{app}/token", api.admin_rotate)
    r.add_post("/v1/admin/apps/{app}/vnc-password", api.admin_rotate_vnc)

    r.add_get("/v1/browsers", api.browsers_list)
    r.add_post("/v1/browsers", api.browsers_create)
    r.add_get("/v1/browsers/{b}", api.browser_get)
    r.add_delete("/v1/browsers/{b}", api.browser_delete)
    r.add_post("/v1/browsers/{b}/restart", api.browser_restart)
    r.add_get("/v1/browsers/{b}/session", api.session)
    r.add_post("/v1/browsers/{b}/rpc", api.rpc)
    r.add_get("/v1/browsers/{b}/capabilities", api.capabilities)

    r.add_get("/v1/browsers/{b}/tabs", api.tabs_list)
    r.add_post("/v1/browsers/{b}/tabs", api.tabs_open)
    r.add_get("/v1/browsers/{b}/tabs/{t}", api.tab_get)
    r.add_delete("/v1/browsers/{b}/tabs/{t}", api.tab_close)
    r.add_get("/v1/browsers/{b}/tabs/{t}/screenshot", api.tab_screenshot)
    r.add_post("/v1/browsers/{b}/tabs/{t}/{action}", api.tab_action)

    r.add_get("/v1/browsers/{b}/cookies", api.cookies_get)
    r.add_post("/v1/browsers/{b}/cookies", api.cookies_set)
    r.add_delete("/v1/browsers/{b}/cookies", api.cookies_remove)

    r.add_get("/v1/browsers/{b}/contexts", api.contexts_list)
    r.add_post("/v1/browsers/{b}/contexts", api.contexts_create)
    r.add_delete("/v1/browsers/{b}/contexts/{c}", api.context_remove)

    r.add_get("/v1/browsers/{b}/scripts", api.scripts_list)
    r.add_post("/v1/browsers/{b}/scripts", api.scripts_register)
    r.add_delete("/v1/browsers/{b}/scripts/{s}", api.script_unregister)

    r.add_get("/v1/browsers/{b}/modules", api.modules_list)
    r.add_post("/v1/browsers/{b}/modules", api.modules_load)
    r.add_delete("/v1/browsers/{b}/modules/{name}", api.module_unload)
    r.add_post("/v1/browsers/{b}/modules/{name}/call", api.module_call)

    r.add_post("/v1/browsers/{b}/input/{action}", api.input_action)

    r.add_get("/v1/browsers/{b}/downloads", api.downloads_list)
    r.add_get("/v1/browsers/{b}/downloads/{name}", api.download_get, allow_head=False)

    r.add_get("/v1/profiles", api.profiles_list)
    r.add_post("/v1/profiles", api.profiles_create)
    r.add_delete("/v1/profiles/{name}", api.profile_delete)

    r.add_get("/v1/blobs", api.blobs_list)
    r.add_post("/v1/blobs", api.blobs_create)
    r.add_get("/v1/blobs/{id}", api.blob_get)
    r.add_delete("/v1/blobs/{id}", api.blob_delete)
    return app

# Foxtrot (`foxtrotd`)

Remote, headful LibreWolf browsers behind one HTTP + WebSocket API, driven only
by a sideloaded WebExtension and a native messaging host. No CDP, WebDriver,
BiDi or Marionette. The design is in [docs/DESIGN.md](docs/DESIGN.md).

## Run

```sh
cp .env.example .env
# set FOXTROTD_ADMIN_TOKEN in .env (e.g. openssl rand -hex 32)
docker compose up --build
```

Create an app (tenant); the app token and the app's VNC password are shown once
in the response (the VNC password can be read again on `/admin`). Apps can also
be created and deleted on the `/admin` page with the admin token.

```sh
curl -s -X POST localhost:8787/v1/admin/apps \
  -H "Authorization: Bearer $FOXTROTD_ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name":"demo","quotas":{"maxBrowsers":4}}'
```

Create a browser and drive it:

```sh
T=<app token>
curl -s -X POST localhost:8787/v1/browsers -H "Authorization: Bearer $T" \
  -H 'Content-Type: application/json' -d '{"screen":"1280x800"}'
# wait until GET /v1/browsers/<id> reports "state":"ready"
curl -s -X POST localhost:8787/v1/browsers/<id>/rpc -H "Authorization: Bearer $T" \
  -H 'Content-Type: application/json' \
  -d '{"v":2,"type":"tab.open","id":"1","url":"https://example.org"}'
```

`examples/quickstart.py` does the same over a WebSocket session.

## Watching a browser (VNC)

Create the browser with `"vnc": true`. This reserves a port from the VNC pool
(default 5900-5963; publish that range in `docker-compose.yml`) but starts
nothing. The viewer starts when you press **open** on `/admin`: `x11vnc` is
attached to the running browser and a noVNC web viewer is served on the
browser's port. It stops again after `FOXTROTD_VNC_IDLE_S` seconds with nobody
connected (default 300; `0` never stops it), and whenever the browser restarts.

Open `http://localhost:8787/admin`. Your browser asks for a login: type your
token as the **password** (the user name is ignored). The page is plain HTML,
with no JavaScript. Pressing **open** in a browser's row starts its viewer if
needed and opens it in a new tab, already signed in.

- The **admin token** lists every application. An **app token** lists only that app.
- Every browser of an application shares the application's VNC password. It is
  generated when the app is created, always enforced, and shown on `/admin`.
- A single browser may use its own password: `"vnc": {"password": "..."}`
  (6-64 printable ASCII characters, no spaces).
- Rotate or set an application's password with
  `POST /v1/admin/apps/{app}/vnc-password` (body `{}` to generate, or
  `{"password": "..."}`). The new password applies immediately.
- The viewer links embed the login, so treat them like a password. Viewers
  use plain HTTP by default; set `FOXTROTD_VNC_TLS=1` with a certificate, or put
  a TLS-terminating reverse proxy in front.

## Actions, logs and downloads on `/admin`

- Every browser row has three actions: **open** (see above), **restart** and
  **delete**.
- **restart** does the same as `POST /v1/browsers/{b}/restart`: the browser
  processes are stopped and started again. Open tabs are lost, the profile (also
  an ephemeral one) is kept, and a running viewer is stopped.
- **delete** asks for confirmation and then removes the browser with all of its
  data: its downloads, add-ons, log and profile. Unlike `DELETE /v1/browsers/{b}`
  this also deletes a named persistent profile.
- With the admin token the page can also **create** an application (its token is
  shown once) and **delete** one, which removes all of its browsers, profiles and
  blobs.
- Under each browser row a collapsible **Log** shows the end of that browser's
  log (X server, window manager, LibreWolf, viewer). The admin token also sees a
  collapsible **Manager log** at the bottom of the page.
- The forms carry a CSRF token, so reload the page if an action is refused after
  the admin token changed.
- Files a browser downloads are stored in a dedicated directory and listed in the
  **Downloads** column with a link and the time they expire (UTC). The links use
  the same login as the page. Finished files are deleted `FOXTROTD_DOWNLOAD_TTL_S`
  seconds after they were written (default 3600; `0` keeps them until the browser
  is removed). The same files are available to the app token at
  `GET /v1/browsers/{b}/downloads` and `GET /v1/browsers/{b}/downloads/{name}`.
- Downloads are always sent as attachments (`Content-Disposition: attachment`,
  `nosniff`, `CSP: sandbox`) because they are untrusted web content.
- Downloads can be turned off per browser with `"downloads": "deny"`.

## Configuration (`.env` / environment)

Copy `.env.example` to `.env`. Process environment variables override `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `FOXTROTD_ADMIN_TOKEN` | generated, logged once | admin bearer token |
| `ISOLATION` | `shared` | `shared` or `uid` (one uid per browser; container must start as root) |
| `FOXTROTD_HOST` / `FOXTROTD_PORT` | `0.0.0.0` / `8787` | listen address |
| `FOXTROTD_DATA` / `FOXTROTD_RUN` | `/data` / `/run/foxtrotd` | state and runtime directories |
| `FOXTROTD_UID_BASE` / `FOXTROTD_UID_COUNT` | `20000` / `64` | uid pool for `ISOLATION=uid` |
| `FOXTROTD_VNC_PORT_BASE` / `FOXTROTD_VNC_PORT_COUNT` | `5900` / `64` | VNC web viewer port pool |
| `FOXTROTD_VNC_IDLE_S` | `300` | seconds a viewer runs with nobody connected before it is stopped (`0`: never) |
| `FOXTROTD_VNC_USER` | `foxtrot` | basic-auth user name of every viewer |
| `FOXTROTD_VNC_HOST` | empty | host name used in viewer links (empty: the host you opened `/admin` with) |
| `FOXTROTD_VNC_TLS` / `FOXTROTD_VNC_CERT` / `FOXTROTD_VNC_KEY` | off | serve viewers over HTTPS with this certificate and key |
| `FOXTROTD_X11VNC` / `FOXTROTD_NOVNC_WWW` | on `PATH` / `/usr/share/novnc` | x11vnc binary and noVNC web root |
| `FOXTROTD_DOWNLOAD_TTL_S` | `3600` | seconds a finished download stays available before it is deleted (`0`: until the browser is removed) |
| `FOXTROTD_BROWSER_ENV` | empty | extra `K=V,K=V` environment for LibreWolf |
| `FOXTROTD_EVENT_BUFFER` | `2000` | events kept per browser for `?since=` |

## Envelope cheat sheet

Code strings are function bodies (use `return`, `await` is allowed).

| Type | Fields |
|---|---|
| `tab.open` / `tab.navigate` | `url`, `waitUntil` (`load`,`domcontentloaded`,`commit`,`none`), `cookieStoreId` |
| `tab.list` / `tab.get` / `tab.close` / `tab.screenshot` | `tabId`; screenshot: `format`, `fullPage`, `rect`, `asBlob` |
| `page.query,click,type,press,scroll,select,upload,wait_for,text,html,eval` | `tabId`, `frameId`, `selector` (CSS or `xpath=…`), `timeoutMs` |
| `cookies.get,set,remove,clear` / `context.list,create,remove` | see `addon/background/convenience.js` |
| `ext.call` / `ext.subscribe` / `ext.unsubscribe` / `ext.event.reply` / `ext.eval` | `api`, `args`, `blocking`, `timeoutMs`, `onTimeout`, `persist`, `sub`, `callId`, `result`, `code` |
| `tab.exec` | `tabId`, `frameId`, `world` (`content`,`page`), `code`, `args` |
| `script.register,unregister,list` | `matches`, `js`, `runAt`, `world`, `allFrames`, `persist`, `script` |
| `script.call.reply` | `callId`, `result` or `error` (answers `foxtrotd.call` from content code) |
| `module.load,unload,call,list` | `name`, `background`, `contentScripts`, `config`, `persist`, `method`, `data` |
| `input.move,click,down,up,type,key,scroll,drag,calibrate` | `tabId`+`selector`, or `x`,`y` (viewport), or `screenX`,`screenY` |

Events: `ext.event`, `script.event`, `script.call`, `module.event`,
`module.log`, `browser.state`, `hello`, `session.open`.

Binary: `fooB64: "<base64>"`, or `foo: {"blob": "<id>"}` (the manager inlines
it). Put `"asBlob": true` on a request to get `…B64` reply fields back as blobs.

REST paths under `/v1/browsers/{b}`: `tabs`, `tabs/{t}`,
`tabs/{t}/navigate|exec|screenshot|<page action>`, `cookies`, `contexts`,
`scripts`, `modules`, `modules/{name}/call`, `input/{action}`, `downloads`,
`capabilities`, `rpc`, `session`, `restart`.

## Development

```sh
pip install -e '.[dev]' && pytest
```

Browsers live in memory: restarting the manager drops them, persistent
profiles stay on the volume.

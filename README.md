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

Create an app (tenant); the token is shown once:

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

## Configuration (`.env` / environment)

Copy `.env.example` to `.env`. Process environment variables override `.env`.

| Variable | Default | Meaning |
|---|---|---|
| `FOXTROTD_ADMIN_TOKEN` | generated, logged once | admin bearer token |
| `ISOLATION` | `shared` | `shared` or `uid` (one uid per browser; container must start as root) |
| `FOXTROTD_HOST` / `FOXTROTD_PORT` | `0.0.0.0` / `8787` | listen address |
| `FOXTROTD_DATA` / `FOXTROTD_RUN` | `/data` / `/run/foxtrotd` | state and runtime directories |
| `FOXTROTD_UID_BASE` / `FOXTROTD_UID_COUNT` | `20000` / `64` | uid pool for `ISOLATION=uid` |
| `FOXTROTD_VNC_PORT_BASE` / `FOXTROTD_VNC_PORT_COUNT` | `5900` / `64` | VNC port pool |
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

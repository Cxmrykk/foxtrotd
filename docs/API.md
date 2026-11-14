# foxtrotd API Reference

This document describes how to connect to and drive a running `foxtrotd` (Foxtrot) instance (default listen address: `http://localhost:8787`, protocol version `2`).

---

## 1. Authentication & Errors

### Tokens

Two bearer token tiers are used:

- **Admin token** (`FOXTROTD_ADMIN_TOKEN`): Required for `/v1/admin/*` endpoints. Also accepted (as the password) by the `/admin` pages.
- **App token** (issued when creating an app or rotating its token): Required for `/v1/browsers*`, `/v1/profiles*`, and `/v1/blobs*`. Also accepted (as the password) by the `/admin` pages.

Pass the token in the `Authorization` header:

```http
Authorization: Bearer <token>
```

For clients that cannot set headers (such as browser WebSocket clients), `?access_token=<token>` may be passed as a query parameter.

The `/admin` pages additionally accept HTTP Basic authentication so that a browser can prompt for it: the token is the **password** and the user name is ignored.

`GET /healthz` requires no authentication and returns:

```json
{ "ok": true, "version": "0.1.0", "protocol": 2 }
```

### Limits & Error Format

- **Maximum message / blob size**: `64 MiB` (`67,108,864` bytes). HTTP and WebSocket frame limits are `128 MiB`.
- **HTTP errors** return JSON `{"error": "<code>", "detail": "<message>"}`:

| Code | HTTP Status | Meaning |
| --- | --- | --- |
| `bad_request`, `unknown_type`, `script_error` | `400` | Invalid input, unknown envelope type, or JS error |
| `unauthorized` | `401` | Missing or invalid bearer token |
| `forbidden` | `403` | Restricted pref, reserved envelope prefix, a missing/invalid CSRF token on an `/admin` form, or an app token on an admin-only `/admin` action |
| `not_found` | `404` | Missing app, browser, profile, blob, download, script, module, or API |
| `conflict` | `409` | Duplicate app/subscription ID, or profile already in use |
| `too_large` | `413` | Payload exceeds `64 MiB` |
| `quota_exceeded` | `429` | App quota (`maxBrowsers`, `maxProfiles`, `maxBlobBytes`) or pool exhausted |
| `internal` | `500` | Unexpected manager error |
| `browser_not_ready` | `503` | Browser is not in `ready` state or agent disconnected |
| `timeout` | `504` | Command/navigation/script exceeded deadline |
| `navigation_failed`, `no_frame`, `navigated`, `disconnected`, `csp_blocked`, `input_failed`, `calibration_failed`, `client_error`, `viewer_failed`, `exception` | `502` | Browser/add-on/input/viewer runtime failure |

- **WebSocket / RPC envelope errors** return:

```json
{ "v": 2, "type": "error", "id": "<request-id>", "error": "<code>", "detail": "<message>" }
```

---

## 2. Admin API (`/v1/admin`)

Requires the **admin token**.

### `GET /v1/admin/apps`
List all apps.
```json
{ "apps": [{ "name": "demo", "quotas": { "maxBrowsers": 4, "maxProfiles": 32, "maxBlobBytes": 1073741824 }, "created": 1710000000.0 }] }
```

### `POST /v1/admin/apps`
Create a tenant app. The bearer token is returned **once**. Every app also gets a generated VNC password (see below); it is returned here and can be read again on the `/admin` page.
- `name` (required): matches `^[a-z0-9][a-z0-9_-]{0,62}$`
- `quotas` (optional): `{ "maxBrowsers"?: int, "maxProfiles"?: int, "maxBlobBytes"?: int }`

Response (`201`):
```json
{ "app": { "name": "demo", "quotas": { ... }, "created": 1710000000.0 }, "token": "<app-token>", "vncPassword": "<12 chars>" }
```

### `POST /v1/admin/apps/{app}/token`
Rotate an app's token (immediately invalidating the previous token).
```json
{ "token": "<new-app-token>" }
```

### `POST /v1/admin/apps/{app}/vnc-password`
Set or regenerate the app's VNC password. Body `{}` generates a new one; `{"password": "<str>"}` sets it (6-64 printable ASCII characters, no spaces). Viewers check the password on every request, so the change applies immediately, also to viewers that are running.
```json
{ "vncPassword": "<new-password>" }
```

### `DELETE /v1/admin/apps/{app}`
Destroy all running browsers belonging to `{app}` and delete its stored data. Returns `{}`.

### Admin page (`GET /admin`)

A server-rendered HTML page (no JavaScript) listing browsers with their downloads, their logs and three actions each: open the VNC viewer, restart, delete. With the admin token it also creates and deletes applications. `GET /` redirects here.

- Without credentials the server answers `401` with a Basic-auth challenge, so a browser shows a login prompt. Enter the token as the **password**.
- The **admin token** lists every app; an **app token** lists only that app's browsers.
- For each app the page shows the VNC user name and password. For each browser it shows the state, profile and screen size. The **VNC** column shows whether the viewer is `running` or `stopped`, the plain viewer URL and, for a browser with its own password, that password.
- The **Downloads** column lists the browser's finished downloads (see section 4) with a link, the size and, when `FOXTROTD_DOWNLOAD_TTL_S` is not `0`, the time the file expires (UTC).
- The **Actions** heading spans three columns: **open**, **restart** and **delete**. They are drawn as text links. `open` and `restart` are small forms (POST with a CSRF token); `delete` links to a confirmation page.
- Under each browser row a collapsible **Log** (`<details>`) shows the last 16 KiB of the browser's log: the combined output of its X server, window manager, LibreWolf and VNC server.
- With the admin token the page also has a **New application** form, a **delete application** link per app, and a collapsible **Manager log** with the manager's last 500 log records.
- The host in viewer links is `FOXTROTD_VNC_HOST` if set, otherwise the host of the `/admin` request.
- Responses carry `Cache-Control: no-store` and `Referrer-Policy: no-referrer`, because the page shows logins.

All `/admin` forms share these rules:

- Authentication is the same as for `/admin` (Basic or Bearer, admin token or app token). An app token can only act on its own app's browsers; any other browser answers `404 not_found`.
- The body is a form (`application/x-www-form-urlencoded`) with a `csrf` field: an HMAC of the action, its target and the token, which the page embeds in each form. A missing or wrong value answers `403 forbidden`. Browsers resend cached Basic credentials on cross-site form posts, so the credentials alone are not enough.
- CSRF tokens are tied to the admin token and to the login that rendered the page. Reload `/admin` after rotating either.
- Errors are JSON, as everywhere else.

### `POST /admin/browsers/{b}/open`
Starts the browser's VNC viewer if it is not running and answers `303 See Other` with `Location` set to the viewer URL, with the login embedded. This is the only way to start a viewer.

- The browser must have been created with `vnc` (otherwise `404 not_found`) and must have a display (otherwise `503 browser_not_ready`). A viewer that cannot start answers `502 viewer_failed`; the reason is in the browser's log.
- The viewer stops after `FOXTROTD_VNC_IDLE_S` seconds without a connected viewer (default `300`; `0` never stops it) and whenever the browser stops or restarts. Press open again to start it.

### `POST /admin/browsers/{b}/restart`
Restarts one browser, exactly like `POST /v1/browsers/{b}/restart`.

- Success answers `303 See Other` with `Location: /admin`. The request returns once the old processes are stopped and the new ones are started (a few seconds); the browser itself reports `ready` a little later.
- Open tabs are lost. The profile (also an ephemeral one) and the download directory are kept. A running viewer is stopped.

### `GET /admin/browsers/{b}/delete` and `POST /admin/browsers/{b}/delete`
`GET` renders a confirmation page and changes nothing. `POST` (with `csrf`) stops the browser and deletes all of its data, then answers `303` to `/admin`.

- Deleted: the browser's directory (home, downloads, sideloaded add-ons, log, ephemeral profile) and its runtime directory.
- Unlike `DELETE /v1/browsers/{b}`, a named persistent profile used by the browser is deleted as well. The confirmation page names it.

### `POST /admin/apps`
Admin token only (an app token answers `403 forbidden`). Form fields: `csrf` and `name` (`^[a-z0-9][a-z0-9_-]{0,62}$`). Creates an app with the default quotas, like `POST /v1/admin/apps`, and answers `201` with an HTML page that shows the app token **once** and the app's VNC password.

### `GET /admin/apps/{app}/delete` and `POST /admin/apps/{app}/delete`
Admin token only. `GET` renders a confirmation page and changes nothing. `POST` (with `csrf`) does the same as `DELETE /v1/admin/apps/{app}`: every browser of the app is destroyed and its profiles, blobs and other stored data are deleted. Answers `303` to `/admin`.

### `GET /admin/downloads/{b}/{name}`
Downloads one finished file of browser `{b}`. This is the link target in the **Downloads** column.

- Authentication and scoping are the same as for the forms above.
- Files that are unfinished (`*.part`), expired, not regular files or symlinks answer `404 not_found`.
- The response is always `application/octet-stream` with `Content-Disposition: attachment`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox` and `Cache-Control: no-store`. `Range` and `HEAD` are not supported.

---

## 3. Profiles & Blobs

Requires an **app token**.

### Profiles
- `GET /v1/profiles` → `{ "profiles": [{ "name": "work", "inUse": false }] }`
- `POST /v1/profiles` with `{"name": "work"}` → `201 { "profile": { "name": "work", "inUse": false } }`
- `DELETE /v1/profiles/{name}` → `{}` (`409 conflict` if currently attached to a browser)

Profile names must match `^[a-z0-9][a-z0-9_-]{0,62}$`.

### Blobs
Blobs store binary payloads up to `64 MiB` on the manager and can be referenced from commands without base64-encoding large payloads in client requests.

- `GET /v1/blobs` → `{ "blobs": [{ "id": "<32-hex>", "size": 123, "mime": "image/png", "created": ... }] }`
- `POST /v1/blobs` → Send raw bytes as the body with an optional `Content-Type` header → `201 { "blob": { "id": "...", "size": ..., "mime": "...", "created": ... } }`
- `GET /v1/blobs/{id}` → Raw bytes with stored `Content-Type`
- `DELETE /v1/blobs/{id}` → `{}`

#### Using Blobs in Commands
- **Inbound**: Any field `foo: {"blob": "<id>"}` anywhere in a command envelope is replaced by the manager with `fooB64: "<base64>"` before forwarding to the browser (e.g., `files: [{"name": "a.txt", "data": {"blob": "<id>"}}]`).
- **Outbound**: Include `"asBlob": true` in a command envelope to have the manager save top-level `*B64` reply fields (such as `dataB64` from `tab.screenshot`) as blobs and return `data: {"blob": "<id>"}` instead.

---

## 4. Browser Lifecycle (`/v1/browsers`)

Requires an **app token**.

### `POST /v1/browsers`
Launch a new LibreWolf instance. All body fields are optional:

| Field | Type | Description |
| --- | --- | --- |
| `profile` | `string \| null` | Persistent profile name (created if missing; exclusive to one browser). `null`/omitted creates an ephemeral profile. |
| `screen` | `string \| object` | `"WxH"` or `{"width": int, "height": int}` (`320x240` to `7680x4320`, default `1280x800`). |
| `proxy` | `object` | `{"type": "http"\|"socks4"\|"socks5", "host": str, "port": 1..65535, "username"?: str, "password"?: str, "bypass"?: [str]}`. |
| `prefs` | `object` | LibreWolf `about:config` overrides (`bool \| int \| str`). Prefs starting with `devtools.debugger.`, `remote.`, `marionette.` and exact keys `devtools.chrome.enabled`, `xpinstall.signatures.required`, `extensions.autoDisableScopes` are forbidden. |
| `extensions` | `array` | `[{"blob": "<id>", "id"?: "<gecko-id>"}]` or `[{"xpiB64": "<b64>", "id"?: "<gecko-id>"}]`. |
| `modules` | `array` | Runtime modules to load automatically on connect (see `module.load`, loaded non-persistently). |
| `resistFingerprinting` | `boolean` | Sets `privacy.resistFingerprinting`. |
| `dialogs` | `string` | `"native"` (default), `"accept"`, or `"dismiss"` for `alert`/`confirm`/`prompt`. |
| `downloads` | `string` | `"allow"` (default) or `"deny"`. Allowed downloads are saved to the browser's download directory and offered for a limited time (see below). |
| `idleTimeoutS` | `number` | Non-negative seconds with no active WebSocket session and no connected VNC viewer before auto-stopping. |
| `vnc` | `boolean \| object` | `true` or `{}` lets the browser be watched through a VNC web viewer protected by the app's VNC password. `{"password": "<str>"}` gives this browser its own password (6-64 printable ASCII characters, no spaces). `false`/omitted: no viewer. A viewer can never run without a password. The viewer is not started here; see below. |

Response (`201`):
```json
{
  "browser": {
    "id": "b1a2b3c4d5e6",
    "state": "starting",
    "profile": null,
    "ephemeral": true,
    "screen": { "width": 1280, "height": 800 },
    "created": 1710000000.0,
    "sessions": 0,
    "seq": 0
  }
}
```

With `vnc` enabled the browser object also carries the viewer's address, login and state:
```json
"vnc": { "port": 5900, "scheme": "http", "username": "foxtrot", "password": "<effective password>", "running": false }
```
The viewer port comes from the pool `FOXTROTD_VNC_PORT_BASE` + `FOXTROTD_VNC_PORT_COUNT` and is reserved for the browser's lifetime, but nothing listens on it while `running` is `false`. The viewer starts when **open** is pressed on the `/admin` page (`POST /admin/browsers/{b}/open`, section 2) and stops after `FOXTROTD_VNC_IDLE_S` seconds without a connected viewer, or when the browser stops or restarts. While it runs, open `scheme://host:port/` and sign in with that user name and password. The viewer is noVNC, a web client; native VNC clients are not supported.

States: `starting`, `ready`, `restarting`, `stopped`, `crashed`. Wait until `state` becomes `"ready"` (via polling `GET /v1/browsers/{b}` or listening to `browser.state` on WebSocket) before issuing browser commands.

### Other Browser Endpoints
- `GET /v1/browsers` → `{ "browsers": [<browser>, ...] }`
- `GET /v1/browsers/{b}` → `{ "browser": <browser> }`
- `POST /v1/browsers/{b}/restart` → Restarts the browser process group (a running VNC viewer is stopped). Concurrent restarts of the same browser are serialised. → `{ "browser": <browser> }`
- `DELETE /v1/browsers/{b}` → Stops and removes the browser (and ephemeral profile, and its downloads). A named persistent profile is kept. → `{}`
- `GET /v1/browsers/{b}/capabilities` → Returns the browser's `hello` payload (`agent`, `protocol`, `browser`, `api: {methods, events}`, `modules`, `ts`). Returns `503` if not connected yet.

### Downloads

Files that the browser downloads are saved to a dedicated directory of that browser (not inside its `$HOME`). They stay available for `FOXTROTD_DOWNLOAD_TTL_S` seconds (default `3600`; `0` keeps them until the browser is removed), counted from the moment the file was finished. The manager deletes expired files every few seconds. Files that are still being written (`*.part`) are not listed.

- `GET /v1/browsers/{b}/downloads` → `{ "downloads": [{ "name": "file.pdf", "size": 4096, "modified": 1710000000.0, "expires": 1710003600.0 }] }`. `modified` is the file's modification time and `expires` is when it will be deleted (omitted when the TTL is `0`). Both are epoch seconds.
- `GET /v1/browsers/{b}/downloads/{name}` → The file bytes as `application/octet-stream` with `Content-Disposition: attachment`, `X-Content-Type-Options: nosniff` and `Content-Security-Policy: sandbox`. Unknown, unfinished, expired and non-regular files answer `404 not_found`. `Range` and `HEAD` are not supported.

The same files are linked from the `/admin` page (see section 2), where the admin token or the app token can fetch them with the page's login.

---

## 5. Connecting & Sending Commands

Three transport options are available per browser `{b}`:

### A. WebSocket Session (`GET /v1/browsers/{b}/session`)
Recommended for full functionality (events, blocking `webRequest` interception, `foxtrotd.call`, and reconnect replay).

- Optional query parameter: `?since=<seq>` replays buffered broadcast events with `seq > since` (default buffer: last `2000` events).
- Can be opened while the browser is still `starting`.
- On connect, the server immediately sends:
  ```json
  { "v": 2, "type": "session.open", "session": "<session-id>", "browser": { ... } }
  ```
- Commands are sent as JSON envelopes; responses return asynchronously with matching `id`:
  - Request: `{"v": 2, "type": "<command>", "id": "<any>", "timeoutMs"?: 30000, "asBlob"?: false, ...}`
  - Reply: `{"v": 2, "type": "<command>.result", "id": "<any>", ...}`
- Multiple commands can be in flight simultaneously (so `ext.event.reply` and `script.call.reply` can overtake long-running commands). `page.*` commands targeting the same `tabId` are automatically serialized.
- When the WebSocket closes, non-persistent `ext.subscribe` subscriptions and non-persistent `script.register` scripts created by that session are removed.

### B. Generic HTTP RPC (`POST /v1/browsers/{b}/rpc`)
Accepts any command envelope and returns the full reply envelope synchronously.
- Cannot create `blocking: true` subscriptions (`400 bad_request`).
- Reserved prefixes (`agent.*`, `session.*`, `hello.*`, `chunk.*`) are forbidden (`403`).

### C. REST Convenience Endpoints (`/v1/browsers/{b}/...`)
Maps REST calls to command envelopes (`allow_blocking=false`) and returns the reply fields directly (without `v`, `type`, `id`).

| Method & Path | Maps To | Notes |
| --- | --- | --- |
| `GET /tabs` | `tab.list` | |
| `POST /tabs` | `tab.open` | Returns `201` |
| `GET /tabs/{t}` | `tab.get` | |
| `DELETE /tabs/{t}` | `tab.close` | |
| `GET /tabs/{t}/screenshot` | `tab.screenshot` | Query: `format=png\|jpeg`, `fullPage=1\|true`. Returns raw image bytes (`image/png` or `image/jpeg`). |
| `POST /tabs/{t}/{action}` | `tab.navigate`, `tab.exec`, or `page.{action}` | `{action}`: `navigate`, `exec`, `query`, `click`, `type`, `press`, `scroll`, `select`, `upload`, `wait_for`, `text`, `html`, `eval`. (`page.rect`, `page.metrics`, `page.pointer_probe` must use `/rpc` or WebSocket.) |
| `GET /cookies` | `cookies.get` | Query: `url`, `name`, `domain`, `cookieStoreId` |
| `POST /cookies` | `cookies.set` | Body may be `{"cookie": {...}}` or the cookie fields directly |
| `DELETE /cookies` | `cookies.remove` / `cookies.clear` | Uses `cookies.remove` if `name` is in query/body, else `cookies.clear` |
| `GET /contexts` | `context.list` | |
| `POST /contexts` | `context.create` | Returns `201` |
| `DELETE /contexts/{c}` | `context.remove` | `c` is `cookieStoreId` |
| `GET /scripts` | `script.list` | |
| `POST /scripts` | `script.register` | Returns `201` |
| `DELETE /scripts/{s}` | `script.unregister` | |
| `GET /modules` | `module.list` | |
| `POST /modules` | `module.load` | Returns `201` |
| `DELETE /modules/{name}` | `module.unload` | |
| `POST /modules/{name}/call` | `module.call` | |
| `POST /input/{action}` | `input.{action}` | |

---

## 6. Envelope Command Reference

All envelopes support `"timeoutMs"` (integer/float in `1..600000`, default `30000`) and `"asBlob": true`.

### `browser.info`
Works in any browser state (even before `ready`).
- Request: `{}`
- Result: `{ "browser": <browser> }`

### `tab.*`

Tab objects have shape:
`{ "tabId": int, "windowId": int, "index": int, "url": str, "title": str, "status": str, "active": bool, "cookieStoreId": str }`.

- **`tab.open`**: `{ "url"?: str, "active"?: bool (default true), "cookieStoreId"?: str, "windowId"?: int, "waitUntil"?: "load"|"domcontentloaded"|"commit"|"none" (default "load"), "timeoutMs"?: int }` → `{ "tab": <tab> }`
- **`tab.navigate`**: `{ "tabId": int, "url": str, "waitUntil"?: "load"|"domcontentloaded"|"commit"|"none", "timeoutMs"?: int }` → `{ "tab": <tab> }`
- **`tab.close`**: `{ "tabId": int }` → `{}`
- **`tab.list`**: `{}` → `{ "tabs": [<tab>, ...] }`
- **`tab.get`**: `{ "tabId": int }` → `{ "tab": <tab> }`
- **`tab.screenshot`**: `{ "tabId": int, "format"?: "png"|"jpeg" (default "png"), "quality"?: num, "scale"?: num, "rect"?: {x, y, width, height}, "fullPage"?: bool }` → `{ "mime": "image/...", "dataB64": "..." }` (or `"data": {"blob": "..."}` with `asBlob: true`)

### `page.*` (Content-Script DOM Actions)

All `page.*` commands take `tabId` (required) and optional `frameId` (default `0`) and `timeoutMs` (default `30000`).
Selectors accept CSS selectors or XPath prefixed with `xpath=` (e.g., `"xpath=//button[text()='OK']"`). Action commands automatically wait until the target element exists in the DOM (up to `timeoutMs`).

- **`page.query`**: `{ "tabId": int, "selector": str, "limit"?: int (default 100) }` → `{ "count": int, "elements": [{ "tag", "id", "text", "attrs", "rect": {x,y,width,height}, "visible", "value"?, "checked"? }] }`
- **`page.click`**: `{ "tabId": int, "selector": str, "offsetX"?: num, "offsetY"?: num, "button"?: "left"|"middle"|"right", "count"?: 1|2|3, "modifiers"?: ["Control"|"Shift"|"Alt"|"Meta"] }` → `{ "x": num, "y": num }`
- **`page.type`**: `{ "tabId": int, "selector": str, "text"?: str, "clear"?: bool, "delayMs"?: num }` → `{ "value": str | null }`
- **`page.press`**: `{ "tabId": int, "key": str, "selector"?: str, "modifiers"?: [...] }` → `{}` (targets `document.activeElement` if `selector` is omitted)
- **`page.scroll`**: `{ "tabId": int, "selector"?: str, "to"?: "top"|"bottom", "x"?: num, "y"?: num, "dx"?: num, "dy"?: num }` → `{ "x": num, "y": num }` (with `selector` and no coords, scrolls element into view)
- **`page.select`**: `{ "tabId": int, "selector": str, "values"?: [str], "labels"?: [str], "indexes"?: [int] }` → `{ "selected": [str] }`
- **`page.upload`**: `{ "tabId": int, "selector": str, "files": [{ "name"?: str, "type"?: str, "dataB64": str }] }` (or `"data": {"blob": "<id>"}`) → `{ "count": int }`
- **`page.wait_for`**: `{ "tabId": int, "selector"?: str, "state"?: "visible"|"attached"|"hidden"|"detached" (default "visible"), "code"?: str, "args"?: any }` → `{ "matched": true, "element"?: ..., "result"?: ... }`
- **`page.text`**: `{ "tabId": int, "selector"?: str }` → `{ "text": str }` (whole `document.body.innerText` if `selector` omitted)
- **`page.html`**: `{ "tabId": int, "selector"?: str, "outer"?: bool (default true) }` → `{ "html": str }`
- **`page.rect`**: `{ "tabId": int, "selector": str, "scrollIntoView"?: bool }` → `{ "x", "y", "width", "height", "cx", "cy" }` (in top-level viewport coords; errors with `cross_origin_frame` if inside a cross-origin iframe)
- **`page.metrics`**: `{ "tabId": int }` → `{ "scrollWidth", "scrollHeight", "innerWidth", "innerHeight", "scrollX", "scrollY", "devicePixelRatio" }`
- **`page.pointer_probe`**: `{ "tabId": int, "settleMs"?: int (default 150), "timeoutMs"?: int (default 2500) }` → `{ "clientX", "clientY" }`
- **`page.eval`**: Alias for `tab.exec`.

### `cookies.*`

- **`cookies.get`**: `{ "url"?: str, "name"?: str, "domain"?: str, "path"?: str, "storeId"?: str, "cookieStoreId"?: str, "secure"?: bool, "session"?: bool }` → `{ "cookies": [...] }`
- **`cookies.set`**: `{ "cookie": { "url": str, "name"?: str, "value"?: str, ... }, "cookieStoreId"?: str }` → `{ "cookie": { ... } }`
- **`cookies.remove`**: `{ "name": str, ...same filters as cookies.get... }` → `{ "removed": int }`
- **`cookies.clear`**: `{ ...same filters as cookies.get... }` → `{ "removed": int }`

### `context.*` (Firefox Containers)

- **`context.list`**: `{}` → `{ "contexts": [...] }`
- **`context.create`**: `{ "name"?: str, "color"?: str (default "blue"), "icon"?: str (default "circle") }` → `{ "context": { ... } }`
- **`context.remove`**: `{ "cookieStoreId": str }` → `{}`

### `ext.*` (Direct WebExtension API Access)

- **`ext.call`**: `{ "api": str, "args"?: array }` → `{ "result": <json-safe> }`
  Calls any `browser.*` function (e.g., `"api": "tabs.reload"`, `"args": [1]`).
- **`ext.eval`**: `{ "code": str, "args"?: any }` → `{ "result": <json-safe> }`
  Runs `code` as an async function body `(browser, args) => { ... }` in the background page.
- **`ext.subscribe`**: `{ "api": str, "args"?: array, "sub"?: str, "persist"?: bool, "blocking"?: bool, "timeoutMs"?: int (default 10000), "onTimeout"?: any }` → `{ "sub": str }`
  Subscribes to any `browser.*` event (e.g., `"webRequest.onBeforeRequest"`).
  - If `blocking: true` (WebSocket only), the browser pauses the event and sends an `ext.event` with a `callId`. The client must reply via `ext.event.reply` before `timeoutMs` or `onTimeout` is returned to Firefox.
  - If `persist: true`, the subscription outlives the session and events broadcast to all sessions.
- **`ext.unsubscribe`**: `{ "sub": str }` → `{}`
- **`ext.subscriptions`**: `{}` → `{ "subscriptions": [{ "sub", "api", "blocking", "persist" }] }`
- **`ext.event.reply`**: `{ "callId": str, "result"?: any, "error"?: str }` → `{}`

### `tab.exec` & `script.*` (Code Execution & Content Scripts)

Code strings are async function bodies (use `return` and `await`).

- **`tab.exec`** (and **`page.eval`**):
  `{ "tabId": int, "code": str, "args"?: any, "world"?: "content"|"page" (default "content"), "frameId"?: int (default 0), "runAt"?: "document_start"|"document_end"|"document_idle", "timeoutMs"?: int }` → `{ "result": any }`
  - `world: "content"` runs in the extension content script world with arguments `(args, foxtrotd)`:
    - `foxtrotd.emit(name, data)` fires a `script.event`.
    - `await foxtrotd.call(name, data)` fires a `script.call` and awaits `script.call.reply` from the client (30 s timeout).
  - `world: "page"` runs in the page's `MAIN` JS world with `(args)` (falling back to `<script>` / `blob:` injection if page CSP blocks `new Function`).
- **`script.register`**:
  `{ "matches": [str], "js": str, "world"?: "content"|"page", "runAt"?: str, "allFrames"?: bool, "excludeMatches"?: [str], "persist"?: bool }` → `{ "script": "<id>" }`
  - In `content` world, `js` receives `(foxtrotd)`.
  - If `persist: true`, saved in `browser.storage.local` across restarts (not tied to session).
- **`script.unregister`**: `{ "script": str }` → `{}`
- **`script.list`**: `{}` → `{ "scripts": [{ "script", "module", "persist", "matches", "runAt", "world" }] }`
- **`script.call.reply`**: `{ "callId": str, "result"?: any, "error"?: str }` → `{}`

### `module.*` (Runtime Add-on Modules)

Load self-contained background logic + content scripts dynamically into the browser.

- **`module.load`**:
  `{ "name": str (^[A-Za-z0-9_.-]{1,64}$), "background"?: str, "contentScripts"?: [...script.register defs...], "config"?: any, "persist"?: bool }` → `{ "module": str }`
  - Loading an existing `name` unloads and replaces the previous module cleanly.
  - `background` runs as an async function body receiving `(browser, module, setTimeout, clearTimeout, setInterval, clearInterval)`, where `browser` automatically tracks event listeners, alarms, and registered content scripts for clean unloading.
  - `module` provides: `name`, `config`, `emit(event, data)`, `handle(method, async (data, sender) => ...)`, `onUnload(fn)`, `log(...args)`, and scoped `storage.{get,set,remove,clear}`.
- **`module.unload`**: `{ "name": str }` → `{}`
- **`module.call`**: `{ "name": str, "method": str, "data"?: any }` → `{ "result": any }`
- **`module.list`**: `{}` → `{ "modules": [{ "name", "persist", "loadedAt", "handlers": [str] }] }`

### `input.*` (Trusted X11 Input via `xdotool`)

Produces OS-level `isTrusted: true` events. Input commands are serialized per browser.

**Targeting** (used by `move`, `click`, `down`, `up`, `type`, `scroll`, and `drag`'s `from`/`to`):
1. Screen coordinates: `{ "screenX": int, "screenY": int }`
2. Element selector: `{ "tabId": int, "selector": str, "frameId"?: int, "offsetX"?: num, "offsetY"?: num, "timeoutMs"?: int, "recalibrate"?: bool }`
3. Viewport coordinates: `{ "tabId": int, "x": num, "y": num, "recalibrate"?: bool }`

Using `selector` or viewport `x`/`y` activates the tab/window and automatically calibrates screen-to-viewport scaling the first time per window (or when `"recalibrate": true` is passed).

- **`input.calibrate`**: `{ "tabId": int }` → `{ "offsetX", "offsetY", "scaleX", "scaleY" }`
- **`input.move`**: `{ <target> }` → `{ "screenX", "screenY" }`
- **`input.click`**: `{ <optional target>, "button"?: "left"|"middle"|"right", "count"?: 1|2|3 }` → `{ "screenX", "screenY" }` (or `{}` if no target)
- **`input.down`** / **`input.up`**: `{ <optional target>, "button"?: "left"|"middle"|"right" }` → `{ "screenX", "screenY" }` (or `{}`)
- **`input.type`**: `{ "text": str, <optional target>, "delayMs"?: 0..2000 (default 12) }` → `{ "screenX", "screenY" }` (or `{}`). If a target is given, clicks it first to focus.
- **`input.key`**: `{ "keys": str | [str] }` → `{}` (`xdotool` key names matching `^[A-Za-z0-9_]+(\+[A-Za-z0-9_]+)*$`, e.g. `"Return"`, `"ctrl+a"`, `["ctrl+l", "BackSpace"]`)
- **`input.scroll`**: `{ <optional target>, "dx"?: int (-200..200), "dy"?: int (-200..200) }` → `{ "screenX", "screenY" }` (or `{}`). Units are wheel notches; positive is right/down.
- **`input.drag`**: `{ "from": <target>, "to": <target>, "tabId"?: int, "frameId"?: int, "steps"?: 1..200 (default 12) }` → `{ "screenX", "screenY" }`

---

## 7. Server-Pushed Events (WebSocket)

Events have no `id` field and include `"v": 2`, `"seq": int`, and `"ts": int` (epoch ms).

| `type` | Payload Fields | Description |
| --- | --- | --- |
| `session.open` | `session`, `browser` | Sent immediately when WebSocket connects |
| `browser.state` | `state`, `error?` | Browser lifecycle transition (`starting`, `ready`, `restarting`, `stopped`, `crashed`) |
| `hello` | `agent`, `protocol`, `browser`, `api`, `modules` | Sent when the add-on connects and reflects `browser.*` APIs |
| `ext.event` | `sub`, `api`, `args`, `callId?`, `deadlineMs?` | Event from `ext.subscribe` (`callId` present when `blocking: true`) |
| `script.event` | `name`, `data`, `tabId`, `frameId`, `url`, `script?` | Emitted by `foxtrotd.emit(...)` in content scripts |
| `script.call` | `name`, `data`, `tabId`, `frameId`, `url`, `script?`, `callId`, `deadlineMs` | Blocking call from `foxtrotd.call(...)`; reply with `script.call.reply` |
| `module.event` | `module`, `name`, `data`, `tabId?`, `frameId?`, `url?` | Emitted by `module.emit(...)` or module content scripts |
| `module.log` | `module`, `args` | Emitted by `module.log(...)` |

---

## 8. Minimal End-to-End Flow

1. **Create an app** (one-time, using admin token; or use the **New application** form on `/admin`):
   ```sh
   curl -s -X POST http://localhost:8787/v1/admin/apps \
     -H "Authorization: Bearer $FOXTROTD_ADMIN_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"name":"demo"}'
   ```
2. **Create a browser** (using returned app token `$T`):
   ```sh
   curl -s -X POST http://localhost:8787/v1/browsers \
     -H "Authorization: Bearer $T" \
     -H "Content-Type: application/json" \
     -d '{"screen":"1280x800","vnc":true}'
   ```
3. **Wait for readiness**: Poll `GET /v1/browsers/<id>` until `"state": "ready"`, or connect immediately to `ws://localhost:8787/v1/browsers/<id>/session` and wait for `{"type": "browser.state", "state": "ready"}`.
4. **Drive the browser** over WebSocket, `POST /v1/browsers/<id>/rpc`, or REST (`/v1/browsers/<id>/tabs`, etc.).
5. **Watch it**: open `http://localhost:8787/admin`, enter the token as the password, and press **open** in the browser's row; this starts the viewer and opens it. Use **restart** and **delete** there to restart or remove the browser, the **Log** under the row to read its log, and the **Downloads** column to fetch files it downloaded (they expire after `FOXTROTD_DOWNLOAD_TTL_S` seconds).
6. **Clean up**: `DELETE /v1/browsers/<id>`.

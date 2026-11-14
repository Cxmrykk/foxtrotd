# Foxtrot (`foxtrotd`) Design Document

Foxtrot (`foxtrotd`) is a multi-tenant manager for remote, headful LibreWolf browsers controlled exclusively through a sideloaded WebExtension (`agent@foxtrotd`) and a native messaging host (`foxtrotd_host`). It does not enable or rely on CDP, WebDriver, WebDriver BiDi, or Marionette.

---

## 1. Architecture Overview

Each running browser instance is composed of four cooperating layers:

1. **Manager (`manager/foxtrotd/`)**: A Python `aiohttp` daemon that manages tenant apps, quotas, persistent profiles, binary blobs, browser process supervision, X11 trusted input, and client HTTP/WebSocket sessions. It also serves the `/admin` page that links to each browser's VNC viewer, restarts browsers and serves their temporary downloads.
2. **Display & Window Environment**: An isolated X server (`Xvfb`, or KasmVNC's `Xkasmvnc`/`Xvnc` when a viewer is requested) paired with `openbox` (configured via `docker/openbox-rc.xml` to maximize normal windows without decorations) and a `dbus-run-session` wrapping `librewolf`.
3. **Native Messaging Host (`native-host/foxtrotd_host.py`)**: A lightweight Python stdio-to-Unix-socket bridge spawned by LibreWolf when the WebExtension calls `browser.runtime.connectNative("foxtrotd_host")`.
4. **WebExtension Agent (`addon/`)**: A persistent Manifest V2 extension (`background.html` + `content/content.js`) that reflects `browser.*` APIs, executes commands across the background page and frame content scripts, and streams browser events back to the manager.

```mermaid
flowchart TD
    Clients["HTTP / WebSocket Clients"]
    Viewers["Web browsers (VNC viewers)"]
    Manager["<b>Manager (Python / aiohttp)</b><br/>- Auth, tenants, quotas, blobs<br/>- Browser process group supervision<br/>- Per-tab page.* lock & event buffer<br/>- Trusted X11 input (xdotool)<br/>- /admin page (restart, downloads)"]
    NativeHost["<b>Native Messaging Host</b><br/>(4-byte len + JSON stdio)"]
    Display["<b>Xvfb / Xkasmvnc</b><br/>+ openbox"]
    Browser["<b>LibreWolf + Agent WebExtension</b><br/>- Background scripts (core, frames,<br/>ext, exec, modules, convenience)<br/>- Content scripts (every frame,<br/>document_start)"]

    Clients --> Manager
    Manager -->|"Unix socket<br/>(NDJSON)"| NativeHost
    Manager -->|"DISPLAY / XAUTHORITY"| Display
    Viewers -->|"KasmVNC web client<br/>(basic auth)"| Display
    NativeHost --> Browser
    Display --> Browser
```

### Design Principles

- **No automation protocols**: `devtools.debugger.remote-enabled`, `devtools.chrome.enabled`, `marionette.*`, and `remote.active-protocols` are forcibly disabled.
- **Generic agent**: `addon/` contains no application-specific logic. Clients build higher-level behaviour using `ext.*`, `tab.*`, `page.*`, `script.register`, or dynamically loaded `module.*` bundles.
- **Headful by default**: Every browser runs against a real X11 framebuffer so layout, fonts, screenshots (`tabs.captureTab`), and OS-level `isTrusted` input work identically to a desktop session.

---

## 2. Provisioning & Disk Layout

Everything required on disk before launching a browser is prepared by `manager/foxtrotd/provision.py`, `Store` (`manager/foxtrotd/store.py`) and `Browser._provision` (`manager/foxtrotd/browser.py`).

### Directory Layout

- **Data directory (`FOXTROTD_DATA`, default `/data`)**:
  - `apps.json`: Atomic JSON store (`0600`) of tenant apps, SHA-256 token hashes, VNC passwords (plaintext, see section 8) and quotas.
  - `apps/<app>/profiles/<profile>/`: Persistent browser profiles (`0700`).
  - `apps/<app>/blobs/<id>` & `<id>.json`: Binary blob payloads and metadata (`id`, `size`, `mime`, `created`).
  - `apps/<app>/browsers/<bid>/`: Per-browser working tree (`0700`), containing:
    - `home/`: Browser `$HOME`, `.librewolf/`, and `.mozilla/`. With a VNC viewer it also holds `.kasmpasswd` (`0600`, the viewer's basic-auth file, rewritten on every start) and an empty `.vnc/`.
    - `downloads/`: The browser's dedicated download directory (`0700`), kept outside `$HOME`. LibreWolf saves downloads here (`browser.download.dir`), and the manager lists, serves and expires them (section 5, "Downloads"). It is removed together with the browser.
    - `profile/`: Ephemeral profile directory when no persistent `profile` is specified.
    - `ext/`: Sideloaded client XPI files (`0.xpi`, `1.xpi`, ...).
    - `browser.log`: Combined stdout/stderr of Xvfb/Xkasmvnc, openbox, and LibreWolf.
- **Runtime directory (`FOXTROTD_RUN`, default `/run/foxtrotd`)**:
  - `<bid>/agent.sock`: Native messaging Unix stream socket (`0600`).
  - `<bid>/Xauthority`: Single wildcard `MIT-MAGIC-COOKIE-1` (`0xFFFF`) cookie (`0600`).
  - `<bid>/`: Also passed as `XDG_RUNTIME_DIR` to LibreWolf.

### Preferences Layering

`provision.build_prefs()` composes preferences in strict precedence order:

1. **`BASELINE_PREFS`**: Preserves cookies/sessions across restarts (`privacy.sanitize.sanitizeOnShutdown: false`, `network.cookie.lifetimePolicy: 0`, `browser.startup.page: 3`), suppresses first-run/prompt dialogs, configures downloads to `browser.download.dir` (set to the browser's `downloads/` directory), enables software rendering (`gfx.webrender.software`, `layers.acceleration.disabled`), enables container tabs (`privacy.userContext.enabled`), and enables sideloaded extensions (`extensions.enabledScopes: 5`, `extensions.startupScanScopes: 1`).
2. **Browser spec options**: `proxy` settings (`http`, `socks4`, `socks5` with `socks_remote_dns: true`, and `bypass` list) and optional `resistFingerprinting`.
3. **Client `prefs`**: Validated against `FORBIDDEN_PREFIXES` and `FORBIDDEN_EXACT` (returns `403 forbidden` on restricted keys).
4. **`ENFORCED_PREFS`**: Applied last so neither baseline nor client overrides can re-enable remote debugging or signature/auto-disable restrictions (`xpinstall.signatures.required: false`, `extensions.autoDisableScopes: 0`, `devtools.debugger.remote-enabled: false`, `devtools.chrome.enabled: false`, `devtools.debugger.prompt-connection: true`, `remote.active-protocols: 0`).

Because LibreWolf enforces its own defaults via AutoConfig, `provision.write_prefs()` writes **both**:
- `<profile>/user.js` (`user_pref(...)`)
- `<home>/.librewolf/librewolf.overrides.cfg` (`pref(...)`)

### Extension Sideloading & Native Host Manifest

- `agent.xpi` is copied to `<profile>/extensions/agent@foxtrotd.xpi`, along with any client-provided XPIs (`<gecko_id>.xpi`).
- `<profile>/addonStartup.json.lz4` is deleted (`force_rescan`) so Gecko discovers newly provisioned XPIs on boot.
- Stale `lock` and `.parentlock` files are unlinked (`clean_locks`) since the manager guarantees exclusive profile ownership.
- `foxtrotd_host.json` is written into both `<home>/.librewolf/native-messaging-hosts/` and `<home>/.mozilla/native-messaging-hosts/`, allowing `agent@foxtrotd`.

### Process Group & Isolation

- **Isolation modes (`ISOLATION`)**:
  - `shared` (default): `docker/entrypoint.sh` drops root privileges via `setpriv` and runs the manager and all browsers as the `foxtrotd` user.
  - `uid`: Requires starting as `root`. The entrypoint populates `/etc/passwd` and `/etc/group` entries (`ft<uid>`) for the UID pool (`FOXTROTD_UID_BASE`..`+FOXTROTD_UID_COUNT`, default `20000`..`20063`). Each browser allocates a free UID, `chown_tree` transfers ownership of `b.dir` (which includes `downloads/`), `b.profile`, and `b.run`, and child processes spawn under that UID/GID.
- **Process group supervision**: The X server (`Xvfb`, or `Xkasmvnc`/`Xvnc` with a viewer) is launched with `-displayfd` and `process_group=0`, making its PID the process group leader (`pgid`). `openbox` and `dbus-run-session -- librewolf --no-remote --new-instance -profile <profile>` join the same `pgid`. Stopping a browser signals the entire process group (`SIGTERM` with 5s grace, then `SIGKILL` with 2s grace).

---

## 3. Native Messaging Bridge

`native-host/foxtrotd_host.py` bridges LibreWolf's native messaging stdio channel to the manager's `AgentLink` client over `$FOXTROTD_SOCKET`.

- **Browser side (stdio)**: 4-byte native-endian unsigned length prefix (`=I`) followed by UTF-8 JSON.
- **Socket side**: Newline-delimited JSON (`\n`), up to `LINE_LIMIT` (`256 MiB`) on the manager reader.
- **Message limit & chunking**: Firefox/LibreWolf rejects host-to-extension messages larger than `1 MiB` (`NATIVE_LIMIT`). When an outbound message exceeds `1 MiB`, `foxtrotd_host.py` splits the raw JSON bytes into `512 KiB` (`CHUNK_RAW`) slices, base64-encodes each part, and sends `{"type": "chunk", "id": mid, "chunkId": ..., "index": ..., "count": ..., "data": ...}` frames. `FT.onNative` in `addon/background/core.js` reassembles and dispatches the original JSON object. Both directions enforce a `64 MiB` (`MAX_MESSAGE`) cap.
- **Routing & `hello` replay**:
  - Messages with a string `id` are tracked in `owners[mid] = cid` so replies return only to the socket client that issued the request.
  - Messages without an `id` are events and broadcast to all connected socket clients.
  - The most recent `hello` event is cached by the host and replayed immediately whenever a new socket client connects, allowing the manager to reconnect cleanly.
  - `host.ping` is answered directly by the native host without involving the browser.

---

## 4. Protocol & Envelopes

All manager/client/agent messages use protocol version `v: 2`.

### Envelope Types

- **Command**: `{ "v": 2, "type": "<cmd>", "id": "<id>", ... }`
  - Success reply: `{ "v": 2, "type": "<cmd>.result", "id": "<id>", ... }`
  - Error reply: `{ "v": 2, "type": "error", "id": "<id>", "error": "<code>", "detail": "<message>" }`
- **Event (server-pushed, no `id`)**: `{ "v": 2, "type": "<event>", "seq": <int>, "ts": <epoch_ms>, ... }`
  - Broadcast events (`session` omitted) are retained in the browser's circular `events` buffer (`FOXTROTD_EVENT_BUFFER`, default `2000`) for WebSocket `?since=<seq>` replay.
  - Session-scoped events (`session` set by the agent) are delivered only to that WebSocket session and are not stored in the replay buffer.
- **Client-answered calls**: Blocking hooks (`ext.event` with `blocking: true` and `script.call`) carry `callId` and `deadlineMs`. The client responds with `ext.event.reply` or `script.call.reply` containing `callId` and either `result` or `error`.

### Binary & Serialization Handling

- **`FT.jsonSafe` / `content.js` `safe()`**: Sanitizes arbitrary JS values before crossing `postMessage` / native messaging boundaries: `ArrayBuffer` and typed arrays become `{ "b64": "..." }`, `Date` becomes ISO-8601 strings, `Error` becomes `{ name, message, stack }`, DOM `Node`s serialize to element summaries (`tag`, `id`, `text`, `attrs`, `rect`, `visible`, `value`, `checked`), non-finite numbers (`NaN`, `Infinity`) become `null`, and cyclic references beyond depth 32 become `null`.
- **Blob inlining (`store.inline_blobs`)**: Before forwarding a command to the browser, the manager recursively rewrites any object `foo: {"blob": "<id>"}` into `fooB64: "<base64>"`.
- **Blob externalisation (`store.externalise`)**: If a client sets `"asBlob": true` on a command, top-level `*B64` string fields in the reply (such as `dataB64` from `tab.screenshot`) are stored as blobs and replaced with `<prefix>: {"blob": "<id>"}`.

---

## 5. Manager, Multi-Tenancy & Lifecycle

### Tenants & Quotas

`Store` persists apps in `apps.json`. Tokens are generated with `secrets.token_urlsafe(32)`, stored only as SHA-256 hex digests, and verified in constant time. Default app quotas are:
- `maxBrowsers`: `4`
- `maxProfiles`: `32`
- `maxBlobBytes`: `1 GiB` (`1 << 30`)

Every app also has a `vncPassword` (12 characters from `secrets.token_urlsafe(9)`), created with the app. Apps loaded from an `apps.json` written before VNC passwords existed are given one on startup.

### VNC Viewers (KasmVNC)

A browser created with `vnc` runs `Xkasmvnc`/`Xvnc` (KasmVNC) instead of `Xvfb`. KasmVNC serves its web client and the WebSocket endpoint on one port, so a viewer is just a URL.

- **Ports**: The viewer's `-websocketPort` comes from the pool `FOXTROTD_VNC_PORT_BASE`..`+FOXTROTD_VNC_PORT_COUNT` (default `5900`..`5963`). The native RFB port (`-rfbport`) is the viewer port + 1000. It is not published by `docker-compose.yml` and is never advertised; see section 8 for why it must stay unpublished.
- **Authentication**: The web port requires basic auth with the user `FOXTROTD_VNC_USER` (default `foxtrot`). `Browser._write_kasmpasswd()` runs `kasmvncpasswd` for the browser's `$HOME` on every start and the X server reads that file through `-KasmPasswordFile`. Viewers cannot run without a password. KasmVNC's web client cannot answer an RFB-level password challenge (with the default `VncAuth` it fails with "No password configured for VNC Auth"), so the X server runs with `-SecurityTypes None`: basic auth on the web port is the only gate.
- **Password selection**: A browser uses its own password if one was passed in `vnc: {"password": ...}`, otherwise the application's `vncPassword` (`Browser.vnc_secret`). The application's password is therefore shared by all of its browsers by default. A rotated password (`POST /v1/admin/apps/{app}/vnc-password`) applies when a browser next starts, because the file is regenerated during provisioning.
- **Transport**: Plain HTTP by default. `FOXTROTD_VNC_TLS` adds `-sslOnly -cert -key` (the files must be readable by the browser's user). A TLS-terminating reverse proxy is the alternative.
- **Discovery**: The `/admin` page (section 9) lists every viewer with a link that carries the login.

### Downloads

Files that LibreWolf downloads are saved to the browser's dedicated `downloads/` directory (section 2) and are offered temporarily.

- **Visibility**: `Browser.list_downloads()` returns finished regular files only. Files ending in `.part` (Firefox's in-progress files), symlinks, other non-regular files, names that cannot be encoded as UTF-8 and expired files are skipped. Each entry has `name`, `size`, `modified` and, when a TTL is configured, `expires`.
- **Expiry**: `FOXTROTD_DOWNLOAD_TTL_S` (default `3600`; `0` disables expiry) is measured from the file's `st_ctime`, not its `st_mtime`. Firefox can stamp a download with the server's `Last-Modified`, which would make a fresh file look old, while the rename of the finished `.part` file always updates the ctime. Expired files are hidden immediately and `Registry._reap` (every 5 seconds) calls `Browser.purge_downloads()` for each browser in an executor to delete them, including stale `.part` files. Removing a browser removes its whole directory.
- **Access**: The same files are reachable through `GET /v1/browsers/{b}/downloads[/{name}]` (app token) and the links on `/admin` (`GET /admin/downloads/{b}/{name}`, admin or app token). `"downloads": "deny"` at browser creation cancels downloads in the add-on instead.
- **Safe handling**: See section 8. All file access uses `O_NOFOLLOW` relative to a directory file descriptor, and responses are forced to be attachments.

### Browser State Machine

```
create() ──► starting ──(hello + _after_hello ok)──► ready
                ▲                                      │
                │         (link down)                  │ (process exits /
                └──────────────────────────────────────┤  launch fails)
                                                       ▼
  stopped ◄── stop() / idleTimeoutS              restarting ──(>=5 fails in 60s)──► crashed
```

- When the agent connects (or reconnects), it sends `hello` containing browser info, loaded modules, and `FT.reflect()` output (all callable `browser.*` methods and subscribable events up to depth 4).
- `_after_hello()` pushes `agent.configure` (proxy credentials, dialog override script, download deny listener) and any startup `modules` before transitioning state to `ready`.
- Crash supervision retries with exponential backoff `min(0.5 * 2^(failures - 1), 8)` seconds; 5 failures inside a 60-second window moves the browser to `crashed`.
- `Browser.restart()` (used by `POST /v1/browsers/{b}/restart` and the Restart button on `/admin`) runs `stop()` then `start()` under a per-browser lock, so repeated clicks cannot interleave two stop/start sequences. It also revives `stopped` and `crashed` browsers. The profile and the download directory survive a restart.
- A background reaper checks every 5 seconds. It stops browsers with no active WebSocket sessions whose `last_activity` exceeds `idleTimeoutS`, and deletes expired downloads.

### Ordering, Timeouts & Sessions

- **Per-tab serialization**: `page.*` commands carrying an integer `tabId` acquire an `asyncio.Lock` per `tabId` so DOM interactions on the same tab do not interleave, while commands on different tabs or non-`page.*` commands run concurrently.
- **Timeout layering**: The manager enforces `timeoutMs + 3s` on `AgentLink.request`, `frames.js` enforces `timeoutMs + 1s`, and `content.js` enforces `timeoutMs`, ensuring the innermost layer reports accurate timeout errors first.
- **Session overflow & cleanup**: Each WebSocket `Session` has an outbound `asyncio.Queue(maxsize=10000)`. If a slow client overflows the queue, the manager closes the WebSocket with code `1013`. When a WebSocket disconnects, the manager sends `session.close` to the add-on, triggering all `FT.disposers` to remove non-persistent `ext.subscribe` listeners, unregister non-persistent `script.register` scripts, and resolve pending `FT.calls` with their fallbacks.

---

## 6. WebExtension Agent (`addon/`)

`background.html` loads `core.js`, `frames.js`, `ext.js`, `exec.js`, `modules.js`, `convenience.js`, and `main.js` in order.

### 6.1 Convenience Layer (`convenience.js`, `frames.js`, `content.js`)

- **`tab.*`**: `tab.open` and `tab.navigate` wrap `browser.tabs.create`/`update` with `navWatch()`, a `webNavigation` listener (`onCommitted`, `onDOMContentLoaded`, `onCompleted`, `onErrorOccurred`) on top-level `frameId === 0` that waits until `waitUntil` (`load`, `domcontentloaded`, `commit`, or `none`). Internal/non-HTTP schemes (`about:`, `moz-extension:`, etc.) skip `navWatch`. `tab.screenshot` uses `browser.tabs.captureTab` (supporting `fullPage` via `page.metrics`).
- **`page.*`**: Dispatched over `FT.frames.call(tabId, frameId, ...)`.
  - Every frame runs `content/content.js` at `document_start`, connecting a `foxtrotd` `runtime.Port` keyed by `${tabId}:${frameId}`.
  - `FT.frames.getPort` waits up to `min(timeoutMs, 10000)` ms for a newly navigating frame's content script port to connect.
  - `content.js` locates elements (`locate`) using `MutationObserver` plus a `100ms` interval fallback, supporting CSS selectors and `xpath=` expressions.
  - `page.click`, `page.type`, `page.press`, `page.select`, and `page.upload` dispatch synthetic DOM/Pointer/Mouse/Keyboard/Input events (`isTrusted: false`).
  - `page.rect` computes viewport coordinates across nested same-origin iframes by walking `window.frameElement` (`frameOffset()`), returning `cross_origin_frame` if blocked by origin isolation.
- **`cookies.*` & `context.*`**: Wraps `browser.cookies.*` (passing `firstPartyDomain: null` and `partitionKey: {}` to avoid filtering out partitioned/FPI cookies unless specified) and `browser.contextualIdentities.*`.

### 6.2 WebExtension RPC & `ext.eval` (`ext.js`)

- `ext.call`: Walks `browser.<path>` via `FT.resolveApi` and invokes the method with `args`.
- `ext.eval`: Compiles `new AsyncFunction("browser", "args", code)` in the background page (permitted by the add-on's CSP `'unsafe-eval'`) and returns `FT.jsonSafe(result)`.
- `ext.subscribe`: Attaches a listener to any `browser.*` event with optional extra arguments (such as `webRequest` filter/extraInfoSpec).
  - Non-blocking subscriptions emit `ext.event`.
  - Blocking subscriptions (`blocking: true`, WebSocket-only) call `FT.askClient()`, returning a `Promise` to Firefox that resolves when the client sends `ext.event.reply`, or falls back to `onTimeout` when `timeoutMs` expires or the session disconnects.
  - `persist: true` sets `session = null` so the subscription survives session close and broadcasts to all sessions.

### 6.3 Code Execution & Registered Scripts (`exec.js`)

- **`tab.exec` / `page.eval`**:
  - `world: "content"` (default): Runs via `browser.tabs.executeScript` in the extension's isolated content world with `(args, foxtrotd)`. `foxtrotd.emit(name, data)` sends `script.event`; `await foxtrotd.call(name, data)` sends `script.call` and waits up to 30 seconds for `script.call.reply`.
  - `world: "page"`: Runs `ftPageRunner` via `browser.scripting.executeScript({ world: "MAIN", injectImmediately: true })`. If the page's CSP forbids `new Function` (throwing `EvalError`), it falls back to `content.js`'s `injectPage()`, which attempts an inline `<script>` communicating via randomized `CustomEvent` tokens and, if blocked by CSP, falls back to a `blob:` URL `<script src>` element.
- **`script.register`**: Validates syntax with `AsyncFunction` and registers via `browser.contentScripts.register` (the only WebExtension API accepting dynamic JS code strings). Page-world registered scripts are bootstrapped from a content-world stub calling `__foxtrotd.injectPage(...)`. Scripts with `persist: true` are stored in `browser.storage.local` under `ft:scripts` and restored on browser startup. Script IDs prefixed with `agent:` (such as `agent:dialogs`) are internal and hidden from `script.list` / `script.unregister`.

### 6.4 Runtime Modules (`modules.js`)

Modules allow clients to deploy persistent or per-session add-on extensions dynamically without building an XPI:

- `module.load` accepts `name`, `background` JS code, `contentScripts` definitions, `config`, and `persist`. Loading an existing `name` first cleanly unloads the previous instance.
- `background` executes with `(browser, module, setTimeout, clearTimeout, setInterval, clearInterval)`:
  - `browser` is wrapped in a `trackedBrowser` `Proxy` (wrapping empty objects to avoid Proxy invariant errors) that records `*.addListener`, `alarms.create`, `contentScripts.register`, and `scripting.registerContentScripts`.
  - Timer functions are shadowed so active timers are tracked.
  - `module` provides `name`, `config`, `emit(event, data)`, `handle(method, fn)`, `onUnload(fn)`, `log(...args)`, and `storage.{get, set, remove, clear}` scoped to `mod:<name>:`.
- `module.unload` runs `onUnload` callbacks, removes tracked event listeners, clears alarms, unregisters content scripts, and clears timers.
- Module content scripts share the `r:<scriptId>` owner tag, routing `foxtrotd.emit(...)` to `module.event` and `foxtrotd.call(...)` directly to `FT.invokeModule(...)` in the background page.
- Persistent modules are saved under `ft:modules` in `browser.storage.local` and restored automatically on startup.

---

## 7. Trusted X11 Input (`manager/foxtrotd/input.py`)

Synthetic DOM events (`page.click`, `page.type`) set `event.isTrusted === false`. For workflows requiring real OS-level input (`isTrusted: true`, native focus, drag-and-drop, file dialogs, or canvas/cross-origin interaction), `input.*` drives `xdotool` against the browser's `$DISPLAY` and `$XAUTHORITY`.

- **Serialization**: All `input.*` commands on a browser acquire `Input.lock` so pointer moves, clicks, and typing never interleave.
- **Targeting & Calibration**:
  - Targets may be raw `screenX`/`screenY`, a `tabId` + CSS/XPath `selector` (resolved via `page.rect`), or `tabId` + viewport `x`/`y`.
  - When targeting a tab, `_activate` switches to the tab (`tabs.update`) and focuses its window (`windows.update`).
  - Because browser chrome (address bar, tabs) and DPI scaling offset the viewport inside the X11 screen, the first calibrated input on a window runs `_calibrate(tabId)`: it moves the pointer with `xdotool` to pairs of screen candidate fractions (`CANDIDATES`) while arming `page.pointer_probe` (which listens for `isTrusted` `mousemove` events and resolves once settled). Two valid hits yield an affine transform `screen = offset + scale * client` cached per `windowId` (`self.calib`), invalidated on process restart or refreshed with `"recalibrate": true`.
- **Actions**: `calibrate`, `move`, `click`, `down`, `up`, `type`, `key` (validated against `KEY_RE`), `scroll` (X11 buttons 4/5/6/7), and `drag` (linear interpolation across `steps` with `try/finally` `mouseup`).

---

## 8. Security & Isolation Model

- **Authentication**: Admin routes (`/v1/admin/*`) validate against `FOXTROTD_ADMIN_TOKEN` via `hmac.compare_digest`. Tenant routes validate app bearer tokens against SHA-256 hashes in `apps.json`. The `/admin` pages accept either token, as a Basic-auth password or a Bearer token, and show or act on only what that token may see.
- **Tenant scoping**: Browsers, profiles, and blobs are strictly scoped to the authenticated app; cross-app lookups return `404 not_found`. An app token on `/admin` lists only that app's browsers and can only restart them or fetch their downloads.
- **`/admin` forms (CSRF)**: Browsers resend cached Basic credentials on cross-site requests, so the Restart form (`POST /admin/browsers/{b}/restart`) carries a stateless CSRF token: `HMAC-SHA256(admin token, "restart:<browser id>:<login token>")`. It is bound to the browser and to the login that rendered the page, and it is checked with `hmac.compare_digest`. A missing or wrong token answers `403 forbidden`. `GET` requests never change state.
- **Downloads are untrusted content**: Download files come from arbitrary web pages and are served from the same origin as `/admin`, which displays VNC passwords. To keep a downloaded HTML or SVG file from running script there:
  - Every download response is `Content-Type: application/octet-stream` with `Content-Disposition: attachment`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox` and `Cache-Control: no-store`.
  - Files are streamed from an open file descriptor; `Range` and `HEAD` are intentionally not supported.
  - In `ISOLATION=uid` mode the browser owns its directory while the manager runs as root. The manager therefore opens `downloads/` with `O_DIRECTORY | O_NOFOLLOW`, then opens, stats and deletes entries relative to that descriptor with `O_NOFOLLOW`. Symlinks, FIFOs and other special files are ignored or refused (`O_NONBLOCK` keeps a planted FIFO from blocking the manager), so a browser cannot make the manager serve or delete files elsewhere.
  - Only the TTL bounds disk use; there is no per-browser size cap.
- **VNC passwords**:
  - Viewers always require basic auth on their web port. Passwords are 6-64 printable ASCII characters without spaces, validated by `check_vnc_password`.
  - Application VNC passwords are stored in plaintext in `apps.json` (`0600`) because the manager must hand them to `kasmvncpasswd` on every start and show them on `/admin`. Treat the data volume accordingly.
  - The links on `/admin` embed the login. The page is sent with `Cache-Control: no-store` and `Referrer-Policy: no-referrer`, and its links use `rel="noopener noreferrer"`.
  - Basic auth over plain HTTP is not confidential on the wire. Use `FOXTROTD_VNC_TLS` or a TLS-terminating proxy when the network is not trusted.
  - **The internal RFB port (viewer port + 1000) has no authentication.** The web client cannot answer an RFB password challenge, so the X server runs with `-SecurityTypes None`, and the port listens on all interfaces inside the container. Its only protection is that it is not published. Never publish `FOXTROTD_VNC_PORT_BASE + 1000` and up, never run the container with `network_mode: host`, and keep untrusted containers off its Docker network. It cannot be bound to loopback with `-localhost`: together with `-interface 0.0.0.0` KasmVNC then fails to start with "Address already in use". In `ISOLATION=uid` mode, processes of other browsers in the same container can also reach it; moving the RFB listener to a permissioned Unix socket would close that gap.
- **Path traversal & input validation**:
  - App and profile names must match `^[a-z0-9][a-z0-9_-]{0,62}$`.
  - Blob IDs must match `^[0-9a-f]{32}$`.
  - Download names must equal their own basename, not be `.`/`..`, contain no NUL and not end in `.part`; the file is then opened with `O_NOFOLLOW` relative to the `downloads/` descriptor and must be a regular, unexpired file.
  - Extension gecko IDs are validated against `GECKO_ID_RE` and cannot collide with `agent@foxtrotd`.
- **Privilege boundaries**:
  - Reserved envelope prefixes (`agent.*`, `session.*`, `hello.*`, `chunk.*`) are rejected with `403 forbidden` from client RPC/WebSocket paths.
  - Debugging and security prefs (`devtools.debugger.*`, `remote.*`, `marionette.*`, `devtools.chrome.enabled`, `xpinstall.signatures.required`, `extensions.autoDisableScopes`) cannot be modified by clients.
  - Unix socket (`0600`), `Xauthority` (`0600`), `.kasmpasswd` (`0600`), and per-browser directories including `downloads/` (`0700`) prevent cross-UID eavesdropping in `ISOLATION=uid` mode.
- **Proxy auth & unattended policies (`agent.configure`)**:
  - `proxyAuth` installs a blocking `webRequest.onAuthRequired` listener for `isProxy` challenges and tracks `requestId` in a 60s `seen` set, cancelling repeated attempts so invalid proxy credentials fail instead of hanging on a native auth prompt.
  - `dialogs: "accept"|"dismiss"` injects a page-world `document_start` script stubbing `alert`/`confirm`/`prompt`.
  - `downloads: "deny"` cancels and erases new downloads via `downloads.onCreated`.

---

## 9. HTTP + WebSocket API (`manager/foxtrotd/api.py`)

The manager exposes all functionality over port `8787` (configurable via `FOXTROTD_PORT`) with three command transports:

1. **WebSocket Session (`GET /v1/browsers/{b}/session`)**: Supports concurrent in-flight envelopes (each envelope runs in its own `asyncio.Task` so `ext.event.reply` and `script.call.reply` can overtake blocking commands), server-pushed events, and `?since=<seq>` reconnect replay.
2. **Synchronous RPC (`POST /v1/browsers/{b}/rpc`)**: Executes a single non-blocking envelope and returns the full reply envelope.
3. **REST Convenience Routes (`/v1/browsers/{b}/...`)**: Maps standard REST verbs/paths onto envelopes (`allow_blocking=false`) and unwraps protocol metadata (`v`, `type`, `id`), returning binary image bytes directly on `GET /tabs/{t}/screenshot`.

The same port serves a human-facing page and its two actions:

- **`GET /admin`** (and `GET /`, which redirects to it) answers `401` with a Basic-auth challenge until a token is supplied as the password. It then renders plain server-side HTML, with no JavaScript: one section per visible app (all apps for the admin token, one for an app token) with the app's VNC login and a table of its browsers (state, profile, screen, viewer link, downloads, and a Restart button). The viewer host is `FOXTROTD_VNC_HOST` or the host of the request. `Api._page_auth` resolves the login to `(is_admin, app, token)` and `Api._page_browser` scopes a browser id to what that login may see.
- **`POST /admin/browsers/{b}/restart`** checks the CSRF token, restarts the browser with `Browser.restart()` and answers `303` back to `/admin`.
- **`GET /admin/downloads/{b}/{name}`** streams one finished download to the page's login using the same code path as `GET /v1/browsers/{b}/downloads/{name}` (`Api._send_download`).

Protocol errors (`Problem` in `manager/foxtrotd/errors.py`) map uniformly to HTTP status codes for REST/RPC calls and to `{ "type": "error", "error": "...", "detail": "..." }` envelopes over WebSocket.

For the full endpoint, command envelope, and event reference, see [API.md](API.md).


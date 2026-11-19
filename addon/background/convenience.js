"use strict";

// 6.1 Convenience layer: tab.*, page.*, cookies.*, context.*
const tabInfo = (t) => ({
  tabId: t.id,
  windowId: t.windowId,
  index: t.index,
  url: t.url,
  title: t.title,
  status: t.status,
  active: t.active,
  cookieStoreId: t.cookieStoreId,
});

const needTab = (m) => {
  if (typeof m.tabId !== "number") throw new FT.Err("bad_request", "tabId required");
  return m.tabId;
};

const waitMode = (m) => {
  const w = m.waitUntil === undefined ? "load" : m.waitUntil;
  if (w === "none") return null;
  if (w === "load" || w === "domcontentloaded" || w === "commit") return w;
  throw new FT.Err("bad_request", "waitUntil must be load, domcontentloaded, commit or none");
};

// ---- navigation errors ------------------------------------------------------
// Firefox reports webNavigation errors as "Error code <nsresult>" (a decimal
// number), not by name, so the codes have to be decoded here.
const NAV_ERRORS = new Map([
  [0x80004004, "NS_ERROR_ABORT"],
  [0x804b0001, "NS_BINDING_FAILED"],
  [0x804b0002, "NS_BINDING_ABORTED"],
  [0x804b0003, "NS_BINDING_REDIRECTED"],
  [0x804b0004, "NS_BINDING_RETARGETED"],
  [0x804b000a, "NS_ERROR_MALFORMED_URI"],
  [0x804b000d, "NS_ERROR_CONNECTION_REFUSED"],
  [0x804b000e, "NS_ERROR_NET_TIMEOUT"],
  [0x804b0010, "NS_ERROR_OFFLINE"],
  [0x804b0012, "NS_ERROR_UNKNOWN_PROTOCOL"],
  [0x804b0013, "NS_ERROR_PORT_ACCESS_NOT_ALLOWED"],
  [0x804b0014, "NS_ERROR_NET_RESET"],
  [0x804b001d, "NS_ERROR_CORRUPTED_CONTENT"],
  [0x804b001e, "NS_ERROR_UNKNOWN_HOST"],
  [0x804b001f, "NS_ERROR_REDIRECT_LOOP"],
  [0x804b002a, "NS_ERROR_UNKNOWN_PROXY_HOST"],
  [0x804b0047, "NS_ERROR_NET_INTERRUPT"],
  [0x804b0048, "NS_ERROR_PROXY_CONNECTION_REFUSED"],
  [0x804b004c, "NS_ERROR_NET_PARTIAL_TRANSFER"],
  [0x804b004d, "NS_ERROR_LOAD_SHOWED_ERRORPAGE"],
  [0x805d0021, "NS_ERROR_PARSED_DATA_CACHED"],
]);

// A load that was cancelled or replaced by another one (process switch, a
// redirect, a script-driven reload, navigating away from a page that was still
// loading). None of these mean the navigation we are waiting for failed.
const BENIGN_NAV_ERRORS = new Set([
  "NS_BINDING_ABORTED",
  "NS_BINDING_REDIRECTED",
  "NS_ERROR_ABORT",
  "NS_ERROR_PARSED_DATA_CACHED",
]);

// How long a real error may stand before it fails the navigation. A commit
// arriving in that window (a retry, a reload by a challenge page) replaces it.
const NAV_ERROR_GRACE_MS = 1000;

const navError = (raw) => {
  const text = String(raw || "navigation failed");
  const named = /NS_[A-Z0-9_]+/.exec(text);
  if (named) return { name: named[0], text };
  const num = /(\d{6,})/.exec(text);
  const name = num ? NAV_ERRORS.get(Number(num[1])) || null : null;
  return { name, text: name ? `${name} (${text})` : text };
};

const navFailed = (f) =>
  new FT.Err("navigation_failed", f.event.url ? `${f.info.text}: ${f.event.url}` : f.info.text);

// True once the tab reports a finished, real document.
const tabSettled = async (tabId) => {
  let tab;
  try {
    tab = await browser.tabs.get(tabId);
  } catch (e) {
    throw new FT.Err("navigation_failed", "the tab was closed while loading");
  }
  return tab.status === "complete" && !!tab.url && tab.url !== "about:blank";
};

// After an error was replaced by a later commit: is the tab showing a network
// error page rather than the site? Error pages are privileged, so script
// injection fails on them.
const showsErrorPage = async (tabId) => {
  try {
    const results = await browser.tabs.executeScript(tabId, { code: "document.documentURI", runAt: "document_start" });
    const uri = results && results[0];
    return typeof uri !== "string" || /^about:(neterror|certerror|blocked)/i.test(uri);
  } catch (e) {
    return true;
  }
};

// Collects top-frame navigation events from before the navigation is started.
const navWatch = () => {
  const events = [];
  let notify = null;
  const mk = (kind) => (d) => {
    if (d.frameId !== 0) return;
    events.push({ kind, tabId: d.tabId, url: d.url, error: d.error });
    if (notify) notify();
  };
  const onCommit = mk("commit");
  const onDcl = mk("domcontentloaded");
  const onLoad = mk("load");
  const onError = mk("error");
  browser.webNavigation.onCommitted.addListener(onCommit);
  browser.webNavigation.onDOMContentLoaded.addListener(onDcl);
  browser.webNavigation.onCompleted.addListener(onLoad);
  browser.webNavigation.onErrorOccurred.addListener(onError);

  const finish = async (tabId, earlierError) => {
    if (earlierError && (await showsErrorPage(tabId))) throw navFailed(earlierError);
  };

  return {
    stop() {
      browser.webNavigation.onCommitted.removeListener(onCommit);
      browser.webNavigation.onDOMContentLoaded.removeListener(onDcl);
      browser.webNavigation.onCompleted.removeListener(onLoad);
      browser.webNavigation.onErrorOccurred.removeListener(onError);
    },
    async wait(tabId, until, timeoutMs) {
      const deadline = Date.now() + timeoutMs;
      let held = null; // the real error currently in its grace period
      for (;;) {
        let committed = false; // a top-level commit happened after the watch started
        let aborted = false; // a load was cancelled or replaced
        let failure = null; // latest real error not followed by a commit
        let replaced = null; // a real error that a later commit replaced
        let reached = false;
        for (const e of events) {
          if (e.tabId !== tabId) continue;
          if (e.kind === "error") {
            const info = navError(e.error);
            if (info.name && BENIGN_NAV_ERRORS.has(info.name)) {
              aborted = true;
              continue;
            }
            failure = { event: e, info };
            continue;
          }
          if (e.kind === "commit") {
            committed = true;
            if (failure) {
              replaced = failure;
              failure = null;
            }
          }
          // load / domcontentloaded count only after our own commit, so late
          // events from the previous document are ignored.
          if (e.kind === until && (until === "commit" || committed)) {
            reached = true;
            break;
          }
        }

        if (reached) return finish(tabId, replaced || failure);

        if (failure) {
          if (!held || held.event !== failure.event) held = { event: failure.event, since: Date.now() };
          if (Date.now() - held.since >= NAV_ERROR_GRACE_MS) throw navFailed(failure);
        } else {
          held = null;
        }

        // A missed webNavigation event must not stall the wait: once our
        // document has committed, the tab's own status is enough.
        if (committed && !failure && until !== "commit" && (await tabSettled(tabId))) {
          return finish(tabId, replaced);
        }

        const left = deadline - Date.now();
        if (left <= 0) {
          if (!failure && (committed || aborted) && (await tabSettled(tabId))) return finish(tabId, replaced);
          if (failure) throw navFailed(failure);
          throw new FT.Err("timeout", `navigation did not reach "${until}" in ${timeoutMs} ms`);
        }
        await new Promise((r) => {
          notify = r;
          setTimeout(r, Math.min(left, 250));
        });
      }
    },
  };
};

const waitable = (url) => typeof url === "string" && !/^(about|moz-extension|chrome|resource|view-source|javascript|data):/i.test(url);

FT.handlers.set("tab.open", async (m) => {
  const until = waitMode(m);
  const watch = until && waitable(m.url) ? navWatch() : null;
  try {
    const props = { active: m.active !== false };
    if (m.url) props.url = m.url;
    if (m.cookieStoreId) props.cookieStoreId = m.cookieStoreId;
    if (typeof m.windowId === "number") props.windowId = m.windowId;
    const tab = await browser.tabs.create(props);
    if (watch) await watch.wait(tab.id, until, m.timeoutMs || 30000);
    return { tab: tabInfo(await browser.tabs.get(tab.id)) };
  } finally {
    if (watch) watch.stop();
  }
});

FT.handlers.set("tab.navigate", async (m) => {
  const tabId = needTab(m);
  if (typeof m.url !== "string") throw new FT.Err("bad_request", "url required");
  const until = waitMode(m);
  const watch = until && waitable(m.url) ? navWatch() : null;
  try {
    await browser.tabs.update(tabId, { url: m.url });
    if (watch) await watch.wait(tabId, until, m.timeoutMs || 30000);
    return { tab: tabInfo(await browser.tabs.get(tabId)) };
  } finally {
    if (watch) watch.stop();
  }
});

FT.handlers.set("tab.close", async (m) => {
  await browser.tabs.remove(needTab(m));
  return {};
});

FT.handlers.set("tab.list", async () => ({ tabs: (await browser.tabs.query({})).map(tabInfo) }));

FT.handlers.set("tab.get", async (m) => ({ tab: tabInfo(await browser.tabs.get(needTab(m))) }));

FT.handlers.set("tab.screenshot", async (m) => {
  const tabId = needTab(m);
  const format = m.format === "jpeg" ? "jpeg" : "png";
  const opts = { format };
  if (typeof m.quality === "number") opts.quality = m.quality;
  if (typeof m.scale === "number") opts.scale = m.scale;
  if (m.rect && typeof m.rect === "object") {
    opts.rect = m.rect;
  } else if (m.fullPage) {
    const d = await FT.frames.call(tabId, 0, "metrics", {}, 5000);
    opts.rect = { x: 0, y: 0, width: d.scrollWidth, height: d.scrollHeight };
  }
  const url = await browser.tabs.captureTab(tabId, opts);
  return { mime: `image/${format}`, dataB64: url.slice(url.indexOf(",") + 1) };
});

// page.* commands run in the content script of the target frame.
for (const name of ["query", "click", "type", "press", "scroll", "select", "upload", "wait_for", "text", "html", "rect", "metrics", "pointer_probe"]) {
  FT.handlers.set(`page.${name}`, async (m) => {
    const value = await FT.frames.call(needTab(m), m.frameId || 0, name, m, m.timeoutMs);
    return value && typeof value === "object" && !Array.isArray(value) ? value : { result: value };
  });
}

// ---- cookies ----------------------------------------------------------------

const cookieFilter = (m) => {
  // null firstPartyDomain / empty partitionKey: do not filter on either.
  const f = { firstPartyDomain: null, partitionKey: {} };
  for (const k of ["url", "name", "domain", "path", "storeId", "secure", "session"]) {
    if (m[k] !== undefined && m[k] !== null) f[k] = m[k];
  }
  if (m.cookieStoreId) f.storeId = m.cookieStoreId;
  return f;
};

const cookieUrl = (c) => `${c.secure ? "https" : "http"}://${c.domain.replace(/^\./, "")}${c.path}`;

const removeCookie = (c) =>
  browser.cookies.remove({
    url: cookieUrl(c),
    name: c.name,
    storeId: c.storeId,
    firstPartyDomain: c.firstPartyDomain,
    partitionKey: c.partitionKey,
  });

FT.handlers.set("cookies.get", async (m) => ({ cookies: await browser.cookies.getAll(cookieFilter(m)) }));

FT.handlers.set("cookies.set", async (m) => {
  const details = m.cookie && typeof m.cookie === "object" ? { ...m.cookie } : null;
  if (!details || typeof details.url !== "string") throw new FT.Err("bad_request", "cookie.url required");
  if (m.cookieStoreId && !details.storeId) details.storeId = m.cookieStoreId;
  return { cookie: await browser.cookies.set(details) };
});

FT.handlers.set("cookies.remove", async (m) => {
  if (typeof m.name !== "string") throw new FT.Err("bad_request", "name required (use cookies.clear to remove many)");
  const found = await browser.cookies.getAll(cookieFilter(m));
  for (const c of found) await removeCookie(c);
  return { removed: found.length };
});

FT.handlers.set("cookies.clear", async (m) => {
  const found = await browser.cookies.getAll(cookieFilter(m));
  for (const c of found) await removeCookie(c);
  return { removed: found.length };
});

// ---- contexts (Firefox containers) ------------------------------------------

FT.handlers.set("context.list", async () => ({ contexts: await browser.contextualIdentities.query({}) }));

FT.handlers.set("context.create", async (m) => ({
  context: await browser.contextualIdentities.create({
    name: m.name || `ctx-${Date.now().toString(36)}`,
    color: m.color || "blue",
    icon: m.icon || "circle",
  }),
}));

FT.handlers.set("context.remove", async (m) => {
  if (typeof m.cookieStoreId !== "string") throw new FT.Err("bad_request", "cookieStoreId required");
  await browser.contextualIdentities.remove(m.cookieStoreId);
  return {};
});
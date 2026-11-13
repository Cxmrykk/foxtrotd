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
  if (typeof m.tabId !== "number") throw new BD.Err("bad_request", "tabId required");
  return m.tabId;
};

const waitMode = (m) => {
  const w = m.waitUntil === undefined ? "load" : m.waitUntil;
  if (w === "none") return null;
  if (w === "load" || w === "domcontentloaded" || w === "commit") return w;
  throw new BD.Err("bad_request", "waitUntil must be load, domcontentloaded, commit or none");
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
  return {
    stop() {
      browser.webNavigation.onCommitted.removeListener(onCommit);
      browser.webNavigation.onDOMContentLoaded.removeListener(onDcl);
      browser.webNavigation.onCompleted.removeListener(onLoad);
      browser.webNavigation.onErrorOccurred.removeListener(onError);
    },
    async wait(tabId, until, timeoutMs) {
      const deadline = Date.now() + timeoutMs;
      for (;;) {
        for (const e of events) {
          if (e.tabId !== tabId) continue;
          if (e.kind === "error") {
            if (/NS_BINDING_ABORTED/.test(e.error || "")) continue;
            throw new BD.Err("navigation_failed", e.error || "navigation failed");
          }
          if (e.kind === until) return;
        }
        const left = deadline - Date.now();
        if (left <= 0) throw new BD.Err("timeout", `navigation did not reach "${until}" in ${timeoutMs} ms`);
        await new Promise((r) => {
          notify = r;
          setTimeout(r, Math.min(left, 250));
        });
      }
    },
  };
};

const waitable = (url) => typeof url === "string" && !/^(about|moz-extension|chrome|resource|view-source|javascript|data):/i.test(url);

BD.handlers.set("tab.open", async (m) => {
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

BD.handlers.set("tab.navigate", async (m) => {
  const tabId = needTab(m);
  if (typeof m.url !== "string") throw new BD.Err("bad_request", "url required");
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

BD.handlers.set("tab.close", async (m) => {
  await browser.tabs.remove(needTab(m));
  return {};
});

BD.handlers.set("tab.list", async () => ({ tabs: (await browser.tabs.query({})).map(tabInfo) }));

BD.handlers.set("tab.get", async (m) => ({ tab: tabInfo(await browser.tabs.get(needTab(m))) }));

BD.handlers.set("tab.screenshot", async (m) => {
  const tabId = needTab(m);
  const format = m.format === "jpeg" ? "jpeg" : "png";
  const opts = { format };
  if (typeof m.quality === "number") opts.quality = m.quality;
  if (typeof m.scale === "number") opts.scale = m.scale;
  if (m.rect && typeof m.rect === "object") {
    opts.rect = m.rect;
  } else if (m.fullPage) {
    const d = await BD.frames.call(tabId, 0, "metrics", {}, 5000);
    opts.rect = { x: 0, y: 0, width: d.scrollWidth, height: d.scrollHeight };
  }
  const url = await browser.tabs.captureTab(tabId, opts);
  return { mime: `image/${format}`, dataB64: url.slice(url.indexOf(",") + 1) };
});

// page.* commands run in the content script of the target frame.
for (const name of ["query", "click", "type", "press", "scroll", "select", "upload", "wait_for", "text", "html", "rect", "metrics", "pointer_probe"]) {
  BD.handlers.set(`page.${name}`, async (m) => {
    const value = await BD.frames.call(needTab(m), m.frameId || 0, name, m, m.timeoutMs);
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

BD.handlers.set("cookies.get", async (m) => ({ cookies: await browser.cookies.getAll(cookieFilter(m)) }));

BD.handlers.set("cookies.set", async (m) => {
  const details = m.cookie && typeof m.cookie === "object" ? { ...m.cookie } : null;
  if (!details || typeof details.url !== "string") throw new BD.Err("bad_request", "cookie.url required");
  if (m.cookieStoreId && !details.storeId) details.storeId = m.cookieStoreId;
  return { cookie: await browser.cookies.set(details) };
});

BD.handlers.set("cookies.remove", async (m) => {
  if (typeof m.name !== "string") throw new BD.Err("bad_request", "name required (use cookies.clear to remove many)");
  const found = await browser.cookies.getAll(cookieFilter(m));
  for (const c of found) await removeCookie(c);
  return { removed: found.length };
});

BD.handlers.set("cookies.clear", async (m) => {
  const found = await browser.cookies.getAll(cookieFilter(m));
  for (const c of found) await removeCookie(c);
  return { removed: found.length };
});

// ---- contexts (Firefox containers) ------------------------------------------

BD.handlers.set("context.list", async () => ({ contexts: await browser.contextualIdentities.query({}) }));

BD.handlers.set("context.create", async (m) => ({
  context: await browser.contextualIdentities.create({
    name: m.name || `ctx-${Date.now().toString(36)}`,
    color: m.color || "blue",
    icon: m.icon || "circle",
  }),
}));

BD.handlers.set("context.remove", async (m) => {
  if (typeof m.cookieStoreId !== "string") throw new BD.Err("bad_request", "cookieStoreId required");
  await browser.contextualIdentities.remove(m.cookieStoreId);
  return {};
});

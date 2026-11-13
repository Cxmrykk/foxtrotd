"use strict";

// 6.2 WebExtension RPC and ext.eval.
BD.subs = new Map(); // sub -> record

BD.resolveApi = (path) => {
  if (typeof path !== "string" || !path) throw new BD.Err("bad_request", "api required");
  let parent = null;
  let value = browser;
  for (const part of path.split(".")) {
    const ok = value !== null && (typeof value === "object" || typeof value === "function") && part in value;
    if (!ok) throw new BD.Err("not_found", `browser.${path} does not exist in this browser`);
    parent = value;
    value = value[part];
  }
  return { parent, value };
};

BD.removeSub = (rec) => {
  try {
    rec.event.removeListener(rec.listener);
  } catch (e) {
    console.warn("browserd: removeListener failed", rec.api, e);
  }
  BD.subs.delete(rec.sub);
};

BD.handlers.set("ext.call", async (m) => {
  const { parent, value } = BD.resolveApi(m.api);
  if (typeof value !== "function") throw new BD.Err("bad_request", `browser.${m.api} is not a function`);
  const result = await value.apply(parent, Array.isArray(m.args) ? m.args : []);
  return { result: BD.jsonSafe(result) };
});

BD.handlers.set("ext.subscribe", async (m) => {
  const { value: event } = BD.resolveApi(m.api);
  if (!event || typeof event.addListener !== "function") {
    throw new BD.Err("bad_request", `browser.${m.api} is not an event`);
  }
  const sub = typeof m.sub === "string" && m.sub ? m.sub : BD.uuid();
  if (BD.subs.has(sub)) throw new BD.Err("conflict", "subscription id already in use");
  const rec = {
    sub,
    api: m.api,
    event,
    persist: !!m.persist,
    // Persistent subscriptions outlive their session; their events go to everyone.
    session: m.persist ? null : m.session || null,
    blocking: !!m.blocking,
    timeoutMs: typeof m.timeoutMs === "number" ? m.timeoutMs : 10000,
    onTimeout: m.onTimeout,
  };
  rec.listener = (...args) => {
    const fields = { sub, api: rec.api, args: BD.jsonSafe(args) };
    if (!rec.blocking) {
      BD.emit("ext.event", fields, rec.session);
      return undefined;
    }
    return BD.askClient(rec.session, "ext.event", fields, rec.timeoutMs, rec.onTimeout, false);
  };
  event.addListener(rec.listener, ...(Array.isArray(m.args) ? m.args : []));
  BD.subs.set(sub, rec);
  return { sub };
});

BD.handlers.set("ext.unsubscribe", async (m) => {
  const rec = BD.subs.get(m.sub);
  if (!rec) throw new BD.Err("not_found", "unknown subscription");
  BD.removeSub(rec);
  return {};
});

BD.handlers.set("ext.subscriptions", async () => ({
  subscriptions: [...BD.subs.values()].map((r) => ({ sub: r.sub, api: r.api, blocking: r.blocking, persist: r.persist })),
}));

BD.handlers.set("ext.event.reply", BD.replyHandler);

BD.handlers.set("ext.eval", async (m) => {
  if (typeof m.code !== "string") throw new BD.Err("bad_request", "code required");
  let fn;
  try {
    fn = new BD.AsyncFunction("browser", "args", m.code);
  } catch (e) {
    throw new BD.Err("script_error", String(e.message || e));
  }
  return { result: BD.jsonSafe(await fn(browser, m.args)) };
});

BD.disposers.push((session) => {
  for (const rec of [...BD.subs.values()]) {
    if (rec.session === session) BD.removeSub(rec);
  }
  for (const c of [...BD.calls.values()]) {
    if (c.session === session) c.useFallback("session closed");
  }
});

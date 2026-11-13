"use strict";

// 6.2 WebExtension RPC and ext.eval.
FT.subs = new Map(); // sub -> record

FT.resolveApi = (path) => {
  if (typeof path !== "string" || !path) throw new FT.Err("bad_request", "api required");
  let parent = null;
  let value = browser;
  for (const part of path.split(".")) {
    const ok = value !== null && (typeof value === "object" || typeof value === "function") && part in value;
    if (!ok) throw new FT.Err("not_found", `browser.${path} does not exist in this browser`);
    parent = value;
    value = value[part];
  }
  return { parent, value };
};

FT.removeSub = (rec) => {
  try {
    rec.event.removeListener(rec.listener);
  } catch (e) {
    console.warn("foxtrotd: removeListener failed", rec.api, e);
  }
  FT.subs.delete(rec.sub);
};

FT.handlers.set("ext.call", async (m) => {
  const { parent, value } = FT.resolveApi(m.api);
  if (typeof value !== "function") throw new FT.Err("bad_request", `browser.${m.api} is not a function`);
  const result = await value.apply(parent, Array.isArray(m.args) ? m.args : []);
  return { result: FT.jsonSafe(result) };
});

FT.handlers.set("ext.subscribe", async (m) => {
  const { value: event } = FT.resolveApi(m.api);
  if (!event || typeof event.addListener !== "function") {
    throw new FT.Err("bad_request", `browser.${m.api} is not an event`);
  }
  const sub = typeof m.sub === "string" && m.sub ? m.sub : FT.uuid();
  if (FT.subs.has(sub)) throw new FT.Err("conflict", "subscription id already in use");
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
    const fields = { sub, api: rec.api, args: FT.jsonSafe(args) };
    if (!rec.blocking) {
      FT.emit("ext.event", fields, rec.session);
      return undefined;
    }
    return FT.askClient(rec.session, "ext.event", fields, rec.timeoutMs, rec.onTimeout, false);
  };
  event.addListener(rec.listener, ...(Array.isArray(m.args) ? m.args : []));
  FT.subs.set(sub, rec);
  return { sub };
});

FT.handlers.set("ext.unsubscribe", async (m) => {
  const rec = FT.subs.get(m.sub);
  if (!rec) throw new FT.Err("not_found", "unknown subscription");
  FT.removeSub(rec);
  return {};
});

FT.handlers.set("ext.subscriptions", async () => ({
  subscriptions: [...FT.subs.values()].map((r) => ({ sub: r.sub, api: r.api, blocking: r.blocking, persist: r.persist })),
}));

FT.handlers.set("ext.event.reply", FT.replyHandler);

FT.handlers.set("ext.eval", async (m) => {
  if (typeof m.code !== "string") throw new FT.Err("bad_request", "code required");
  let fn;
  try {
    fn = new FT.AsyncFunction("browser", "args", m.code);
  } catch (e) {
    throw new FT.Err("script_error", String(e.message || e));
  }
  return { result: FT.jsonSafe(await fn(browser, m.args)) };
});

FT.disposers.push((session) => {
  for (const rec of [...FT.subs.values()]) {
    if (rec.session === session) FT.removeSub(rec);
  }
  for (const c of [...FT.calls.values()]) {
    if (c.session === session) c.useFallback("session closed");
  }
});

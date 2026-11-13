"use strict";

// 6.3 Code execution: tab.exec, page.eval and registered scripts.
FT.scripts = new Map(); // id -> {id, def, session, module, persist, handle}
FT.SCRIPTS_KEY = "ft:scripts";

const unwrapExec = (r) => {
  if (!r || typeof r !== "object") throw new FT.Err("script_error", "script produced no result");
  if (!r.ok) throw new FT.Err("script_error", (r.error && r.error.message) || "script failed");
  return { result: r.value === undefined ? null : r.value };
};

FT.execContent = async (m) => {
  const owner = `s:${m.session || ""}`;
  const code =
    `(async () => { try { return { ok: true, value: __foxtrotd.safe(await (async (args, foxtrotd) => {${m.code}\n})(` +
    `${JSON.stringify(m.args === undefined ? null : m.args)}, __foxtrotd.api(${JSON.stringify(owner)}))) }; } ` +
    `catch (e) { return { ok: false, error: { message: String((e && e.message) || e), stack: String((e && e.stack) || "") } }; } })()`;
  let results;
  try {
    results = await browser.tabs.executeScript(m.tabId, {
      frameId: m.frameId || 0,
      code,
      runAt: m.runAt || "document_idle",
    });
  } catch (e) {
    throw new FT.Err("script_error", String(e.message || e));
  }
  return unwrapExec(results && results[0]);
};

// Runs inside the page's own JS world. Must be self-contained.
function ftPageRunner(code, args) {
  let fn;
  try {
    fn = new Function("args", `return (async () => {${code}\n})();`);
  } catch (e) {
    if (e instanceof EvalError) return { csp: true };
    return { ok: false, error: { message: String(e.message || e) } };
  }
  return fn(args).then(
    (v) => {
      try {
        return { ok: true, value: v === undefined ? null : JSON.parse(JSON.stringify(v)) };
      } catch (e) {
        return { ok: false, error: { message: "result is not serialisable" } };
      }
    },
    (e) => ({ ok: false, error: { message: String((e && e.message) || e), stack: String((e && e.stack) || "") } })
  );
}

FT.execPage = async (m) => {
  const frameId = m.frameId || 0;
  let results;
  try {
    results = await browser.scripting.executeScript({
      target: { tabId: m.tabId, frameIds: [frameId] },
      world: "MAIN",
      injectImmediately: true,
      func: ftPageRunner,
      args: [m.code, m.args === undefined ? null : m.args],
    });
  } catch (e) {
    throw new FT.Err("script_error", String(e.message || e));
  }
  const first = results && results[0];
  if (first && first.error) throw new FT.Err("script_error", String(first.error.message || first.error));
  const r = first && first.result;
  if (r && r.csp) {
    // The page's CSP forbids compiling strings. Fall back to a script element
    // whose load is attributed to the add-on.
    const value = await FT.frames.call(m.tabId, frameId, "inject", { code: m.code, args: m.args, timeoutMs: m.timeoutMs }, m.timeoutMs);
    return { result: value === undefined ? null : value };
  }
  return unwrapExec(r);
};

const execHandler = (m) => {
  if (typeof m.tabId !== "number") throw new FT.Err("bad_request", "tabId required");
  if (typeof m.code !== "string") throw new FT.Err("bad_request", "code required");
  return m.world === "page" ? FT.execPage(m) : FT.execContent(m);
};
FT.handlers.set("tab.exec", async (m) => execHandler(m));
FT.handlers.set("page.eval", async (m) => execHandler(m));

// ---- registered scripts -----------------------------------------------------

FT.saveScripts = () => {
  const list = [...FT.scripts.values()].filter((r) => r.persist).map((r) => ({ id: r.id, def: r.def }));
  return browser.storage.local.set({ [FT.SCRIPTS_KEY]: list });
};

// owner: {session?, module?, id?}. Returns the script id.
FT.registerScript = async (def, owner) => {
  if (!def || !Array.isArray(def.matches) || !def.matches.length) throw new FT.Err("bad_request", "matches required");
  if (typeof def.js !== "string") throw new FT.Err("bad_request", "js required");
  try {
    new FT.AsyncFunction(def.js); // syntax check only
  } catch (e) {
    throw new FT.Err("script_error", String(e.message || e));
  }
  const id = (owner && owner.id) || FT.uuid();
  const world = def.world === "page" ? "page" : "content";
  const clean = {
    matches: def.matches,
    js: def.js,
    world,
    runAt: def.runAt || "document_idle",
    allFrames: !!def.allFrames,
  };
  if (Array.isArray(def.excludeMatches)) clean.excludeMatches = def.excludeMatches;
  // contentScripts.register is the only registration API that takes code
  // strings, so page-world scripts are bootstrapped from a content-world stub.
  const code =
    world === "page"
      ? `__foxtrotd.injectPage(${JSON.stringify(def.js)}, null, false).catch((e) => console.error("foxtrotd script", e));`
      : `(async function (foxtrotd) {${def.js}\n})(__foxtrotd.api(${JSON.stringify(`r:${id}`)})).catch((e) => console.error("foxtrotd script", e));`;
  const options = {
    matches: clean.matches,
    allFrames: clean.allFrames,
    matchAboutBlank: true,
    runAt: clean.runAt,
    js: [{ code }],
  };
  if (clean.excludeMatches) options.excludeMatches = clean.excludeMatches;
  let handle;
  try {
    handle = await browser.contentScripts.register(options);
  } catch (e) {
    throw new FT.Err("bad_request", String(e.message || e));
  }
  const persist = !!def.persist && !(owner && owner.module);
  FT.scripts.set(id, {
    id,
    def: clean,
    handle,
    persist,
    module: (owner && owner.module) || null,
    session: persist ? null : (owner && owner.session) || null,
  });
  if (persist) await FT.saveScripts();
  return id;
};

FT.unregisterScript = async (id) => {
  const rec = FT.scripts.get(id);
  if (!rec) return false;
  FT.scripts.delete(id);
  try {
    await rec.handle.unregister();
  } catch (e) {
    console.warn("foxtrotd: unregister failed", e);
  }
  if (rec.persist) await FT.saveScripts();
  return true;
};

FT.restoreScripts = async () => {
  const stored = (await browser.storage.local.get(FT.SCRIPTS_KEY))[FT.SCRIPTS_KEY] || [];
  for (const item of stored) {
    try {
      await FT.registerScript({ ...item.def, persist: true }, { id: item.id });
    } catch (e) {
      console.error("foxtrotd: could not restore script", item.id, e);
    }
  }
};

FT.handlers.set("script.register", async (m) => ({ script: await FT.registerScript(m, { session: m.session }) }));

FT.handlers.set("script.unregister", async (m) => {
  const rec = FT.scripts.get(m.script);
  if (!rec || rec.module || String(m.script).startsWith("agent:")) throw new FT.Err("not_found", "unknown script");
  await FT.unregisterScript(m.script);
  return {};
});

FT.handlers.set("script.list", async () => ({
  scripts: [...FT.scripts.values()]
    .filter((r) => !r.id.startsWith("agent:"))
    .map((r) => ({ script: r.id, module: r.module, persist: r.persist, matches: r.def.matches, runAt: r.def.runAt, world: r.def.world })),
}));

FT.handlers.set("script.call.reply", FT.replyHandler);

FT.disposers.push((session) => {
  for (const rec of [...FT.scripts.values()]) {
    if (rec.session === session && !rec.persist && !rec.module) FT.unregisterScript(rec.id);
  }
});

// ---- foxtrotd.emit / foxtrotd.call from content-world code --------------------

const resolveOwner = (tag) => {
  if (typeof tag !== "string") return null;
  if (tag.startsWith("s:")) return { session: tag.slice(2) || null };
  if (tag.startsWith("r:")) {
    const rec = FT.scripts.get(tag.slice(2));
    if (!rec) return null;
    return rec.module ? { module: rec.module, script: rec.id } : { session: rec.session, script: rec.id };
  }
  return null;
};

FT.frames.onEmit = (entry, m) => {
  const owner = resolveOwner(m.owner);
  if (!owner) return;
  const where = { tabId: entry.tabId, frameId: entry.frameId, url: entry.url };
  if (owner.module) {
    FT.emit("module.event", { module: owner.module, name: m.name, data: m.data, ...where });
  } else {
    const fields = { name: m.name, data: m.data, ...where };
    if (owner.script) fields.script = owner.script;
    FT.emit("script.event", fields, owner.session);
  }
};

FT.frames.onCall = (entry, m) => {
  const owner = resolveOwner(m.owner);
  if (!owner) throw new Error("the owner of this script is gone");
  const where = { tabId: entry.tabId, frameId: entry.frameId, url: entry.url };
  if (owner.module) return FT.invokeModule(owner.module, m.name, m.data, where);
  const fields = { name: m.name, data: m.data, ...where };
  if (owner.script) fields.script = owner.script;
  return FT.askClient(owner.session, "script.call", fields, 30000, undefined, true);
};

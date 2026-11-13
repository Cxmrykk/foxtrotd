"use strict";

// 6.4 Modules: a client's own add-on logic, delivered at runtime.
BD.modules = new Map(); // name -> record
BD.MODULES_KEY = "bd:modules";

const newTracker = () => ({
  listeners: [],
  alarms: new Set(),
  cleanups: [],
  timeouts: new Set(),
  intervals: new Set(),
  unload: [],
});

// A view of `browser` that records what the module registers. Proxies wrap an
// empty target so the real objects' property attributes impose no invariants.
const trackedBrowser = (tr) => {
  const wrapEvent = (ev) =>
    new Proxy(
      {},
      {
        get(_, k) {
          if (k === "addListener") {
            return (fn, ...rest) => {
              ev.addListener(fn, ...rest);
              tr.listeners.push({ ev, fn });
            };
          }
          if (k === "removeListener") {
            return (fn) => {
              ev.removeListener(fn);
              tr.listeners = tr.listeners.filter((l) => !(l.ev === ev && l.fn === fn));
            };
          }
          const v = ev[k];
          return typeof v === "function" ? v.bind(ev) : v;
        },
      }
    );

  const special = {
    "alarms.create": (real, parent) => (...a) => {
      tr.alarms.add(typeof a[0] === "string" ? a[0] : "");
      return real.apply(parent, a);
    },
    "contentScripts.register": (real, parent) => async (...a) => {
      const handle = await real.apply(parent, a);
      tr.cleanups.push(() => handle.unregister());
      return handle;
    },
    "scripting.registerContentScripts": (real, parent) => async (list) => {
      const result = await real.call(parent, list);
      const ids = (list || []).map((s) => s.id);
      tr.cleanups.push(() => browser.scripting.unregisterContentScripts({ ids }));
      return result;
    },
  };

  const wrap = (obj, path) =>
    new Proxy(
      {},
      {
        get(_, k) {
          if (typeof k !== "string") return obj[k];
          const v = obj[k];
          const p = path ? `${path}.${k}` : k;
          if (typeof v === "function") return special[p] ? special[p](v, obj) : v.bind(obj);
          if (v && typeof v === "object") return typeof v.addListener === "function" ? wrapEvent(v) : wrap(v, p);
          return v;
        },
        has(_, k) {
          return k in obj;
        },
        ownKeys() {
          return Object.keys(obj);
        },
        getOwnPropertyDescriptor(_, k) {
          if (!(k in obj)) return undefined;
          return { value: obj[k], enumerable: true, configurable: true, writable: true };
        },
      }
    );

  return wrap(browser, "");
};

BD.saveModules = () => {
  const list = [...BD.modules.values()].filter((r) => r.persist).map((r) => r.def);
  return browser.storage.local.set({ [BD.MODULES_KEY]: list });
};

BD.unloadModule = async (name) => {
  const rec = BD.modules.get(name);
  if (!rec) return false;
  BD.modules.delete(name);
  const tr = rec.tr;
  const quiet = async (fn) => {
    try {
      await fn();
    } catch (e) {
      console.warn(`browserd: module ${name} cleanup`, e);
    }
  };
  for (const fn of tr.unload) await quiet(fn);
  for (const l of tr.listeners) await quiet(() => l.ev.removeListener(l.fn));
  for (const a of tr.alarms) await quiet(() => browser.alarms.clear(a));
  for (const fn of tr.cleanups) await quiet(fn);
  for (const t of tr.timeouts) clearTimeout(t);
  for (const t of tr.intervals) clearInterval(t);
  if (rec.persist) await BD.saveModules();
  return true;
};

BD.loadModule = async (def, session) => {
  const name = def && def.name;
  if (typeof name !== "string" || !/^[A-Za-z0-9_.-]{1,64}$/.test(name)) {
    throw new BD.Err("bad_request", "module name must match [A-Za-z0-9_.-]{1,64}");
  }
  await BD.unloadModule(name); // loading an existing name replaces it
  const tr = newTracker();
  const clean = {
    name,
    background: typeof def.background === "string" ? def.background : null,
    contentScripts: Array.isArray(def.contentScripts) ? def.contentScripts : [],
    config: def.config === undefined ? {} : def.config,
    persist: !!def.persist,
  };
  const rec = { name, def: clean, tr, handlers: new Map(), persist: clean.persist, session: session || null, loadedAt: Date.now() };
  const prefix = `mod:${name}:`;
  const module = {
    name,
    config: clean.config,
    emit: (event, data) => {
      BD.emit("module.event", { module: name, name: event, data: BD.jsonSafe(data) });
    },
    handle: (method, fn) => {
      rec.handlers.set(method, fn);
    },
    onUnload: (fn) => {
      tr.unload.push(fn);
    },
    log: (...args) => {
      BD.emit("module.log", { module: name, args: BD.jsonSafe(args) });
    },
    storage: {
      get: async (k) => (await browser.storage.local.get(prefix + k))[prefix + k],
      set: (k, v) => browser.storage.local.set({ [prefix + k]: v }),
      remove: (k) => browser.storage.local.remove(prefix + k),
      clear: async () => {
        const all = await browser.storage.local.get(null);
        await browser.storage.local.remove(Object.keys(all).filter((x) => x.startsWith(prefix)));
      },
    },
  };
  // Timer functions are shadowed inside the module so they can be cancelled.
  const mSetTimeout = (fn, ms, ...a) => {
    const id = setTimeout(
      (...x) => {
        tr.timeouts.delete(id);
        fn(...x);
      },
      ms,
      ...a
    );
    tr.timeouts.add(id);
    return id;
  };
  const mClearTimeout = (id) => {
    tr.timeouts.delete(id);
    clearTimeout(id);
  };
  const mSetInterval = (fn, ms, ...a) => {
    const id = setInterval(fn, ms, ...a);
    tr.intervals.add(id);
    return id;
  };
  const mClearInterval = (id) => {
    tr.intervals.delete(id);
    clearInterval(id);
  };

  BD.modules.set(name, rec);
  try {
    for (const cs of clean.contentScripts) {
      const id = await BD.registerScript({ ...cs, persist: false }, { module: name });
      tr.cleanups.push(() => BD.unregisterScript(id));
    }
    if (clean.background) {
      const fn = new BD.AsyncFunction("browser", "module", "setTimeout", "clearTimeout", "setInterval", "clearInterval", clean.background);
      await fn(trackedBrowser(tr), module, mSetTimeout, mClearTimeout, mSetInterval, mClearInterval);
    }
  } catch (e) {
    rec.persist = false;
    await BD.unloadModule(name);
    throw new BD.Err(e.code || "module_error", String((e && e.message) || e));
  }
  if (rec.persist) await BD.saveModules();
  return name;
};

BD.invokeModule = async (name, method, data, sender) => {
  const rec = BD.modules.get(name);
  if (!rec) throw new BD.Err("not_found", `module ${name} is not loaded`);
  const fn = rec.handlers.get(method);
  if (typeof fn !== "function") throw new BD.Err("not_found", `module ${name} has no handler "${method}"`);
  return fn(data, sender || null);
};

BD.restoreModules = async () => {
  const stored = (await browser.storage.local.get(BD.MODULES_KEY))[BD.MODULES_KEY] || [];
  for (const def of stored) {
    try {
      await BD.loadModule(def, null);
    } catch (e) {
      console.error("browserd: could not restore module", def && def.name, e);
    }
  }
};

BD.handlers.set("module.load", async (m) => ({ module: await BD.loadModule(m, m.session) }));

BD.handlers.set("module.unload", async (m) => {
  if (!(await BD.unloadModule(m.name))) throw new BD.Err("not_found", "module is not loaded");
  return {};
});

BD.handlers.set("module.call", async (m) => ({
  result: BD.jsonSafe(await BD.invokeModule(m.name, m.method, m.data, null)),
}));

BD.handlers.set("module.list", async () => ({
  modules: [...BD.modules.values()].map((r) => ({
    name: r.name,
    persist: r.persist,
    loadedAt: r.loadedAt,
    handlers: [...r.handlers.keys()],
  })),
}));

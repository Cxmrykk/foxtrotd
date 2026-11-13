"use strict";

// Shared state, helpers, the native-messaging link and the command dispatcher.
const BD = {
  VERSION: "0.1.0",
  PROTOCOL: 2,
  HOST: "browserd_host",
  handlers: new Map(), // type -> async (msg) => result fields
  disposers: [], // (session) => void, run when a session closes
  calls: new Map(), // callId -> pending question to a client
};

BD.Err = class extends Error {
  constructor(code, detail) {
    super(detail || code);
    this.code = code;
  }
};

BD.AsyncFunction = (async () => {}).constructor;
BD.uuid = () => crypto.randomUUID();

BD.b64FromBytes = (bytes) => {
  let s = "";
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    s += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
  }
  return btoa(s);
};

BD.bytesFromB64 = (b64) => {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
};

// Turn any value into plain JSON. Binary becomes {b64}, cycles become null.
BD.jsonSafe = (value) => {
  const stack = new Set();
  const walk = (v, depth) => {
    if (v === undefined || v === null) return null;
    const t = typeof v;
    if (t === "string" || t === "boolean") return v;
    if (t === "number") return Number.isFinite(v) ? v : null;
    if (t === "bigint") return v.toString();
    if (t !== "object") return null;
    if (v instanceof ArrayBuffer) return { b64: BD.b64FromBytes(new Uint8Array(v)) };
    if (ArrayBuffer.isView(v)) {
      return { b64: BD.b64FromBytes(new Uint8Array(v.buffer, v.byteOffset, v.byteLength)) };
    }
    if (v instanceof Date) return v.toISOString();
    if (v instanceof Error) return { name: v.name, message: v.message, stack: v.stack };
    if (stack.has(v) || depth > 32) return null;
    stack.add(v);
    let out;
    if (Array.isArray(v)) {
      out = v.map((x) => walk(x, depth + 1));
    } else {
      out = {};
      for (const k of Object.keys(v)) {
        try {
          out[k] = walk(v[k], depth + 1);
        } catch (e) {
          out[k] = null;
        }
      }
    }
    stack.delete(v);
    return out;
  };
  return walk(value, 0);
};

// ---- link to the native host ------------------------------------------------

BD.link = { port: null, backoff: 500, chunks: new Map() };

BD.send = (msg) => {
  const port = BD.link.port;
  if (!port) return false;
  try {
    port.postMessage(msg);
    return true;
  } catch (e) {
    console.error("browserd: send failed", e);
    return false;
  }
};

// Events carry no id. `session` restricts delivery to one session.
BD.emit = (type, fields, session) => {
  const msg = { ...(fields || {}), v: BD.PROTOCOL, type, ts: Date.now() };
  if (session) msg.session = session;
  return BD.send(msg);
};

// Ask a client something and wait for `<type>.reply {callId, result}`.
// At the deadline, or when the session closes, resolve with `fallback`
// (or reject, for script calls).
BD.askClient = (session, type, fields, timeoutMs, fallback, rejectOnFallback) =>
  new Promise((resolve, reject) => {
    const callId = BD.uuid();
    const ms = typeof timeoutMs === "number" && timeoutMs > 0 ? timeoutMs : 10000;
    let timer = null;
    const finish = (ok, v) => {
      if (!BD.calls.delete(callId)) return;
      clearTimeout(timer);
      if (ok) resolve(v);
      else reject(v);
    };
    const useFallback = (why) => {
      if (rejectOnFallback) finish(false, new BD.Err("timeout", why));
      else finish(true, fallback === null ? undefined : fallback);
    };
    BD.calls.set(callId, { session: session || null, finish, useFallback, rejectOnFallback });
    timer = setTimeout(() => useFallback("no reply before the deadline"), ms);
    if (!BD.emit(type, { ...fields, callId, deadlineMs: ms }, session)) {
      useFallback("agent is not connected");
    }
  });

BD.replyHandler = async (m) => {
  const c = BD.calls.get(m.callId);
  if (!c) throw new BD.Err("not_found", "unknown or expired callId");
  if (c.session && m.session && c.session !== m.session) {
    throw new BD.Err("forbidden", "callId belongs to another session");
  }
  if (m.error !== undefined && m.error !== null) {
    if (c.rejectOnFallback) c.finish(false, new BD.Err("client_error", String(m.error)));
    else c.useFallback("client replied with an error");
  } else {
    c.finish(true, m.result === null ? undefined : m.result);
  }
  return {};
};

BD.reflect = () => {
  const methods = [];
  const events = [];
  const walk = (obj, path, depth) => {
    for (const k in obj) {
      let v;
      try {
        v = obj[k];
      } catch (e) {
        continue;
      }
      const p = path ? `${path}.${k}` : k;
      if (typeof v === "function") {
        methods.push(p);
      } else if (v && typeof v === "object") {
        if (typeof v.addListener === "function") events.push(p);
        else if (depth < 4) walk(v, p, depth + 1);
      }
    }
  };
  walk(browser, "", 0);
  return { methods: methods.sort(), events: events.sort() };
};

BD.hello = async () => {
  let info = {};
  try {
    info = await browser.runtime.getBrowserInfo();
  } catch (e) {
    /* not fatal */
  }
  return {
    v: BD.PROTOCOL,
    type: "hello",
    ts: Date.now(),
    agent: BD.VERSION,
    protocol: BD.PROTOCOL,
    browser: info,
    api: BD.reflect(),
    modules: BD.modules ? [...BD.modules.keys()] : [],
  };
};

BD.dispatch = async (msg) => {
  if (!msg || typeof msg !== "object" || typeof msg.type !== "string") return;
  const id = msg.id;
  try {
    const handler = BD.handlers.get(msg.type);
    if (!handler) throw new BD.Err("unknown_type", msg.type);
    const result = await handler(msg);
    if (id !== undefined) {
      BD.send({ ...(result || {}), v: BD.PROTOCOL, type: `${msg.type}.result`, id });
    }
  } catch (e) {
    if (id !== undefined) {
      BD.send({
        v: BD.PROTOCOL,
        type: "error",
        id,
        error: (e && e.code) || "exception",
        detail: String((e && e.message) || e),
      });
    } else {
      console.error("browserd: command failed", msg.type, e);
    }
  }
};

BD.onNative = (msg) => {
  BD.link.backoff = 500;
  if (msg && msg.type === "chunk") {
    // The host splits messages over 1 MB; reassemble them here.
    const chunks = BD.link.chunks;
    let entry = chunks.get(msg.chunkId);
    if (!entry) {
      entry = { parts: new Array(msg.count), got: 0 };
      chunks.set(msg.chunkId, entry);
    }
    if (entry.parts[msg.index] === undefined) {
      entry.parts[msg.index] = BD.bytesFromB64(msg.data);
      entry.got += 1;
    }
    if (entry.got < msg.count) return;
    chunks.delete(msg.chunkId);
    let total = 0;
    for (const p of entry.parts) total += p.length;
    const all = new Uint8Array(total);
    let off = 0;
    for (const p of entry.parts) {
      all.set(p, off);
      off += p.length;
    }
    let full;
    try {
      full = JSON.parse(new TextDecoder().decode(all));
    } catch (e) {
      if (msg.id !== undefined) {
        BD.send({ v: BD.PROTOCOL, type: "error", id: msg.id, error: "bad_request", detail: "chunked message is not JSON" });
      }
      return;
    }
    BD.dispatch(full);
    return;
  }
  BD.dispatch(msg);
};

BD.connect = () => {
  const retry = () => {
    setTimeout(BD.connect, BD.link.backoff);
    BD.link.backoff = Math.min(BD.link.backoff * 2, 10000);
  };
  let port;
  try {
    port = browser.runtime.connectNative(BD.HOST);
  } catch (e) {
    console.error("browserd: connectNative failed", e);
    retry();
    return;
  }
  BD.link.port = port;
  port.onMessage.addListener(BD.onNative);
  port.onDisconnect.addListener((p) => {
    if (BD.link.port === port) BD.link.port = null;
    BD.link.chunks.clear();
    console.warn("browserd: native host disconnected", p && p.error);
    retry();
  });
  BD.hello().then((h) => {
    if (BD.link.port === port) BD.send(h);
  });
};

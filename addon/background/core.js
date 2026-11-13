"use strict";

// Shared state, helpers, the native-messaging link and the command dispatcher.
const FT = {
  VERSION: "0.1.0",
  PROTOCOL: 2,
  HOST: "foxtrotd_host",
  handlers: new Map(), // type -> async (msg) => result fields
  disposers: [], // (session) => void, run when a session closes
  calls: new Map(), // callId -> pending question to a client
};

FT.Err = class extends Error {
  constructor(code, detail) {
    super(detail || code);
    this.code = code;
  }
};

FT.AsyncFunction = (async () => {}).constructor;
FT.uuid = () => crypto.randomUUID();

FT.b64FromBytes = (bytes) => {
  let s = "";
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    s += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
  }
  return btoa(s);
};

FT.bytesFromB64 = (b64) => {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
};

// Turn any value into plain JSON. Binary becomes {b64}, cycles become null.
FT.jsonSafe = (value) => {
  const stack = new Set();
  const walk = (v, depth) => {
    if (v === undefined || v === null) return null;
    const t = typeof v;
    if (t === "string" || t === "boolean") return v;
    if (t === "number") return Number.isFinite(v) ? v : null;
    if (t === "bigint") return v.toString();
    if (t !== "object") return null;
    if (v instanceof ArrayBuffer) return { b64: FT.b64FromBytes(new Uint8Array(v)) };
    if (ArrayBuffer.isView(v)) {
      return { b64: FT.b64FromBytes(new Uint8Array(v.buffer, v.byteOffset, v.byteLength)) };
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

FT.link = { port: null, backoff: 500, chunks: new Map() };

FT.send = (msg) => {
  const port = FT.link.port;
  if (!port) return false;
  try {
    port.postMessage(msg);
    return true;
  } catch (e) {
    console.error("foxtrotd: send failed", e);
    return false;
  }
};

// Events carry no id. `session` restricts delivery to one session.
FT.emit = (type, fields, session) => {
  const msg = { ...(fields || {}), v: FT.PROTOCOL, type, ts: Date.now() };
  if (session) msg.session = session;
  return FT.send(msg);
};

// Ask a client something and wait for `<type>.reply {callId, result}`.
// At the deadline, or when the session closes, resolve with `fallback`
// (or reject, for script calls).
FT.askClient = (session, type, fields, timeoutMs, fallback, rejectOnFallback) =>
  new Promise((resolve, reject) => {
    const callId = FT.uuid();
    const ms = typeof timeoutMs === "number" && timeoutMs > 0 ? timeoutMs : 10000;
    let timer = null;
    const finish = (ok, v) => {
      if (!FT.calls.delete(callId)) return;
      clearTimeout(timer);
      if (ok) resolve(v);
      else reject(v);
    };
    const useFallback = (why) => {
      if (rejectOnFallback) finish(false, new FT.Err("timeout", why));
      else finish(true, fallback === null ? undefined : fallback);
    };
    FT.calls.set(callId, { session: session || null, finish, useFallback, rejectOnFallback });
    timer = setTimeout(() => useFallback("no reply before the deadline"), ms);
    if (!FT.emit(type, { ...fields, callId, deadlineMs: ms }, session)) {
      useFallback("agent is not connected");
    }
  });

FT.replyHandler = async (m) => {
  const c = FT.calls.get(m.callId);
  if (!c) throw new FT.Err("not_found", "unknown or expired callId");
  if (c.session && m.session && c.session !== m.session) {
    throw new FT.Err("forbidden", "callId belongs to another session");
  }
  if (m.error !== undefined && m.error !== null) {
    if (c.rejectOnFallback) c.finish(false, new FT.Err("client_error", String(m.error)));
    else c.useFallback("client replied with an error");
  } else {
    c.finish(true, m.result === null ? undefined : m.result);
  }
  return {};
};

FT.reflect = () => {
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

FT.hello = async () => {
  let info = {};
  try {
    info = await browser.runtime.getBrowserInfo();
  } catch (e) {
    /* not fatal */
  }
  return {
    v: FT.PROTOCOL,
    type: "hello",
    ts: Date.now(),
    agent: FT.VERSION,
    protocol: FT.PROTOCOL,
    browser: info,
    api: FT.reflect(),
    modules: FT.modules ? [...FT.modules.keys()] : [],
  };
};

FT.dispatch = async (msg) => {
  if (!msg || typeof msg !== "object" || typeof msg.type !== "string") return;
  const id = msg.id;
  try {
    const handler = FT.handlers.get(msg.type);
    if (!handler) throw new FT.Err("unknown_type", msg.type);
    const result = await handler(msg);
    if (id !== undefined) {
      FT.send({ ...(result || {}), v: FT.PROTOCOL, type: `${msg.type}.result`, id });
    }
  } catch (e) {
    if (id !== undefined) {
      FT.send({
        v: FT.PROTOCOL,
        type: "error",
        id,
        error: (e && e.code) || "exception",
        detail: String((e && e.message) || e),
      });
    } else {
      console.error("foxtrotd: command failed", msg.type, e);
    }
  }
};

FT.onNative = (msg) => {
  FT.link.backoff = 500;
  if (msg && msg.type === "chunk") {
    // The host splits messages over 1 MB; reassemble them here.
    const chunks = FT.link.chunks;
    let entry = chunks.get(msg.chunkId);
    if (!entry) {
      entry = { parts: new Array(msg.count), got: 0 };
      chunks.set(msg.chunkId, entry);
    }
    if (entry.parts[msg.index] === undefined) {
      entry.parts[msg.index] = FT.bytesFromB64(msg.data);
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
        FT.send({ v: FT.PROTOCOL, type: "error", id: msg.id, error: "bad_request", detail: "chunked message is not JSON" });
      }
      return;
    }
    FT.dispatch(full);
    return;
  }
  FT.dispatch(msg);
};

FT.connect = () => {
  const retry = () => {
    setTimeout(FT.connect, FT.link.backoff);
    FT.link.backoff = Math.min(FT.link.backoff * 2, 10000);
  };
  let port;
  try {
    port = browser.runtime.connectNative(FT.HOST);
  } catch (e) {
    console.error("foxtrotd: connectNative failed", e);
    retry();
    return;
  }
  FT.link.port = port;
  port.onMessage.addListener(FT.onNative);
  port.onDisconnect.addListener((p) => {
    if (FT.link.port === port) FT.link.port = null;
    FT.link.chunks.clear();
    console.warn("foxtrotd: native host disconnected", p && p.error);
    retry();
  });
  FT.hello().then((h) => {
    if (FT.link.port === port) FT.send(h);
  });
};

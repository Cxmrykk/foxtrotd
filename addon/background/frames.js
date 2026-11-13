"use strict";

// (tabId, frameId) -> port map and request/response to content scripts.
BD.frames = {
  ports: new Map(),
  waiters: new Map(),
  pending: new Map(),
  nextRid: 1,
  onEmit: null, // set by exec.js
  onCall: null, // set by exec.js

  key(tabId, frameId) {
    return `${tabId}:${frameId}`;
  },

  getPort(tabId, frameId, waitMs) {
    const k = this.key(tabId, frameId);
    const entry = this.ports.get(k);
    if (entry) return Promise.resolve(entry);
    return new Promise((resolve, reject) => {
      const list = this.waiters.get(k) || [];
      this.waiters.set(k, list);
      const waiter = (e) => {
        clearTimeout(timer);
        resolve(e);
      };
      const timer = setTimeout(() => {
        const cur = this.waiters.get(k);
        if (cur) {
          const i = cur.indexOf(waiter);
          if (i >= 0) cur.splice(i, 1);
          if (!cur.length) this.waiters.delete(k);
        }
        reject(new BD.Err("no_frame", `no content script in tab ${tabId} frame ${frameId} (privileged page or still loading)`));
      }, waitMs);
      list.push(waiter);
    });
  },

  async call(tabId, frameId, type, params, timeoutMs) {
    if (typeof tabId !== "number") throw new BD.Err("bad_request", "tabId required");
    const fid = typeof frameId === "number" ? frameId : 0;
    const budget = typeof timeoutMs === "number" && timeoutMs > 0 ? timeoutMs : 30000;
    const entry = await this.getPort(tabId, fid, Math.min(budget, 10000));
    const rid = this.nextRid++;
    return new Promise((resolve, reject) => {
      const done = () => {
        clearTimeout(timer);
        this.pending.delete(rid);
        entry.rids.delete(rid);
      };
      // One second of slack so the content script's own timeout reports first.
      const timer = setTimeout(() => {
        done();
        reject(new BD.Err("timeout", `${type} did not finish in ${budget} ms`));
      }, budget + 1000);
      this.pending.set(rid, {
        resolve: (v) => {
          done();
          resolve(v);
        },
        reject: (e) => {
          done();
          reject(e);
        },
      });
      entry.rids.add(rid);
      try {
        entry.port.postMessage({ t: "cmd", rid, type, params: params || {} });
      } catch (e) {
        done();
        reject(new BD.Err("no_frame", String(e.message || e)));
      }
    });
  },

  onMessage(entry, m) {
    if (!m || typeof m !== "object") return;
    if (m.t === "res") {
      const p = this.pending.get(m.rid);
      if (!p) return;
      if (m.ok) p.resolve(m.value);
      else p.reject(new BD.Err((m.error && m.error.code) || "exception", (m.error && m.error.message) || "content script error"));
    } else if (m.t === "emit" && this.onEmit) {
      this.onEmit(entry, m);
    } else if (m.t === "call" && this.onCall) {
      Promise.resolve()
        .then(() => this.onCall(entry, m))
        .then(
          (value) => ({ t: "callres", cid: m.cid, ok: true, value: BD.jsonSafe(value) }),
          (e) => ({ t: "callres", cid: m.cid, ok: false, error: String((e && e.message) || e) })
        )
        .then((res) => {
          try {
            entry.port.postMessage(res);
          } catch (e) {
            /* document is gone */
          }
        });
    }
  },
};

browser.runtime.onConnect.addListener((port) => {
  if (port.name !== "browserd" || !port.sender || !port.sender.tab) return;
  const F = BD.frames;
  const tabId = port.sender.tab.id;
  const frameId = port.sender.frameId || 0;
  const k = F.key(tabId, frameId);
  const entry = { port, tabId, frameId, url: port.sender.url, rids: new Set() };
  F.ports.set(k, entry);
  port.onMessage.addListener((m) => F.onMessage(entry, m));
  port.onDisconnect.addListener(() => {
    if (F.ports.get(k) === entry) F.ports.delete(k);
    for (const rid of [...entry.rids]) {
      const p = F.pending.get(rid);
      if (p) p.reject(new BD.Err("navigated", "the document went away before replying"));
    }
  });
  const waiters = F.waiters.get(k);
  if (waiters) {
    F.waiters.delete(k);
    for (const w of waiters) w(entry);
  }
});

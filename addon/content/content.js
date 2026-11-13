"use strict";

// Content script: runs in every frame at document_start. Serves page.*
// commands and gives client content-world code its `foxtrotd` object.
(() => {
  if (globalThis.__foxtrotd) return;

  const AsyncFunction = (async () => {}).constructor;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const err = (code, message) => Object.assign(new Error(message || code), { code });
  const token = () => Array.from(crypto.getRandomValues(new Uint32Array(3)), (n) => n.toString(36)).join("");

  // ---- serialisation --------------------------------------------------------

  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== "hidden" && cs.display !== "none";
  };

  const describe = (el) => {
    const r = el.getBoundingClientRect();
    const attrs = {};
    for (const a of Array.from(el.attributes || [])) attrs[a.name] = a.value;
    const text = (el.innerText || el.textContent || "").trim();
    const out = {
      tag: el.localName,
      id: el.id || null,
      text: text.length > 200 ? `${text.slice(0, 200)}…` : text,
      attrs,
      rect: { x: r.left, y: r.top, width: r.width, height: r.height },
      visible: visible(el),
    };
    if (typeof el.value === "string") out.value = el.value;
    if (typeof el.checked === "boolean") out.checked = el.checked;
    return out;
  };

  function safe(value) {
    const stack = new Set();
    const walk = (v, depth) => {
      if (v === undefined || v === null) return null;
      const t = typeof v;
      if (t === "string" || t === "boolean") return v;
      if (t === "number") return Number.isFinite(v) ? v : null;
      if (t === "bigint") return v.toString();
      if (t !== "object") return null;
      if (v instanceof Node) return v.nodeType === 1 ? describe(v) : { nodeType: v.nodeType, text: v.textContent };
      if (v instanceof Date) return v.toISOString();
      if (v instanceof Error) return { name: v.name, message: v.message, stack: v.stack };
      if (stack.has(v) || depth > 32) return null;
      stack.add(v);
      let out;
      if (Array.isArray(v) || (typeof v.length === "number" && typeof v.item === "function")) {
        out = Array.from(v, (x) => walk(x, depth + 1));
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
  }

  // ---- port to the background page ------------------------------------------

  let port = null;
  let retry = 250;
  let dead = false;
  let nextCid = 1;
  const pendingCalls = new Map();

  function connect() {
    if (dead) return;
    let p;
    try {
      p = browser.runtime.connect({ name: "foxtrotd" });
    } catch (e) {
      dead = true; // the add-on was unloaded
      return;
    }
    port = p;
    p.onMessage.addListener((m) => {
      retry = 250;
      onMessage(m);
    });
    p.onDisconnect.addListener(() => {
      if (port === p) port = null;
      for (const c of pendingCalls.values()) c.reject(err("disconnected", "the agent went away"));
      pendingCalls.clear();
      // Also covers a return from the back/forward cache, where timers resume.
      setTimeout(connect, retry);
      retry = Math.min(retry * 2, 5000);
    });
  }

  function post(m) {
    if (!port) connect();
    if (!port) throw err("disconnected", "the agent is unavailable");
    port.postMessage(m);
  }

  async function onMessage(m) {
    if (!m || typeof m !== "object") return;
    if (m.t === "cmd") {
      let res;
      try {
        const fn = commands[m.type];
        if (!fn) throw err("unknown_type", m.type);
        res = { t: "res", rid: m.rid, ok: true, value: safe(await fn(m.params || {})) };
      } catch (e) {
        res = { t: "res", rid: m.rid, ok: false, error: { code: (e && e.code) || "exception", message: String((e && e.message) || e) } };
      }
      try {
        post(res);
      } catch (e) {
        /* nobody to tell */
      }
    } else if (m.t === "callres") {
      const c = pendingCalls.get(m.cid);
      if (!c) return;
      pendingCalls.delete(m.cid);
      if (m.ok) c.resolve(m.value);
      else c.reject(new Error(m.error || "call failed"));
    }
  }

  // The `foxtrotd` object handed to client content-world code.
  function api(owner) {
    return Object.freeze({
      emit(name, data) {
        post({ t: "emit", owner, name: String(name), data: safe(data) });
      },
      call(name, data) {
        return new Promise((resolve, reject) => {
          const cid = nextCid++;
          pendingCalls.set(cid, { resolve, reject });
          try {
            post({ t: "call", owner, cid, name: String(name), data: safe(data) });
          } catch (e) {
            pendingCalls.delete(cid);
            reject(e);
          }
        });
      },
    });
  }

  // ---- page-world injection -------------------------------------------------
  // Inline <script> first (synchronous). If the page CSP blocks it, a blob:
  // <script src> whose load is triggered by the add-on.
  function injectPage(code, args, wantResult, timeoutMs) {
    return new Promise((resolve, reject) => {
      try {
        new AsyncFunction(code); // surface syntax errors here, not as a timeout
      } catch (e) {
        if (e instanceof SyntaxError) {
          reject(err("script_error", String(e.message)));
          return;
        }
      }
      const tok = token();
      const evStart = `ft:s:${tok}`;
      const evDone = `ft:d:${tok}`;
      const argJson = JSON.stringify(args === undefined ? null : args);
      const tail = wantResult
        ? `.then(v=>d({ok:true,value:v===undefined?null:v}),e=>d({ok:false,error:{message:String((e&&e.message)||e)}}));`
        : `.catch(e=>console.error(e));`;
      const src =
        `(()=>{document.dispatchEvent(new Event(${JSON.stringify(evStart)}));` +
        `const d=(r)=>{let s;try{s=JSON.stringify(r)}catch(e){s=JSON.stringify({ok:false,error:{message:"result is not serialisable"}})}` +
        `document.dispatchEvent(new CustomEvent(${JSON.stringify(evDone)},{detail:s}))};` +
        `(async(args)=>{${code}\n})(${argJson})${tail}})();`;

      let started = false;
      let timer = null;
      const onStart = () => {
        started = true;
      };
      const cleanup = () => {
        document.removeEventListener(evStart, onStart, true);
        document.removeEventListener(evDone, onDone, true);
        clearTimeout(timer);
      };
      function onDone(e) {
        cleanup();
        let r;
        try {
          r = JSON.parse(e.detail);
        } catch (x) {
          r = { ok: false, error: { message: "unreadable result" } };
        }
        if (r.ok) resolve(r.value);
        else reject(err("script_error", (r.error && r.error.message) || "script failed"));
      }
      document.addEventListener(evStart, onStart, true);
      if (wantResult) document.addEventListener(evDone, onDone, true);

      const root = document.documentElement || document;
      const inline = document.createElement("script");
      inline.textContent = src;
      root.appendChild(inline);
      inline.remove();

      if (started) {
        if (!wantResult) {
          cleanup();
          resolve(null);
          return;
        }
      } else {
        const url = URL.createObjectURL(new Blob([src], { type: "text/javascript" }));
        const ext = document.createElement("script");
        ext.src = url;
        ext.onload = () => {
          URL.revokeObjectURL(url);
          ext.remove();
          if (!wantResult) {
            cleanup();
            resolve(null);
          }
        };
        ext.onerror = () => {
          URL.revokeObjectURL(url);
          ext.remove();
          cleanup();
          reject(err("csp_blocked", "the page's CSP blocked script injection"));
        };
        root.appendChild(ext);
      }
      timer = setTimeout(() => {
        cleanup();
        reject(err("timeout", "page script did not finish in time"));
      }, typeof timeoutMs === "number" && timeoutMs > 0 ? timeoutMs : 30000);
    });
  }

  // ---- helpers for page.* ---------------------------------------------------

  function queryAll(selector) {
    if (typeof selector !== "string" || !selector) throw err("bad_request", "selector required");
    if (selector.startsWith("xpath=")) {
      let snap;
      try {
        snap = document.evaluate(selector.slice(6), document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
      } catch (e) {
        throw err("bad_request", `invalid xpath: ${selector}`);
      }
      const out = [];
      for (let i = 0; i < snap.snapshotLength; i++) {
        const n = snap.snapshotItem(i);
        if (n.nodeType === 1) out.push(n);
      }
      return out;
    }
    try {
      return Array.from(document.querySelectorAll(selector));
    } catch (e) {
      throw err("bad_request", `invalid selector: ${selector}`);
    }
  }

  function waitFor(check, timeoutMs) {
    return new Promise((resolve, reject) => {
      let done = false;
      let obs = null;
      let iv = null;
      let to = null;
      const finish = () => {
        done = true;
        if (obs) obs.disconnect();
        clearInterval(iv);
        clearTimeout(to);
      };
      const attempt = () => {
        if (done) return true;
        let v;
        try {
          v = check();
        } catch (e) {
          finish();
          reject(e);
          return true;
        }
        if (v) {
          finish();
          resolve(v);
          return true;
        }
        return false;
      };
      if (attempt()) return;
      obs = new MutationObserver(attempt);
      obs.observe(document, { childList: true, subtree: true, attributes: true });
      iv = setInterval(attempt, 100);
      to = setTimeout(() => {
        if (done) return;
        finish();
        reject(err("timeout", "condition not met in time"));
      }, timeoutMs);
    });
  }

  const budget = (p) => (typeof p.timeoutMs === "number" && p.timeoutMs >= 0 ? p.timeoutMs : 30000);

  // Actions wait for their element to exist, up to timeoutMs.
  async function locate(p) {
    try {
      return await waitFor(() => queryAll(p.selector)[0], budget(p));
    } catch (e) {
      if (e.code === "timeout") throw err("not_found", `no element matches ${p.selector}`);
      throw e;
    }
  }

  const reveal = (el) => el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });

  const mods = (list) => {
    const m = Array.isArray(list) ? list : [];
    return {
      ctrlKey: m.includes("Control"),
      shiftKey: m.includes("Shift"),
      altKey: m.includes("Alt"),
      metaKey: m.includes("Meta"),
    };
  };

  const KEYS = {
    Enter: ["Enter", 13],
    Tab: ["Tab", 9],
    Escape: ["Escape", 27],
    Backspace: ["Backspace", 8],
    Delete: ["Delete", 46],
    ArrowLeft: ["ArrowLeft", 37],
    ArrowUp: ["ArrowUp", 38],
    ArrowRight: ["ArrowRight", 39],
    ArrowDown: ["ArrowDown", 40],
    Home: ["Home", 36],
    End: ["End", 35],
    PageUp: ["PageUp", 33],
    PageDown: ["PageDown", 34],
    " ": ["Space", 32],
  };

  function keyInit(key, modifiers) {
    let code = "";
    let keyCode = 0;
    if (KEYS[key]) {
      [code, keyCode] = KEYS[key];
    } else if (key.length === 1) {
      const u = key.toUpperCase();
      if (u >= "A" && u <= "Z") {
        code = `Key${u}`;
        keyCode = u.charCodeAt(0);
      } else if (key >= "0" && key <= "9") {
        code = `Digit${key}`;
        keyCode = key.charCodeAt(0);
      }
    }
    return { key, code, keyCode, bubbles: true, cancelable: true, composed: true, view: window, ...modifiers };
  }

  const fireKey = (el, type, key, modifiers) => el.dispatchEvent(new KeyboardEvent(type, keyInit(key, modifiers || {})));

  const isTextField = (el) => el.localName === "input" || el.localName === "textarea";

  function insertText(el, text) {
    if (isTextField(el)) {
      el.dispatchEvent(new InputEvent("beforeinput", { bubbles: true, cancelable: true, composed: true, data: text, inputType: "insertText" }));
      try {
        el.setRangeText(text, el.selectionStart, el.selectionEnd, "end");
      } catch (e) {
        el.value += text; // input types without a selection (email, number, …)
      }
      el.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, data: text, inputType: "insertText" }));
    } else if (el.isContentEditable) {
      document.execCommand("insertText", false, text);
    }
  }

  function clearField(el) {
    if (isTextField(el)) {
      el.value = "";
      el.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: "deleteContentBackward" }));
    } else if (el.isContentEditable) {
      el.textContent = "";
      el.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: "deleteContentBackward" }));
    }
  }

  // Offset of this frame's viewport inside the top-level viewport.
  function frameOffset() {
    let x = 0;
    let y = 0;
    let w = window;
    while (w !== w.top) {
      let fe = null;
      try {
        fe = w.frameElement;
      } catch (e) {
        fe = null;
      }
      if (!fe) throw err("cross_origin_frame", "cannot locate a cross-origin frame; pass x/y for the top frame instead");
      const r = fe.getBoundingClientRect();
      x += r.left + fe.clientLeft;
      y += r.top + fe.clientTop;
      w = w.parent;
    }
    return { x, y };
  }

  const bytesFromB64 = (b64) => {
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  };

  // ---- page.* commands ------------------------------------------------------

  const commands = {
    async query(p) {
      const all = queryAll(p.selector);
      const limit = typeof p.limit === "number" ? p.limit : 100;
      return { count: all.length, elements: all.slice(0, limit).map(describe) };
    },

    async click(p) {
      const el = await locate(p);
      reveal(el);
      const r = el.getBoundingClientRect();
      const x = r.left + (typeof p.offsetX === "number" ? p.offsetX : r.width / 2);
      const y = r.top + (typeof p.offsetY === "number" ? p.offsetY : r.height / 2);
      const button = { left: 0, middle: 1, right: 2 }[p.button || "left"] || 0;
      const count = Math.max(1, Math.min(3, p.count || 1));
      const base = { bubbles: true, cancelable: true, composed: true, view: window, clientX: x, clientY: y, screenX: x, screenY: y, button, ...mods(p.modifiers) };
      const mouse = (type, extra) => el.dispatchEvent(new MouseEvent(type, { ...base, ...extra }));
      const pointer = (type, extra) => el.dispatchEvent(new PointerEvent(type, { ...base, pointerId: 1, pointerType: "mouse", isPrimary: true, ...extra }));
      pointer("pointerover");
      mouse("mouseover");
      pointer("pointermove");
      mouse("mousemove");
      for (let i = 1; i <= count; i++) {
        pointer("pointerdown", { buttons: 1, detail: i });
        mouse("mousedown", { buttons: 1, detail: i });
        if (typeof el.focus === "function") el.focus({ preventScroll: true });
        pointer("pointerup", { detail: i });
        mouse("mouseup", { detail: i });
        if (button === 0) mouse("click", { detail: i });
        else if (button === 2) mouse("contextmenu", { detail: i });
      }
      if (count === 2 && button === 0) mouse("dblclick", { detail: 2 });
      return { x, y };
    },

    async type(p) {
      const el = await locate(p);
      reveal(el);
      if (typeof el.focus === "function") el.focus({ preventScroll: true });
      if (p.clear) clearField(el);
      for (const ch of String(p.text === undefined ? "" : p.text)) {
        if (fireKey(el, "keydown", ch)) {
          fireKey(el, "keypress", ch);
          insertText(el, ch);
        }
        fireKey(el, "keyup", ch);
        if (p.delayMs) await sleep(p.delayMs);
      }
      el.dispatchEvent(new Event("change", { bubbles: true }));
      return { value: typeof el.value === "string" ? el.value : null };
    },

    async press(p) {
      if (typeof p.key !== "string" || !p.key) throw err("bad_request", "key required");
      const el = p.selector ? await locate(p) : document.activeElement || document.body;
      if (p.selector && typeof el.focus === "function") el.focus({ preventScroll: true });
      const m = mods(p.modifiers);
      const plain = !m.ctrlKey && !m.altKey && !m.metaKey;
      const proceed = fireKey(el, "keydown", p.key, m);
      if (proceed) {
        if (p.key.length === 1 || p.key === "Enter") fireKey(el, "keypress", p.key, m);
        // Synthetic keys have no default action; emulate the common ones.
        if (plain && p.key === "Enter") {
          if (el.localName === "input" && el.form) {
            if (typeof el.form.requestSubmit === "function") el.form.requestSubmit();
            else el.form.submit();
          } else if (el.localName === "textarea" || el.isContentEditable) {
            insertText(el, "\n");
          } else if (el.localName === "button" || el.localName === "a") {
            el.click();
          }
        } else if (plain && p.key === "Backspace" && isTextField(el)) {
          el.value = el.value.slice(0, -1);
          el.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: "deleteContentBackward" }));
        } else if (plain && p.key.length === 1) {
          insertText(el, p.key);
        }
      }
      fireKey(el, "keyup", p.key, m);
      return {};
    },

    async scroll(p) {
      const hasPos = typeof p.x === "number" || typeof p.y === "number";
      const hasDelta = typeof p.dx === "number" || typeof p.dy === "number";
      if (p.selector) {
        const el = await locate(p);
        if (hasPos) el.scrollTo(p.x || 0, p.y || 0);
        else if (hasDelta) el.scrollBy(p.dx || 0, p.dy || 0);
        else reveal(el);
        return { x: el.scrollLeft, y: el.scrollTop };
      }
      if (p.to === "top") window.scrollTo(0, 0);
      else if (p.to === "bottom") window.scrollTo(0, document.documentElement.scrollHeight);
      else if (hasPos) window.scrollTo(p.x || 0, p.y || 0);
      else if (hasDelta) window.scrollBy(p.dx || 0, p.dy || 0);
      return { x: window.scrollX, y: window.scrollY };
    },

    async select(p) {
      const el = await locate(p);
      if (el.localName !== "select") throw err("bad_request", "element is not a <select>");
      const values = Array.isArray(p.values) ? p.values.map(String) : null;
      const labels = Array.isArray(p.labels) ? p.labels.map(String) : null;
      const indexes = Array.isArray(p.indexes) ? p.indexes : null;
      const options = Array.from(el.options);
      options.forEach((o, i) => {
        const hit =
          (values && values.includes(o.value)) ||
          (labels && labels.includes(o.label)) ||
          (indexes && indexes.includes(i)) ||
          false;
        if (el.multiple) o.selected = hit;
        else if (hit) o.selected = true;
      });
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
      return { selected: options.filter((o) => o.selected).map((o) => o.value) };
    },

    async upload(p) {
      const el = await locate(p);
      if (el.localName !== "input" || el.type !== "file") throw err("bad_request", "element is not <input type=file>");
      const dt = new DataTransfer();
      for (const f of Array.isArray(p.files) ? p.files : []) {
        if (typeof f.dataB64 !== "string") throw err("bad_request", "each file needs dataB64 or data: {blob}");
        dt.items.add(new File([bytesFromB64(f.dataB64)], f.name || "upload.bin", { type: f.type || "application/octet-stream" }));
      }
      el.files = dt.files;
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
      return { count: el.files.length };
    },

    async wait_for(p) {
      const state = p.state || "visible";
      let predicate = null;
      if (typeof p.code === "string") predicate = new AsyncFunction("args", p.code);
      let last = null;
      const check = () => {
        if (!p.selector) return true;
        const el = queryAll(p.selector)[0];
        if (state === "attached") return el || null;
        if (state === "visible") return el && visible(el) ? el : null;
        if (state === "hidden") return !el || !visible(el);
        if (state === "detached") return !el;
        throw err("bad_request", "state must be attached, visible, hidden or detached");
      };
      if (!predicate) {
        const v = await waitFor(check, budget(p));
        return { matched: true, element: v && v.nodeType === 1 ? describe(v) : null };
      }
      const deadline = Date.now() + budget(p);
      for (;;) {
        if (check()) {
          last = await predicate(p.args);
          if (last) return { matched: true, result: safe(last) };
        }
        if (Date.now() >= deadline) throw err("timeout", "condition not met in time");
        await sleep(100);
      }
    },

    async text(p) {
      if (!p.selector) return { text: document.body ? document.body.innerText : "" };
      const el = await locate(p);
      return { text: el.innerText !== undefined ? el.innerText : el.textContent };
    },

    async html(p) {
      if (!p.selector) return { html: document.documentElement ? document.documentElement.outerHTML : "" };
      const el = await locate(p);
      return { html: p.outer === false ? el.innerHTML : el.outerHTML };
    },

    async rect(p) {
      const el = await locate(p);
      if (p.scrollIntoView) {
        reveal(el);
        await sleep(50);
      }
      const r = el.getBoundingClientRect();
      const o = frameOffset();
      return {
        x: r.left + o.x,
        y: r.top + o.y,
        width: r.width,
        height: r.height,
        cx: r.left + o.x + r.width / 2,
        cy: r.top + o.y + r.height / 2,
      };
    },

    async metrics() {
      const d = document.documentElement;
      return {
        scrollWidth: d ? d.scrollWidth : 0,
        scrollHeight: d ? d.scrollHeight : 0,
        innerWidth: window.innerWidth,
        innerHeight: window.innerHeight,
        scrollX: window.scrollX,
        scrollY: window.scrollY,
        devicePixelRatio: window.devicePixelRatio,
      };
    },

    // Calibration for native input: report where the next trusted pointer
    // movement comes to rest, in viewport coordinates.
    pointer_probe(p) {
      return new Promise((resolve, reject) => {
        let last = null;
        let settle = null;
        const stop = () => {
          window.removeEventListener("mousemove", onMove, true);
          clearTimeout(settle);
          clearTimeout(limit);
        };
        function onMove(e) {
          if (!e.isTrusted) return;
          last = { clientX: e.clientX, clientY: e.clientY };
          clearTimeout(settle);
          settle = setTimeout(() => {
            stop();
            resolve(last);
          }, p.settleMs || 150);
        }
        const limit = setTimeout(() => {
          stop();
          reject(err("timeout", "no pointer movement seen"));
        }, p.timeoutMs || 2500);
        window.addEventListener("mousemove", onMove, true);
      });
    },

    inject(p) {
      if (typeof p.code !== "string") throw err("bad_request", "code required");
      return injectPage(p.code, p.args, true, p.timeoutMs);
    },
  };

  globalThis.__foxtrotd = Object.freeze({ api, injectPage, safe });
  connect();
})();

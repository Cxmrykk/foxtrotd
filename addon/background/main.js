"use strict";

// Manager-only commands and start-up.
BD.agentState = { proxyListener: null, downloadListener: null };

const dialogsCode = (accept) =>
  `const ok = ${accept ? "true" : "false"};` +
  `window.alert = function () {};` +
  `window.confirm = function () { return ok; };` +
  `window.prompt = function (m, d) { return ok ? (d === undefined ? "" : String(d)) : null; };`;

BD.handlers.set("agent.configure", async (m) => {
  const st = BD.agentState;

  if (st.proxyListener) {
    browser.webRequest.onAuthRequired.removeListener(st.proxyListener);
    st.proxyListener = null;
  }
  if (m.proxyAuth && m.proxyAuth.username) {
    const seen = new Set();
    const creds = { username: String(m.proxyAuth.username), password: String(m.proxyAuth.password || "") };
    st.proxyListener = (d) => {
      if (!d.isProxy) return {};
      if (seen.has(d.requestId)) return { cancel: true }; // wrong credentials: do not loop
      seen.add(d.requestId);
      setTimeout(() => seen.delete(d.requestId), 60000);
      return { authCredentials: creds };
    };
    browser.webRequest.onAuthRequired.addListener(st.proxyListener, { urls: ["<all_urls>"] }, ["blocking"]);
  }

  await BD.unregisterScript("agent:dialogs");
  if (m.dialogs === "accept" || m.dialogs === "dismiss") {
    await BD.registerScript(
      { matches: ["<all_urls>"], allFrames: true, runAt: "document_start", world: "page", js: dialogsCode(m.dialogs === "accept") },
      { id: "agent:dialogs" }
    );
  }

  if (st.downloadListener) {
    browser.downloads.onCreated.removeListener(st.downloadListener);
    st.downloadListener = null;
  }
  if (m.downloads === "deny") {
    st.downloadListener = (item) => {
      browser.downloads.cancel(item.id).catch(() => {});
      browser.downloads.erase({ id: item.id }).catch(() => {});
    };
    browser.downloads.onCreated.addListener(st.downloadListener);
  }
  return {};
});

BD.handlers.set("session.close", async (m) => {
  if (!m.session) return {};
  for (const dispose of BD.disposers) {
    try {
      dispose(m.session);
    } catch (e) {
      console.error("browserd: disposer failed", e);
    }
  }
  return {};
});

BD.handlers.set("agent.ping", async () => ({ agent: BD.VERSION, ts: Date.now() }));

(async () => {
  try {
    await BD.restoreScripts();
    await BD.restoreModules();
  } catch (e) {
    console.error("browserd: restore failed", e);
  }
  BD.connect();
})();

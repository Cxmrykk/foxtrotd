"use strict";

// Manager-only commands and start-up.
FT.agentState = { proxyListener: null, downloadListener: null };

const dialogsCode = (accept) =>
  `const ok = ${accept ? "true" : "false"};` +
  `window.alert = function () {};` +
  `window.confirm = function () { return ok; };` +
  `window.prompt = function (m, d) { return ok ? (d === undefined ? "" : String(d)) : null; };`;

FT.handlers.set("agent.configure", async (m) => {
  const st = FT.agentState;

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

  await FT.unregisterScript("agent:dialogs");
  if (m.dialogs === "accept" || m.dialogs === "dismiss") {
    await FT.registerScript(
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

FT.handlers.set("session.close", async (m) => {
  if (!m.session) return {};
  for (const dispose of FT.disposers) {
    try {
      dispose(m.session);
    } catch (e) {
      console.error("foxtrotd: disposer failed", e);
    }
  }
  return {};
});

FT.handlers.set("agent.ping", async () => ({ agent: FT.VERSION, ts: Date.now() }));

(async () => {
  try {
    await FT.restoreScripts();
    await FT.restoreModules();
  } catch (e) {
    console.error("foxtrotd: restore failed", e);
  }
  FT.connect();
})();

/* MAIN world 钩子：在页面主线程包装 fetch / XHR，从签发接口的响应文本里
 * 提取下载直链，postMessage 传给隔离世界的 content script。
 * 注意：MAIN world 没有 chrome.* 扩展 API，这里只做页面侧拦截与消息上报。
 */
"use strict";

(function () {
  if (window.__tfHookInstalled) return;
  window.__tfHookInstalled = true;

  const URL_RE = /https?:\/\/[^\s"'\\<>()\]\\]+/g;

  function extract(text) {
    if (!text) return [];
    const out = [];
    let m;
    URL_RE.lastIndex = 0;
    while ((m = URL_RE.exec(text)) !== null) {
      const url = m[0].replace(/[.,;，。；]+$/, "");
      if (typeof tfMatchDlink === "function" && tfMatchDlink(url) && !tfIsStaticAsset(url)) out.push(url);
    }
    return [...new Set(out)];
  }

  function report(text) {
    const urls = extract(text);
    if (urls.length) window.postMessage({ __tf: true, urls }, "*");
  }

  // 包装 fetch
  const origFetch = window.fetch;
  if (typeof origFetch === "function") {
    window.fetch = function (...args) {
      const p = origFetch.apply(this, args);
      p.then((resp) => {
        try { resp.clone().text().then(report).catch(() => {}); } catch (e) {}
      }).catch(() => {});
      return p;
    };
  }

  // 包装 XMLHttpRequest
  const origOpen = XMLHttpRequest.prototype.open;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (...args) {
    this.addEventListener("load", () => {
      try { report(this.responseText); } catch (e) {}
    });
    return origOpen.apply(this, args);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    return origSend.apply(this, args);
  };
})();

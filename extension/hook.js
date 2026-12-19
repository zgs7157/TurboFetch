/* MAIN world 钩子：在页面主线程包装 fetch / XHR / 链接点击 / window.open，
 * 从签发接口的响应文本或用户点击的直链里提取下载地址，postMessage 传给隔离世界的
 * content script。
 * 注意：MAIN world 没有 chrome.* 扩展 API，这里只做页面侧拦截与消息上报。
 *
 * 为什么还要拦点击：
 *   油猴脚本（Tampermonkey）签发出的直链通常挂在它自己渲染的「直接下载」按钮上，
 *   点击时要么 a.click()、要么 window.open()、要么交给 GM_download。前两种会在
 *   这里被捕获并带 auto:true 立即推送；GM_download 走的是浏览器下载接口，由
 *   background 的 downloads.onCreated 兜底捕获并取消浏览器自带的重复下载。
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
      if (typeof tfMatchDlink === "function" && tfMatchDlink(url) && !tfIsStaticAsset(url) && !tfIsWebHost(url)) out.push(url);
    }
    return [...new Set(out)];
  }

  function isCandidate(url) {
    return typeof tfIsCandidate === "function" && tfIsCandidate(url);
  }

  function report(text) {
    const urls = extract(text);
    if (urls.length) window.postMessage({ __tf: true, urls }, "*");
  }

  /* 点击（含程序化 a.click()）命中直链：立即推送，不等浏览器自己下。 */
  function dlinkFromClick(e) {
    try {
      let el = e && e.target;
      if (el && el.nodeType === 3) el = el.parentElement; // 文本节点
      const a = el && el.closest ? el.closest("a[href]") : null;
      if (!a) return null;
      const href = a.href || a.getAttribute("href") || "";
      if (!/^https?:/i.test(href) || !isCandidate(href) || tfIsWebHost(href)) return null;
      return { url: href, filename: a.getAttribute("download") || "" };
    } catch (err) { return null; }
  }

  window.addEventListener("click", function (e) {
    try {
      const hit = dlinkFromClick(e);
      if (hit) {
        window.postMessage({ __tf: true, urls: [hit.url], filename: hit.filename,
                             auto: true, via: "click" }, "*");
      }
    } catch (err) { /* 钩子绝不能影响页面本身 */ }
  }, true);

  /* window.open(直链) 同样立即推送。保留原行为，让浏览器先打开，
   * 若下载器推送成功 background 会取消浏览器这条重复下载。 */
  const origOpen = window.open;
  if (typeof origOpen === "function") {
    window.open = function (url, ...rest) {
      try {
        const href = typeof url === "string" && url ? new URL(url, location.href).href : "";
        if (href && isCandidate(href) && !tfIsWebHost(href)) {
          window.postMessage({ __tf: true, urls: [href], auto: true, via: "popup" }, "*");
        }
      } catch (err) { /* ignore */ }
      return origOpen.apply(this, arguments);
    };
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
  const origOpenXhr = XMLHttpRequest.prototype.open;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (...args) {
    this.addEventListener("load", () => {
      try { report(this.responseText); } catch (e) {}
    });
    return origOpenXhr.apply(this, args);
  };
  XMLHttpRequest.prototype.send = function (...args) {
    return origSend.apply(this, args);
  };
})();
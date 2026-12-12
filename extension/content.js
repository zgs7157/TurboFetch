/* TurboFetch 网盘助手 · content script。
 * 职责：读页面可见 Cookie、扫描本页资源条目里的直链、注入手动推送按钮；
 * 真正的请求拦截与 Cookie 补全在 background 完成。
 */
"use strict";

(function () {
  const rule = tfRuleForUrl(location.href);
  if (!rule) return;

  const seen = new Set();
  const pending = []; // MAIN world 钩子抓到、尚未推送的候选直链

  /* 从一段文本里抽出所有 http(s) 直链，按规则过滤。 */
  function extractDlinks(text) {
    if (!text) return [];
    const re = /https?:\/\/[^\s"'\\<>()\]]+/g;
    const out = [];
    let m;
    while ((m = re.exec(text)) !== null) {
      const url = m[0].replace(/[.,;，。；]+$/, "");
      if (tfMatchDlink(url) && !tfIsStaticAsset(url) && !seen.has(url)) out.push(url);
    }
    return out;
  }

  /* 扫描 performance 资源条目里的直链。 */
  function scanResources() {
    const urls = (performance.getEntriesByType("resource") || [])
      .map((e) => e.name)
      .filter((u) => tfIsCandidate(u));
    return urls.filter((u) => !seen.has(u));
  }

  /* 接收 MAIN world 钩子从 fetch/XHR 响应里抓到的直链。 */
  window.addEventListener("message", (e) => {
    if (e.source !== window || !e.data || !e.data.__tf) return;
    (e.data.urls || []).forEach((u) => {
      if (!seen.has(u) && !pending.includes(u)) pending.push(u);
    });
  });

  function send(payload) {
    try { chrome.runtime.sendMessage(Object.assign({ source: rule.label }, payload)); }
    catch (e) { /* 扩展重载期间忽略 */ }
  }

  function reportUrls(urls, filename) {
    if (!urls.length) return;
    urls.forEach((u) => seen.add(u));
    send({
      type: "capture",
      urls: urls,
      filename: filename || "",
      pageUrl: location.href,
      documentCookie: document.cookie || ""
    });
  }

  /* 页面可见 Cookie 先报给 background 缓存（HttpOnly 的由 background 用 cookies API 补）。 */
  send({ type: "page-cookie", pageUrl: location.href, documentCookie: document.cookie || "" });

  /* 注入浮动按钮。 */
  function mountButton() {
    if (document.getElementById("tf-fetch-btn")) return;
    const btn = document.createElement("button");
    btn.id = "tf-fetch-btn";
    btn.textContent = "⤓ 推送到 TurboFetch";
    btn.style.cssText = [
      "position:fixed", "right:18px", "bottom:18px", "z-index:999999",
      "padding:10px 14px", "border:0", "border-radius:10px", "cursor:pointer",
      "background:#3fb950", "color:#0d1117", "font:600 13px/1.4 system-ui,sans-serif",
      "box-shadow:0 6px 18px rgba(0,0,0,.35)"
    ].join(";");
    btn.addEventListener("click", () => {
      const urls = [...pending, ...scanResources()].filter(
        (u, i, a) => a.indexOf(u) === i && !seen.has(u)
      );
      if (urls.length) {
        reportUrls(urls, "");
        pending.length = 0;
        btn.textContent = `✓ 已推送 ${urls.length} 条`;
        setTimeout(() => (btn.textContent = "⤓ 推送到 TurboFetch"), 1600);
      } else {
        btn.textContent = "未抓到直链，请先在页面点一次下载";
        setTimeout(() => (btn.textContent = "⤓ 推送到 TurboFetch"), 1800);
      }
    });
    document.documentElement.appendChild(btn);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountButton);
  } else {
    mountButton();
  }

  /* 加载完成后不自动上报：页面资源列表多为静态资源与接口请求，容易误报；
   * 真实文件直链由 background 的 webRequest 兜底，或点浮动按钮手动推送。 */


  /* 暴露给页面手动触发（备用）。 */
  window.__turbofetchCapture = function (filename) {
    reportUrls(scanResources(), filename || "");
  };
})();

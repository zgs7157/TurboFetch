/* TurboFetch 网盘助手 · content script。
 * 职责：读页面可见 Cookie、扫描本页资源条目里的直链、接收油猴脚本/页面钩子上报的
 * 直链并立即推送、注入手动推送按钮；真正的请求拦截、Cookie 补全与重复下载取消在
 * background 完成。
 */
"use strict";

(function () {
  const rule = tfRuleForUrl(location.href);
  if (!rule) return;

  const seen = new Set();
  const pending = []; // MAIN world 钩子抓到、尚未推送的候选直链
  let btnEl = null;
  let flashTimer = null;

  function flash(text, ms) {
    if (!btnEl) return;
    btnEl.textContent = text;
    if (flashTimer) clearTimeout(flashTimer);
    flashTimer = setTimeout(() => {
      if (btnEl) btnEl.textContent = "⤓ 推送到 TurboFetch";
    }, ms || 1800);
  }

  function send(payload, cb) {
    try {
      chrome.runtime.sendMessage(Object.assign({ source: rule.label }, payload), (resp) => {
        // 读一下 lastError，避免扩展重载时控制台刷 "Unchecked runtime.lastError"
        const err = chrome.runtime.lastError;
        if (cb) cb(err ? null : resp);
      });
    } catch (e) { /* 扩展重载期间忽略 */ }
  }

  function describeResult(resp) {
    if (!resp) return "推送失败：扩展后台未响应";
    if (resp.unauthorized) return "推送失败：token 不一致";
    if (resp.offline) return "未连上 TurboFetch，请先打开电脑端";
    if (resp.pushed > 0) return `✓ 已推送到 TurboFetch（${resp.pushed} 条）`;
    return "已在队列中（重复直链已忽略）";
  }

  function reportUrls(urls, filename, auto, via) {
    if (!urls.length) return;
    urls.forEach((u) => seen.add(u));
    send({
      type: "capture",
      urls: urls,
      filename: filename || "",
      pageUrl: location.href,
      documentCookie: document.cookie || "",
      via: via || ""
    }, (resp) => {
      if (auto) flash(describeResult(resp), 2600);
    });
  }

  /* 接收 MAIN world 钩子上报：
   * - auto:true（点击直链 / window.open，多为油猴脚本的「直接下载」）→ 立即推送；
   * - 其他（fetch/XHR 响应里扫到的候选）→ 先进 pending，等用户点浮动按钮再推。 */
  window.addEventListener("message", (e) => {
    if (e.source !== window || !e.data || !e.data.__tf) return;
    const fresh = (e.data.urls || []).filter(
      (u) => !seen.has(u) && tfIsCandidate(u) && !tfIsWebHost(u)
    );
    if (!fresh.length) return;
    if (e.data.auto) {
      reportUrls(fresh, e.data.filename || "", true, e.data.via || "油猴脚本");
    } else {
      fresh.forEach((u) => { if (!pending.includes(u)) pending.push(u); });
    }
  });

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
    btnEl = btn;
    btn.addEventListener("click", () => {
      const urls = [...pending, ...scanResources()].filter(
        (u, i, a) => a.indexOf(u) === i && !seen.has(u)
      );
      if (urls.length) {
        reportUrls(urls, "", true, "手动推送");
        pending.length = 0;
      } else {
        flash("未抓到直链，请先在页面点一次下载", 2200);
      }
    });
    document.documentElement.appendChild(btn);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountButton);
  } else {
    mountButton();
  }

  /* 暴露给页面手动触发（备用）。 */
  window.__turbofetchCapture = function (filename) {
    reportUrls(scanResources(), filename || "", true, "页面手动");
  };
})();
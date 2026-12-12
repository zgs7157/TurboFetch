/* TurboFetch 网盘助手 · background service worker。
 * 拦截网盘下载直链 → 用 cookies API 补全登录 Cookie → POST 到本机 TurboFetch。
 */
"use strict";

importScripts("rules.js");

const DEFAULT_BASE = "http://127.0.0.1:47810";
const DEDUP_MS = 5 * 60 * 1000;

const recent = new Map(); // url -> timestamp
const pageCookies = {};  // pageUrl -> documentCookie（content 上报的非 HttpOnly 部分）

async function getConfig() {
  const cfg = await chrome.storage.local.get({ baseUrl: DEFAULT_BASE, token: "" });
  return { baseUrl: (cfg.baseUrl || DEFAULT_BASE).replace(/\/+$/, ""), token: cfg.token || "" };
}

/* 读取规则对应域下的浏览器 Cookie，拼成 Cookie 头。 */
async function buildCookie(rule, pageUrl, docCookie) {
  const jars = [];
  for (const domain of rule.cookieDomains) {
    try {
      const cs = await chrome.cookies.getAll({ domain });
      cs.forEach((c) => jars.push(c));
    } catch (e) { /* 该域无权限则跳过 */ }
  }
  const map = new Map();
  jars.forEach((c) => map.set(c.name, c.value));
  // content 上报的可见 Cookie 兜底补充（不覆盖已取到的同名项）
  (docCookie || "").split(";").forEach((part) => {
    const i = part.indexOf("=");
    if (i > 0) {
      const k = part.slice(0, i).trim();
      const v = part.slice(i + 1).trim();
      if (k && !map.has(k)) map.set(k, v);
    }
  });
  if (!map.size) return "";
  return [...map.entries()].map(([k, v]) => `${k}=${v}`).join("; ");
}

function filenameFromUrl(url) {
  try {
    const u = new URL(url);
    const last = decodeURIComponent(u.pathname.split("/").filter(Boolean).pop() || "");
    return last.length > 1 ? last : "";
  } catch (e) { return ""; }
}

async function pushOne(rule, url, pageUrl, docCookie, filename) {
  const now = Date.now();
  const last = recent.get(url) || 0;
  if (now - last < DEDUP_MS) return; // 去重：短时间内同一签名直链不重复推
  recent.set(url, now);

  const { baseUrl, token } = await getConfig();
  const cookie = await buildCookie(rule, pageUrl, docCookie);
  const headers = {};
  if (cookie) headers["Cookie"] = cookie;
  headers["Referer"] = rule.referer || pageUrl || "";

  const body = {
    url,
    headers,
    filename: filename || filenameFromUrl(url),
    source: rule.label
  };

  let status = "ok";
  let err = "";
  try {
    const resp = await fetch(`${baseUrl}/push`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Token": token },
      body: JSON.stringify(body)
    });
    if (!resp.ok) { status = resp.status === 401 ? "unauthorized" : "error"; err = `HTTP ${resp.status}`; }
  } catch (e) {
    status = "offline";
    err = String(e && e.message || e);
  }
  await recordLog({ url, source: rule.label, status, err, at: now });
}

async function recordLog(entry) {
  const { logs = [] } = await chrome.storage.local.get({ logs: [] });
  logs.unshift(entry);
  await chrome.storage.local.set({ logs: logs.slice(0, 30) });
}

async function captureUrl(url, rule, pageUrl, docCookie, filename) {
  if (!url || !rule) return;
  await pushOne(rule, url, pageUrl || rule.referer, docCookie, filename);
}

/* 监听页面真实下载请求（webRequest 兜底，不依赖页面脚本包装）。 */
chrome.webRequest.onBeforeRequest.addListener(
  (details) => {
    const rule = tfMatchDlink(details.url);
    if (rule && !tfIsStaticAsset(details.url)) {
      const pageUrl = details.tabId >= 0 ? (details.initiator || "") : "";
      captureUrl(details.url, rule, pageUrl, "", "");
    }
  },
  { urls: ["<all_urls>"] }
);

/* content script 消息。 */
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    if (!msg || !msg.type) return;
    if (msg.type === "page-cookie") {
      pageCookies[msg.pageUrl] = msg.documentCookie || "";
      sendResponse({ ok: true });
      return;
    }
    if (msg.type === "capture" || msg.type === "manual") {
      const rule = tfRuleForUrl(msg.pageUrl) || tfMatchDlink((msg.urls || [])[0]);
      const docCookie = msg.documentCookie || pageCookies[msg.pageUrl] || "";
      for (const u of (msg.urls || [])) {
        if (tfIsStaticAsset(u)) continue; // 图片/脚本/样式/JSON 等静态资源不入队
        const r = tfMatchDlink(u) || rule;
        await captureUrl(u, r, msg.pageUrl, docCookie, msg.filename);
      }
      sendResponse({ ok: true });
      return;
    }
    if (msg.type === "health") {
      const { baseUrl, token } = await getConfig();
      try {
        const resp = await fetch(`${baseUrl}/health?token=${encodeURIComponent(token)}`);
        sendResponse({ ok: resp.ok, status: resp.status });
      } catch (e) {
        sendResponse({ ok: false, status: "offline", err: String(e && e.message || e) });
      }
      return;
    }
    sendResponse({ ok: false, error: "unknown message" });
  })();
  return true; // 异步 sendResponse
});

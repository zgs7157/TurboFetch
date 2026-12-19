/* TurboFetch 网盘助手 · background service worker。
 * 三条捕获路径，最终都走 pushOne 推送到本机 TurboFetch：
 *   1. webRequest.onBeforeRequest：页面真实发起的网盘 CDN 请求；
 *   2. downloads.onCreated / onChanged：油猴脚本 GM_download、a[download]、
 *      window.open 等触发的浏览器下载——推送成功后取消浏览器这条重复下载；
 *   3. content script 上报的 capture / manual：点击直链、浮动按钮手动推送。
 * 推送前用 cookies API 补全登录 Cookie，并带上 Referer。
 */
"use strict";

importScripts("rules.js");

const DEFAULT_BASE = "http://127.0.0.1:47810";
const DEDUP_MS = 5 * 60 * 1000;
// Tampermonkey / Tampermonkey Beta 的扩展 ID：用来在日志里区分“油猴脚本”
const TM_IDS = new Set([
  "iikmkjmpaadaobahmlepeloendndfphd", // Tampermonkey (Edge / Chrome)
  "dhdgffkkebhmkfjojejmpbldmpobfkfo"  // Tampermonkey (Chrome Web Store)
]);

const recent = new Map();       // url -> 上次成功推送时间
const inflight = new Map();     // url -> 进行中的推送 Promise（并发去重）
const handledDownloads = new Set(); // 已处理过的 download id
const pageCookies = {};         // pageUrl -> documentCookie（content 上报的非 HttpOnly 部分）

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

/* 返回推送状态：ok / dup（近期已推过）/ unauthorized / error / offline */
async function pushOne(rule, url, pageUrl, docCookie, filename, via) {
  const now = Date.now();
  const last = recent.get(url) || 0;
  if (now - last < DEDUP_MS) return "dup";
  if (inflight.has(url)) return inflight.get(url);

  const task = (async () => {
    const { baseUrl, token } = await getConfig();
    const cookie = await buildCookie(rule, pageUrl, docCookie);
    const headers = {};
    if (cookie) headers["Cookie"] = cookie;
    headers["Referer"] = rule.referer || pageUrl || "";

    const body = {
      url,
      headers,
      filename: filename || filenameFromUrl(url),
      source: rule.label,
      via: via || ""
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
    if (status === "ok") recent.set(url, Date.now());
    await recordLog({ url, source: rule.label, via: via || "", status, err, at: now });
    return status;
  })();

  inflight.set(url, task);
  try { return await task; } finally { inflight.delete(url); }
}

async function recordLog(entry) {
  const { logs = [] } = await chrome.storage.local.get({ logs: [] });
  logs.unshift(entry);
  await chrome.storage.local.set({ logs: logs.slice(0, 30) });
}

async function captureUrl(url, rule, pageUrl, docCookie, filename, via) {
  if (!url || !rule) return "error";
  return pushOne(rule, url, pageUrl || rule.referer, docCookie, filename, via || "");
}

/* 路径 1：页面真实下载请求（webRequest 兜底，不依赖页面脚本包装）。
 * 只认真正落到 CDN 的文件请求：网盘网页/API 域名、XHR/脚本/图片等资源一律不推，
 * 否则打开网盘页面时那些 /api/... 接口会被当成直链灌进下载队列。 */
const WEB_SKIP_TYPES = new Set([
  "xmlhttprequest", "script", "stylesheet", "image", "font", "media",
  "ping", "csp_report", "websocket", "webtransport", "webbundle"
]);
chrome.webRequest.onBeforeRequest.addListener(
  (details) => {
    if (WEB_SKIP_TYPES.has(details.type)) return;
    if (tfIsWebHost(details.url)) return;
    const rule = tfMatchDlink(details.url);
    if (rule && !tfIsStaticAsset(details.url)) {
      const pageUrl = details.tabId >= 0 ? (details.initiator || "") : "";
      captureUrl(details.url, rule, pageUrl, "", "", "页面请求");
    }
  },
  { urls: ["<all_urls>"] }
);

/* ---------- 路径 2：油猴脚本 / 浏览器下载 ---------- */

function filenameFromDownload(it) {
  const p = (it.filename || "").split(/[\\/]/).pop();
  return p || filenameFromUrl(it.finalUrl || it.url || "");
}

/* 推送成功后取消浏览器自带的那份下载，并清掉它的下载记录与残留半成品。 */
async function cancelBrowserDownload(id) {
  try { await chrome.downloads.cancel(id); } catch (e) {}
  try { await chrome.downloads.removeFile(id); } catch (e) {}
  try { await chrome.downloads.erase({ id }); } catch (e) {}
}

// 网盘网页/API 域名（pan.quark.cn/api/... 这类）要等 302 跳转后的 finalUrl，
// 只有在没有跳转且下载已经跑了一会儿时，才退而用原始 URL。
const WEB_URL_GRACE_MS = 2200;

async function checkDownload(id) {
  if (handledDownloads.has(id)) return;
  let it = null;
  try {
    const arr = await chrome.downloads.search({ id });
    it = arr && arr[0];
  } catch (e) { return; }
  if (!it) return;

  const startedAt = Date.parse(it.startTime || "");
  const age = startedAt ? Date.now() - startedAt : 99999;
  // finalUrl 优先：GM_download 或 302 跳转后，这里才是真正的 CDN 直链
  const raw = [it.finalUrl, it.url].filter((u) => /^https?:/i.test(u || ""));
  const urls = [...new Set(raw)].filter((u) => {
    if (u === it.finalUrl) return true;            // finalUrl 是最终地址，直接认
    return !(tfIsWebHost(u) && age < WEB_URL_GRACE_MS); // 原始 URL 是网盘页面/API，先等跳转
  });

  for (const u of urls) {
    const rule = tfMatchDlink(u);
    if (!rule || tfIsStaticAsset(u)) continue;
    if (handledDownloads.has(id)) return;
    handledDownloads.add(id);
    const via = TM_IDS.has(it.byExtensionId || "") ? "油猴脚本" : "浏览器下载";
    const st = await captureUrl(u, rule, it.referrer || rule.referer, "", filenameFromDownload(it), via);
    if (st === "ok" || st === "dup") {
      // 只有推成功（或刚刚已推过）才取消浏览器这条；下载器离线时保留浏览器下载
      await cancelBrowserDownload(id);
    }
    return;
  }
}

function scheduleDownloadCheck(id) {
  if (id == null) return;
  [0, 350, 1200, 2500].forEach((ms) => {
    setTimeout(() => { checkDownload(id); }, ms);
  });
}

if (chrome.downloads && chrome.downloads.onCreated) {
  chrome.downloads.onCreated.addListener((item) => {
    if (item && item.id != null) scheduleDownloadCheck(item.id);
  });
  if (chrome.downloads.onChanged) {
    // 有些油猴下载一开始只有中间 URL，等 finalUrl 出来再看一次
    chrome.downloads.onChanged.addListener((delta) => {
      if (delta && delta.id != null && delta.finalUrl) scheduleDownloadCheck(delta.id);
    });
  }
}

/* ---------- 路径 3：content script 消息 ---------- */
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  (async () => {
    if (!msg || !msg.type) return;
    if (msg.type === "page-cookie") {
      pageCookies[msg.pageUrl] = msg.documentCookie || "";
      sendResponse({ ok: true });
      return;
    }
    if (msg.type === "capture" || msg.type === "manual") {
      const docCookie = msg.documentCookie || pageCookies[msg.pageUrl] || "";
      let pushed = 0, offline = false, unauthorized = false;
      for (const u of (msg.urls || [])) {
        if (!u || tfIsStaticAsset(u) || tfIsWebHost(u)) continue; // 静态资源 / 网盘页面与 API 不入队
        const r = tfMatchDlink(u);
        if (!r) continue; // 只接受命中 CDN 直链规则的 URL，避免页面脚本伪造消息塞任意链接
        const st = await captureUrl(u, r, msg.pageUrl, docCookie, msg.filename, msg.via || "页面捕获");
        if (st === "ok" || st === "dup") pushed++;
        if (st === "offline") offline = true;
        if (st === "unauthorized") unauthorized = true;
      }
      sendResponse({ ok: true, pushed, offline, unauthorized });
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
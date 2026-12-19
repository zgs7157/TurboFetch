/* 扩展「油猴脚本直接下载 → 推送 TurboFetch」自测（Node 22，无需浏览器）。
 * 用 mock chrome API + 本地假 /push 服务，验证：
 *   1. 浏览器下载接口里出现网盘 CDN 直链（GM_download / a[download] / window.open）→ 推送 + 取消浏览器下载
 *   2. GM_download 先给中间 URL、onChanged 才补 finalUrl → 仍能捕获
 *   3. 下载器离线 → 不取消浏览器下载，日志记录 offline
 *   4. content 点击直链 / 手动推送消息 → 推送并带 via
 *   5. hook.js 点击 a[href=直链]、window.open(直链) → postMessage auto:true
 *   6. 规则覆盖 baidupcs.com / aliyundrive.net / alicloudccp.com
 * 运行：node tests/extension_userscript_test.mjs
 */
import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "extension");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const results = [];
function check(name, cond, extra) {
  results.push({ name, ok: !!cond });
  console.log((cond ? "PASS " : "FAIL ") + name + (cond || extra === undefined ? "" : "  -> " + JSON.stringify(extra)));
}
async function waitFor(fn, timeout = 4000) {
  const end = Date.now() + timeout;
  while (Date.now() < end) {
    if (fn()) return true;
    await sleep(40);
  }
  return false;
}

/* ---------------- 假 TurboFetch /push 服务 ---------------- */
const received = [];
const server = http.createServer((req, res) => {
  let body = "";
  req.on("data", (c) => (body += c));
  req.on("end", () => {
    if (req.url === "/push" && req.method === "POST" && req.headers["x-token"] === "test-token") {
      received.push(JSON.parse(body));
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end('{"ok":true}');
    } else {
      res.writeHead(401, { "Content-Type": "application/json" });
      res.end('{"ok":false}');
    }
  });
});
await new Promise((r) => server.listen(0, "127.0.0.1", r));
const port = server.address().port;
// 找一个关掉的端口模拟下载器离线
const dead = http.createServer();
await new Promise((r) => dead.listen(0, "127.0.0.1", r));
const deadPort = dead.address().port;
await new Promise((r) => dead.close(r));

/* ---------------- mock chrome ---------------- */
const storage = { baseUrl: `http://127.0.0.1:${port}`, token: "test-token" };
const cookies = [
  { name: "BDUSS", value: "baidu-cookie", domain: ".baidu.com" },
  { name: "__puus", value: "quark-cookie", domain: ".quark.cn" },
  { name: "__pus", value: "alipan-cookie", domain: ".alipan.com" },
  { name: "UID", value: "115-cookie", domain: ".115.com" }
];
const downloadItems = new Map();
const canceled = [];
const removedFiles = [];
const erased = [];
const onCreatedFns = [];
const onChangedFns = [];
const onRequestFns = [];
let onMessageFn = null;

const chromeMock = {
  storage: {
    local: {
      async get(defaults) { return Object.assign({}, defaults, storage); },
      async set(obj) { Object.assign(storage, obj); }
    }
  },
  cookies: {
    async getAll({ domain }) {
      const d = String(domain || "").replace(/^\./, "").toLowerCase();
      return cookies.filter((c) => c.domain.replace(/^\./, "").toLowerCase().endsWith(d));
    }
  },
  webRequest: {
    onBeforeRequest: { addListener(fn) { onRequestFns.push(fn); } }
  },
  downloads: {
    onCreated: { addListener(fn) { onCreatedFns.push(fn); } },
    onChanged: { addListener(fn) { onChangedFns.push(fn); } },
    async search({ id }) { const it = downloadItems.get(id); return it ? [Object.assign({}, it)] : []; },
    async cancel(id) { canceled.push(id); },
    async removeFile(id) { removedFiles.push(id); },
    async erase(q) { erased.push(q.id); }
  },
  runtime: {
    onMessage: { addListener(fn) { onMessageFn = fn; } }
  }
};

/* ---------------- 载入 background.js ---------------- */
const sandbox = { console, setTimeout, clearTimeout, URL, chrome: chromeMock, fetch: (...a) => fetch(...a) };
const ctx = vm.createContext(sandbox);
sandbox.importScripts = (f) => vm.runInContext(fs.readFileSync(path.join(ROOT, f), "utf8"), ctx);
vm.runInContext(fs.readFileSync(path.join(ROOT, "background.js"), "utf8"), ctx);

const fireCreated = (item) => onCreatedFns.forEach((fn) => fn(Object.assign({}, item)));
const fireChanged = (delta) => onChangedFns.forEach((fn) => fn(delta));

/* 1) 浏览器下载接口里的百度 CDN 直链（a[download] / window.open 落地） */
const nowIso = () => new Date().toISOString();
downloadItems.set(101, {
  id: 101, url: "https://d.pcs.baidu.com/file/abc?sign=1", finalUrl: "",
  referrer: "https://pan.baidu.com/s/xxxx", filename: "C:\\Users\\Administrator\\Downloads\\电影.mp4",
  byExtensionId: "", state: "in_progress", startTime: nowIso()
});
fireCreated(downloadItems.get(101));
await waitFor(() => received.length >= 1);
await sleep(150);
check("下载直链被推送", received.length === 1 && received[0].url.includes("d.pcs.baidu.com/file/abc"), received[0]);
check("Cookie 已从浏览器补全", /BDUSS=baidu-cookie/.test(received[0]?.headers?.Cookie || ""), received[0]?.headers);
check("Referer 使用规则里的网盘地址", received[0]?.headers?.Referer === "https://pan.baidu.com/", received[0]?.headers);
check("文件名取自浏览器下载项", received[0]?.filename === "电影.mp4", received[0]?.filename);
check("来源标记为浏览器下载", received[0]?.via === "浏览器下载", received[0]?.via);
check("推送成功后取消浏览器重复下载", canceled.includes(101), canceled);

/* 2) GM_download：onCreated 时只有中间 URL，onChanged 补 finalUrl 后才识别为油猴脚本 */
downloadItems.set(102, {
  id: 102, url: "https://pan.quark.cn/api/download?fid=1", finalUrl: "",
  referrer: "", filename: "C:\\Users\\Administrator\\Downloads\\夸克资源.zip",
  byExtensionId: "iikmkjmpaadaobahmlepeloendndfphd", state: "in_progress", startTime: nowIso()
});
fireCreated(downloadItems.get(102));
await sleep(600);
check("中间 URL（网盘网页/API）不误推", received.length === 1, received.length);
downloadItems.set(102, Object.assign({}, downloadItems.get(102), {
  finalUrl: "https://dl-pc.quark.cn/file/xyz?sign=2"
}));
fireChanged({ id: 102, finalUrl: { current: "https://dl-pc.quark.cn/file/xyz?sign=2" } });
await waitFor(() => received.length >= 2);
await sleep(150);
check("onChanged 拿到 finalUrl 后推送", received.length === 2 && received[1].url.includes("dl-pc.quark.cn/file/xyz"), received[1]);
check("识别为油猴脚本来源", received[1]?.via === "油猴脚本", received[1]?.via);
check("夸克 Cookie 已补全", /__puus=quark-cookie/.test(received[1]?.headers?.Cookie || ""), received[1]?.headers);
check("GM 下载同样被取消", canceled.includes(102), canceled);
check("旧的百度下载只推一次（5 分钟内去重）", received.filter((r) => r.url.includes("d.pcs.baidu.com/file/abc")).length === 1);

/* 3) 下载器离线：不取消浏览器下载 */
storage.baseUrl = `http://127.0.0.1:${deadPort}`;
downloadItems.set(103, {
  id: 103, url: "https://cn-beijing-data.aliyundrive.net/abc/file.zip?x=1", finalUrl: "",
  referrer: "https://www.alipan.com/drive/file", filename: "C:\\Users\\Administrator\\Downloads\\file.zip",
  byExtensionId: "", state: "in_progress", startTime: nowIso()
});
fireCreated(downloadItems.get(103));
await sleep(900);
check("离线时不取消浏览器下载", !canceled.includes(103), canceled);
const logs = storage.logs || [];
check("离线结果写入日志", logs.some((l) => l.status === "offline" && /aliyundrive\.net/.test(l.url)), logs[0]);
storage.baseUrl = `http://127.0.0.1:${port}`;

/* 4) content 消息：点击直链 / 手动推送立即入队 */
function sendToBg(msg) {
  return new Promise((resolve) => onMessageFn(msg, {}, resolve));
}
const r1 = await sendToBg({
  type: "capture", urls: ["https://d.pcs.baidu.com/file/click.mp4?sign=3"], filename: "点击.mp4",
  pageUrl: "https://pan.baidu.com/s/abc", documentCookie: "", via: "油猴脚本"
});
check("点击直链消息推送成功", r1 && r1.ok && r1.pushed === 1 && !r1.offline, r1);
const last = received[received.length - 1];
check("点击直链带 via=油猴脚本", last?.url.includes("click.mp4") && last?.via === "油猴脚本", last);
const r2 = await sendToBg({
  type: "capture", urls: ["https://cdn.example.com/style.css"], pageUrl: "https://pan.baidu.com/s/x", documentCookie: ""
});
check("静态资源不入队", r2 && r2.pushed === 0, r2);

/* 5) hook.js：点击 a[href=直链] 与 window.open(直链) 上报 auto:true */
{
  const listeners = {};
  const posted = [];
  const win = {
    addEventListener(t, fn) { (listeners[t] ||= []).push(fn); },
    postMessage(m) { posted.push(m); },
    open() { return null; }
  };
  function XHR() {}
  XHR.prototype = { open() {}, send() {} };
  const hctx = vm.createContext({
    window: win, location: { href: "https://pan.baidu.com/s/abc" }, URL,
    XMLHttpRequest: XHR, console, setTimeout, clearTimeout
  });
  win.window = win;
  vm.runInContext(fs.readFileSync(path.join(ROOT, "rules.js"), "utf8"), hctx);
  vm.runInContext(fs.readFileSync(path.join(ROOT, "hook.js"), "utf8"), hctx);

  const href = "https://d.pcs.baidu.com/file/hook.mp4?sign=4";
  const anchor = {
    nodeType: 1, href,
    getAttribute(n) { return n === "download" ? "hook.mp4" : href; },
    closest(sel) { return sel === "a[href]" ? anchor : null; }
  };
  listeners.click[0]({ target: anchor });
  check("hook 点击直链上报 auto", posted.length === 1 && posted[0].__tf && posted[0].auto === true && posted[0].urls[0] === href, posted);
  check("hook 带出 download 文件名", posted[0]?.filename === "hook.mp4", posted[0]);
  listeners.click[0]({ target: { nodeType: 1, closest: () => null } });
  check("hook 普通点击不上报", posted.length === 1);

  win.open("https://cn-beijing-data.aliyundrive.net/x/y.zip?sig=5");
  check("hook window.open 直链上报 auto", posted.length === 2 && posted[1].auto === true && /aliyundrive\.net/.test(posted[1].urls[0]), posted[1]);
  win.open("https://example.com/page");
  check("hook window.open 普通链接不上报", posted.length === 2);
}

/* 5.5) webRequest：跳过网盘 API / 页面 / 静态资源类型，只推 CDN 文件请求 */
{
  const before = received.length;
  onRequestFns.forEach((fn) => fn({ url: "https://pan.quark.cn/api/share/info", type: "xmlhttprequest", tabId: 1, initiator: "https://pan.quark.cn/" }));
  onRequestFns.forEach((fn) => fn({ url: "https://www.alipan.com/drive/file", type: "main_frame", tabId: 1, initiator: "https://www.alipan.com/" }));
  await sleep(200);
  check("webRequest 不推网盘 API / 页面 URL", received.length === before, received.slice(before));
  onRequestFns.forEach((fn) => fn({ url: "https://dl-pc.quark.cn/file/page-req.mp4?sig=7", type: "main_frame", tabId: 1, initiator: "https://pan.quark.cn/" }));
  await waitFor(() => received.length > before);
  check("webRequest 能推 CDN 文件请求", received.length === before + 1 && received[received.length - 1].via === "页面请求", received[received.length - 1]);
}

/* 6) 规则扩展域名 */
{
  const urls = [
    "https://nj02all01.baidupcs.com/file/abc?fid=1",
    "https://cn-beijing-data.aliyundrive.net/123/file.zip",
    "https://bj29.cn-beijing.data.alicloudccp.com/123/file.zip",
    "https://cdnfhnfile.115cdn.com/abc"
  ];
  const ok = urls.every((u) => vm.runInContext(`tfIsCandidate(${JSON.stringify(u)})`, ctx));
  check("规则覆盖 baidupcs/aliyundrive.net/alicloudccp", ok, urls.map((u) => vm.runInContext(`tfIsCandidate(${JSON.stringify(u)})`, ctx)));
}

server.close();
const failed = results.filter((r) => !r.ok);
console.log(`\n共 ${results.length} 项，失败 ${failed.length} 项`);
console.log("结果：", failed.length ? "FAIL" : "PASS");
process.exit(failed.length ? 1 : 0);
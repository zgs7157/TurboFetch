/* TurboFetch 网盘提取规则表（content script 与 background 共用）。
 * 每个网盘给出：页面归属域、取 Cookie 的域、直链 URL 正则、签发接口关键词。
 * 新增网盘只需在 TF_RULES 里追加一条。
 */
"use strict";

const TF_RULES = [
  {
    id: "baidu",
    label: "百度网盘",
    pageHosts: ["pan.baidu.com", "yun.baidu.com", "eyun.baidu.com"],
    webHosts: ["pan.baidu.com", "yun.baidu.com", "eyun.baidu.com"],
    cookieDomains: [".baidu.com"],
    referer: "https://pan.baidu.com/",
    // pcs / bcebos / baidupcs CDN 上的文件直链（油猴脚本签发的直链常落在 baidupcs.com）
    dlinkPattern: /^https?:\/\/([\w-]+\.)*(pcs\.baidu\.com|baidupcs\.com|bcebos\.com)\//i,
    apiKeywords: ["sharedownload", "dlink", "/download", "pcs/file", "streaming"]
  },
  {
    id: "quark",
    label: "夸克网盘",
    pageHosts: ["quark.cn", "pan.quark.cn", "drive.quark.cn", "quark.com"],
    webHosts: ["pan.quark.cn", "drive.quark.cn", "www.quark.cn", "quark.cn"],
    cookieDomains: [".quark.cn", ".quark.com"],
    referer: "https://pan.quark.cn/",
    dlinkPattern: /^https?:\/\/([\w-]+\.)*(quark\.cn|quark\.com|uc\.cn|alicdn\.com)\//i,
    apiKeywords: ["download", "dlink", "/file/", "stream", "prepare"]
  },
  {
    id: "alipan",
    label: "阿里云盘",
    pageHosts: ["alipan.com", "www.alipan.com", "aliyundrive.com", "www.aliyundrive.com"],
    webHosts: ["www.alipan.com", "alipan.com", "www.aliyundrive.com", "aliyundrive.com", "auth.alipan.com", "passport.aliyundrive.com"],
    cookieDomains: [".alipan.com", ".aliyundrive.com"],
    referer: "https://www.alipan.com/",
    // 阿里云盘直链会落在 aliyundrive.net / alicloudccp.com 的 CDN 上
    dlinkPattern: /^https?:\/\/([\w-]+\.)*(alipan\.com|aliyundrive\.com|aliyundrive\.net|aliyuncs\.com|alicloudccp\.com|alicloudcdn\.com)\//i,
    apiKeywords: ["download", "dlink", "streams", "/file/", "preview"]
  },
  {
    id: "115",
    label: "115 网盘",
    pageHosts: ["115.com", "pan.115.com", "115cdn.com"],
    webHosts: ["115.com", "www.115.com", "pan.115.com"],
    cookieDomains: [".115.com"],
    referer: "https://115.com/",
    dlinkPattern: /^https?:\/\/([\w-]+\.)*(115\.com|115cdn\.com|115\.com)\//i,
    apiKeywords: ["download", "dlink", "/file/", "stream"]
  }
];

/* 判断 host 是否命中规则里的域名列表（后缀匹配）。 */
function tfHostMatch(host, list) {
  if (!host) return false;
  const h = host.toLowerCase();
  return list.some((d) => h === d || h.endsWith("." + d));
}

/* 根据页面 URL 找到归属规则；找不到返回 null。 */
function tfRuleForUrl(urlStr) {
  let host = "";
  try { host = new URL(urlStr).hostname; } catch (e) { return null; }
  return TF_RULES.find((r) => tfHostMatch(host, r.pageHosts)) || null;
}

/* 判断一条 URL 是不是某条规则认可的下载直链。 */
function tfMatchDlink(urlStr) {
  if (!/^https?:\/\//i.test(urlStr || "")) return null;
  return TF_RULES.find((r) => r.dlinkPattern.test(urlStr)) || null;
}

/* 是否网盘网页/接口所在的站点（不是文件 CDN）。
 * 这类 URL 虽然可能落在 dlinkPattern 的域名后缀里（如 pan.quark.cn、www.alipan.com），
 * 但它们是页面或 API，不能当直链推送；下载跳转后落到 CDN 域名才算。 */
function tfIsWebHost(urlStr) {
  let host = "";
  try { host = new URL(urlStr).hostname.toLowerCase(); } catch (e) { return false; }
  return TF_RULES.some((r) => (r.webHosts || []).some((h) => host === h.toLowerCase()));
}

/* 页面静态资源扩展名：图片 / 样式 / 脚本 / 字体 / 配置数据，一律不作为下载直链。
 * 注意这里只排除静态资源，不做下载扩展名白名单——网盘签发接口返回的 dlink
 * 往往不带扩展名（如 /file/download?sign=...），不能误杀。
 * 安装包与成品文件（exe / apk / msi / dmg / zip / mp4 / 文档等）属于下载内容，
 * 绝不能放进上面的排除表。
 */
const TF_STATIC_EXT = new Set([
  "png", "jpg", "jpeg", "gif", "svg", "ico", "webp", "bmp", "tiff", "tif", "avif",
  "css", "less", "scss", "js", "mjs", "jsx", "ts", "tsx", "map",
  "woff", "woff2", "ttf", "eot", "otf",
  "json", "jsonp", "xml"
]);

/* 取 URL 路径末段的扩展名（小写，无则空串）。 */
function tfUrlExt(urlStr) {
  try {
    const u = new URL(urlStr);
    const last = decodeURIComponent(u.pathname.split("/").filter(Boolean).pop() || "");
    const dot = last.lastIndexOf(".");
    return dot < 0 ? "" : last.slice(dot + 1).toLowerCase();
  } catch (e) { return ""; }
}

/* 是否页面静态资源（应排除，不进下载队列）。 */
function tfIsStaticAsset(urlStr) {
  return TF_STATIC_EXT.has(tfUrlExt(urlStr));
}

/* 综合判断：命中网盘直链规则且不是静态资源，才算可推送的下载候选。 */
function tfIsCandidate(urlStr) {
  return tfMatchDlink(urlStr) !== null && !tfIsStaticAsset(urlStr);
}

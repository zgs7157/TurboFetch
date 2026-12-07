"""TurboFetch 下载引擎

设计要点（为了把速度压到链路极限）：
1. 探测阶段用 Range: bytes=0-0 拿到真实总大小，并确认服务器是否支持分段（206）。
2. 支持分段时，把文件切成约 (连接数 * 6) 个块，多个连接并发"抢块"：
   先下完自己的块就立刻抢下一块，避免某个连接早早空转。
3. 每个连接复用同一条 TCP/TLS 连接连续请求多个块，把握手开销摊薄到可忽略。
4. 数据按 1MB 大块直接写进预分配的 .part 文件（各自独立 fd，无全局锁竞争），
   seek 到块的起始偏移后顺序写，避免随机写碎片。
5. 关闭压缩（Accept-Encoding: identity），避免无谓的 CPU 解压；
   调大 socket 接收缓冲并开 TCP_NODELAY。
6. 断点续传：块级进度写进 .part.json，暂停/断线后从缺口继续。
7. 完整性：结束前校验本地字节数 == 远端总大小，才 os.replace 成正式文件。
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shlex
import socket
import ssl
import threading
import time
import urllib.parse

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BLOCK = 1024 * 1024            # 单次读取/写入块大小
MIN_CHUNK = 1 * 1024 * 1024    # 最小分块
MAX_CHUNK = 16 * 1024 * 1024   # 最大分块
CHUNK_STEP = 256 * 1024        # 分块大小对齐

REDIRECTS = (301, 302, 303, 307, 308)
# Windows 上 os.open 默认文本模式，会把二进制里的 0x0A 转成 CRLF 导致数据错乱
O_BINARY = getattr(os, "O_BINARY", 0)


class DownloadError(Exception):
    pass


class _NoRange(Exception):
    pass


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def fmt_size(n: float) -> str:
    if not n:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024.0
        i += 1
    if i == 0:
        return f"{int(n)} B"
    return f"{n:.2f} {units[i]}"


def fmt_speed(n: float) -> str:
    return fmt_size(n) + "/s"


def fmt_eta(sec: float) -> str:
    if sec is None or sec < 0 or sec == float("inf"):
        return "--:--"
    sec = int(sec)
    if sec >= 3600:
        return "%d:%02d:%02d" % (sec // 3600, (sec % 3600) // 60, sec % 60)
    return "%02d:%02d" % (sec // 60, sec % 60)


def _split_url(url: str):
    u = urllib.parse.urlsplit(url.strip())
    if u.scheme not in ("http", "https"):
        raise DownloadError("只支持 http / https 直链")
    if not u.hostname:
        raise DownloadError("链接缺少主机名")
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    return u.scheme, u.hostname, u.port, path


def _connect(scheme: str, host: str, port, timeout: float):
    if scheme == "https":
        ctx = ssl.create_default_context()
        try:
            ctx.set_alpn_protocols(["http/1.1"])
        except Exception:
            pass
        conn = http.client.HTTPSConnection(host, port or 443, timeout=timeout, context=ctx)
    else:
        conn = http.client.HTTPConnection(host, port or 80, timeout=timeout)
    conn.connect()
    sock = conn.sock
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        try:
            # 大接收缓冲，减少窗口受限导致的往返等待
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
        except OSError:
            pass
    return conn


def _request(url: str, headers: dict, timeout: float = 20):
    """发请求并手动跟随跳转，返回 (conn, resp, final_url)。"""
    for _ in range(8):
        scheme, host, port, path = _split_url(url)
        conn = _connect(scheme, host, port, timeout)
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise
        if resp.status in REDIRECTS:
            loc = resp.getheader("Location")
            resp.read()
            conn.close()
            if not loc:
                raise DownloadError("服务器返回空跳转")
            url = urllib.parse.urljoin(url, loc)
            continue
        return conn, resp, url
    raise DownloadError("跳转次数过多")


def _safe_filename(name: str) -> str:
    name = urllib.parse.unquote(name or "").strip().strip('"')
    name = re.sub(r'[\x00-\x1f]', "", name)
    for ch in '\\/:*?<>|':
        name = name.replace(ch, "_")
    name = name.strip(" .")
    if name in ("", ".", ".."):
        name = "download.bin"
    if len(name) > 180:
        base, ext = os.path.splitext(name)
        name = base[:180 - len(ext)] + ext
    return name


def _name_from_cd(cd: str) -> str:
    if not cd:
        return ""
    m = re.search(r"filename\*\s*=\s*([^;]+)", cd, re.I)
    if m:
        raw = m.group(1).strip().strip('"')
        try:
            if "''" in raw:
                charset, _, value = raw.partition("''")
                return urllib.parse.unquote(value, encoding=charset or "utf-8")
            return urllib.parse.unquote(raw)
        except Exception:
            return urllib.parse.unquote(raw)
    m = re.search(r'filename\s*=\s*"((?:[^"\\]|\\.)*)"', cd, re.I)
    if m:
        return m.group(1)
    m = re.search(r"filename\s*=\s*([^;]+)", cd, re.I)
    if m:
        return m.group(1).strip().strip('"')
    return ""


def _name_from_url(url: str) -> str:
    path = urllib.parse.urlsplit(url).path
    base = os.path.basename(path.rstrip("/"))
    return _safe_filename(base) if base else ""


# --------------------------------------------------------------------------
# 请求头：Cookie / Referer / User-Agent / 任意自定义
# --------------------------------------------------------------------------

# 这些域名的直链是防盗链的，不带 Referer 基本必 403，所以自动补一个合理值
REFERER_HOSTS = {
    "pan.baidu.com": "https://pan.baidu.com/",
    "yun.baidu.com": "https://pan.baidu.com/",
    "eyun.baidu.com": "https://eyun.baidu.com/",
    "pcs.baidu.com": "https://pan.baidu.com/",
    "d.pcs.baidu.com": "https://pan.baidu.com/",
    "bj.bcebos.com": "https://pan.baidu.com/",
    "aliyundrive.com": "https://www.aliyundrive.com/",
    "alipan.com": "https://www.alipan.com/",
    "115.com": "https://115.com/",
    "115cdn.com": "https://115.com/",
    "cloud.189.cn": "https://cloud.189.cn/",
}

# 百度网盘 >50MB 的直链只认这个 UA，用浏览器 UA 一律 403。百度网页在“复制链接”时的
# 原话：直接访问超过 50MB 文件的直链会导致服务器返回 403 错误，请修改用户代理(UA)为 pan.baidu.com
BD_UA_HOSTS = {
    "pan.baidu.com", "yun.baidu.com", "eyun.baidu.com",
    "pcs.baidu.com", "d.pcs.baidu.com", "bj.bcebos.com",
}
BD_UA = "pan.baidu.com"


def _is_bd_dlink_host(host: str) -> bool:
    """判断是不是百度网盘直链域名（含 pcs / bcebos 的 CDN 子域）。"""
    if not host:
        return False
    host = host.lower()
    return (host in BD_UA_HOSTS
            or host.endswith(".pcs.baidu.com")
            or host.endswith(".bcebos.com"))

# 这几个头由下载器自己接管，用户给了也不能覆盖（否则容易把 Range 弄坏）
_HDR_SKIP = {
    "range", "if-range", "accept-encoding", "content-length", "host",
    "connection", "proxy-connection", "te", "upgrade", "transfer-encoding",
}


def parse_header_lines(text: str) -> dict:
    """把「每行一个 Key: Value」的文本解析成 dict；忽略空行与 # 注释。"""
    out = {}
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("//"):
            continue
        if ":" not in s:
            continue
        k, _, v = s.partition(":")
        k, v = k.strip().rstrip(":"), v.strip()
        if not k or not v:
            continue
        if k.lower() in _HDR_SKIP:
            continue
        out[k] = v
    return out


def parse_curl(text: str):
    """解析浏览器「Copy as cURL」文本，返回 (url, headers)；不像 cURL 就返回 (None, {})。"""
    s = (text or "").strip()
    if not s.lower().startswith("curl"):
        return None, {}
    # Windows 的 cURL 复制经常带 ^ 续行和反斜杠续行，先抹平
    s = s.replace("\\\r\n", " ").replace("\\\n", " ").replace("^\r\n", " ").replace("^\n", " ")
    try:
        toks = shlex.split(s, posix=True)
    except ValueError:
        toks = s.split()

    url = None
    headers = {}
    i = 1
    while i < len(toks):
        t = toks[i]
        low = t.lower()
        if low in ("-h", "--header") and i + 1 < len(toks):
            h = toks[i + 1]
            if ":" in h:
                k, _, v = h.partition(":")
                k, v = k.strip(), v.strip()
                if k and v and k.lower() not in _HDR_SKIP:
                    headers[k] = v
            i += 2
        elif low in ("-b", "--cookie") and i + 1 < len(toks):
            headers["Cookie"] = toks[i + 1]
            i += 2
        elif low in ("-e", "--referer") and i + 1 < len(toks):
            headers["Referer"] = toks[i + 1]
            i += 2
        elif low in ("-a", "--user-agent") and i + 1 < len(toks):
            headers["User-Agent"] = toks[i + 1]
            i += 2
        elif low in ("--compressed", "-l", "--location", "-s", "--silent", "-k", "--insecure"):
            i += 1
        elif t.startswith("-"):
            i += 2 if not t.startswith("--") and len(t) == 2 else 1
        elif url is None and ("://" in t):
            url = t
            i += 1
        else:
            i += 1
    return url, headers


def build_headers(url: str, extra: dict | None = None, range_hdr: str = "") -> dict:
    """默认头 + 自动 Referer + 自动百度 UA + 用户自定义头，Range 永远由调用方最后决定。"""
    hdr = {
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
    }
    host = ""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:
        host = ""

    extra = dict(extra or {})

    # 用户给的头（不分大小写）覆盖默认值，且不会出现同名头发两遍
    for k, v in extra.items():
        for old in [x for x in hdr if x.lower() == k.lower()]:
            hdr.pop(old, None)
        hdr[k] = v

    # 百度网盘的大文件直链只认 pan.baidu.com 这一个 UA。
    # 浏览器 Copy as cURL 里会带 Chrome 的 UA，如果“尊重用户”就会继续 403，
    # 所以这里只有用户明确写了 pan.baidu.com / netdisk 时才保留，其余一律强制替换。
    if _is_bd_dlink_host(host):
        ua = next((v for k, v in extra.items() if k.lower() == "user-agent"), None)
        low_ua = (ua or "").strip().lower()
        if not (low_ua.startswith("pan.baidu.com") or "netdisk" in low_ua):
            for old in [x for x in hdr if x.lower() == "user-agent"]:
                hdr.pop(old, None)
            hdr["User-Agent"] = BD_UA

    # 防盗链站点自动补 Referer（用户没指定时才补）
    ref = REFERER_HOSTS.get(host)
    if ref is None and _is_bd_dlink_host(host):
        ref = "https://pan.baidu.com/"
    if ref and not any(k.lower() == "referer" for k in extra):
        for old in [x for x in hdr if x.lower() == "referer"]:
            hdr.pop(old, None)
        hdr["Referer"] = ref

    for old in [x for x in hdr if x.lower() == "range"]:
        hdr.pop(old, None)
    if range_hdr:
        hdr["Range"] = range_hdr
    return hdr


# --------------------------------------------------------------------------
# 探测
# --------------------------------------------------------------------------

class Info:
    __slots__ = ("url", "final_url", "total", "range_ok", "filename", "content_type")

    def __init__(self):
        self.url = ""
        self.final_url = ""
        self.total = 0
        self.range_ok = False
        self.filename = ""
        self.content_type = ""

    def __repr__(self):
        return f"<Info total={self.total} range={self.range_ok} name={self.filename}>"


def _probe_once(url: str, timeout: float, extra: dict | None = None) -> Info:
    hdr = build_headers(url, extra, "bytes=0-0")
    conn, resp, final = _request(url, hdr, timeout)
    info = Info()
    info.url = url
    info.final_url = final
    info.content_type = resp.getheader("Content-Type") or ""

    name = _name_from_cd(resp.getheader("Content-Disposition") or "")
    if not name:
        name = _name_from_url(final)
    if not name and info.content_type:
        ext = {
            "application/zip": ".zip",
            "application/x-msdownload": ".exe",
            "video/mp4": ".mp4",
            "audio/mpeg": ".mp3",
            "image/jpeg": ".jpg",
            "image/png": ".png",
        }.get(info.content_type.split(";")[0].strip())
        name = "download" + (ext or ".bin")
    info.filename = _safe_filename(name or "download.bin")

    if resp.status == 206:
        cr = resp.getheader("Content-Range") or ""
        m = re.search(r"/\s*(\d+)", cr)
        if m:
            info.total = int(m.group(1))
            info.range_ok = info.total > 0
    elif resp.status == 200:
        cl = (resp.getheader("Content-Length") or "").strip()
        if cl.isdigit():
            info.total = int(cl)
        ar = (resp.getheader("Accept-Ranges") or "").lower()
        if ar == "bytes" and info.total:
            # 少数服务器对 0-0 请求回 200，但确实支持 Range，再验证一次
            resp.close()
            conn.close()
            probe_hdr = dict(hdr)
            probe_hdr["Range"] = "bytes=100-120"
            c2, r2, f2 = _request(url, probe_hdr, timeout)
            try:
                if r2.status == 206:
                    cr = r2.getheader("Content-Range") or ""
                    m = re.search(r"/\s*(\d+)", cr)
                    if m:
                        info.total = int(m.group(1))
                        info.range_ok = info.total > 0
                        info.final_url = f2
            finally:
                r2.close()
                c2.close()
            return info
    elif resp.status in (401, 403):
        host = ""
        try:
            host = (urllib.parse.urlsplit(url).hostname or "").lower()
        except Exception:
            host = ""
        if _is_bd_dlink_host(host):
            raise DownloadError(
                f"服务器拒绝访问（HTTP {resp.status}）：百度网盘直链除了 Cookie，还要求 "
                f"User-Agent 为 pan.baidu.com（本版已自动带上）。剩下的可能：链接已过期"
                "（expires/sign 通常几分钟就废，重新复制一条最新的）、或 Cookie 不属于当前登录账号")
        if extra and any(k.lower() == "cookie" for k in extra):
            raise DownloadError(
                f"服务器拒绝访问（HTTP {resp.status}）：Cookie 已带上但仍被拒。"
                "这类直链通常几分钟就失效，请重新复制一条最新的链接")
        raise DownloadError(f"服务器拒绝访问（HTTP {resp.status}），可能需要登录或防盗链"
                            "（在“请求头”里填 Cookie / Referer 再试）")
    elif resp.status == 404:
        raise DownloadError("链接不存在（HTTP 404）")
    elif resp.status >= 400:
        raise DownloadError(f"服务器返回 HTTP {resp.status}")

    resp.close()
    conn.close()
    return info


def probe(url: str, timeout: float = 15, retries: int = 2, headers: dict | None = None) -> Info:
    last = None
    for i in range(retries + 1):
        try:
            return _probe_once(url, timeout, headers)
        except DownloadError:
            raise
        except Exception as e:  # 网络抖动重试
            last = e
            if i < retries:
                time.sleep(0.8 * (i + 1))
    raise DownloadError(f"探测失败：{last}")


# --------------------------------------------------------------------------
# 下载器
# --------------------------------------------------------------------------

class Downloader:
    """单文件下载器。run() 阻塞执行；pause()/cancel() 可从其它线程调用。"""

    def __init__(self, url: str, dest_dir: str, connections: int = 0,
                 chunk_size: int = 0, sink=None, headers: dict | None = None):
        self.url = url.strip()
        self.dest_dir = dest_dir
        self.headers = dict(headers or {})  # 自定义请求头（Cookie / Referer / UA…）
        self.connections = connections      # 0 = 自动
        self.chunk_size = chunk_size
        self.sink = sink                     # callable(level, text)

        self.info = None
        self.total = 0
        self.done = 0
        self.speed = 0.0
        self.filename = ""
        self.dest_path = ""
        self.part_path = ""
        self.meta_path = ""
        self.status = "idle"      # idle/probing/running/paused/done/error
        self.message = ""
        self.active_conns = 0

        self._cancel = threading.Event()
        self._pause = threading.Event()
        self._lock = threading.Lock()
        self._acc = 0
        self._t_last = time.time()
        self._chunks = []
        self._cursor = 0
        self._workers = []
        self._meta_stop = threading.Event()
        self._range_failed = False

    # ---------------- 对外控制 ----------------
    def pause(self):
        if self.status == "running":
            self._pause.set()

    def cancel(self):
        self._cancel.set()
        self._pause.set()

    def log(self, text: str):
        if self.sink:
            try:
                self.sink("log", text)
            except Exception:
                pass

    # ---------------- 内部计数 ----------------
    def _add(self, n: int, ch=None):
        with self._lock:
            self.done += n
            if ch is not None:
                ch["d"] += n
            self._acc += n
            now = time.time()
            dt = now - self._t_last
            if dt >= 0.4:
                inst = self._acc / dt
                self.speed = inst if self.speed <= 0 else (self.speed * 0.6 + inst * 0.4)
                self._acc = 0
                self._t_last = now

    def _next_chunk(self):
        with self._lock:
            while self._cursor < len(self._chunks):
                ch = self._chunks[self._cursor]
                self._cursor += 1
                if ch["d"] < (ch["e"] - ch["s"] + 1):
                    return ch
            return None

    # ---------------- 分块规划 ----------------
    def _auto_conns(self, total: int) -> int:
        """起跑连接数：够用就好，别一上来就把服务器打毛。"""
        mb = total / (1024 * 1024)
        if mb >= 100:
            return 10
        if mb >= 10:
            return 8
        if mb >= 2:
            return 4
        return 2

    def _auto_max(self, total: int) -> int:
        """自适应上限：实测单连接被限速时会一路爬到这里。"""
        mb = total / (1024 * 1024)
        if mb >= 100:
            return 32
        if mb >= 10:
            return 24
        if mb >= 2:
            return 12
        return 6

    def _plan(self, total: int, workers: int):
        target = max(1, workers * 4)
        chunk = max(2 * 1024 * 1024, min(MAX_CHUNK, total // target))
        chunk = max(CHUNK_STEP, (chunk // CHUNK_STEP) * CHUNK_STEP)
        chunk = min(chunk, total)
        chunks = []
        s = 0
        while s < total:
            e = min(total, s + chunk) - 1
            chunks.append({"s": s, "e": e, "d": 0})
            s = e + 1
        return chunks

    def _resolve_max(self) -> int:
        if self.connections and self.connections > 0:
            return max(1, min(64, int(self.connections)))
        return self._auto_max(self.total)

    # ---------------- 断点续传元数据 ----------------
    def _meta_matches(self) -> bool:
        if not self.info or not self.info.range_ok:
            return False
        try:
            with open(self.meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            return False
        if not self.info:
            return False
        return (
            meta.get("url") == self.url
            and int(meta.get("total", -1)) == int(self.total)
            and os.path.exists(self.part_path)
            and os.path.getsize(self.part_path) == self.total
        )

    def _load_meta(self):
        with open(self.meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        self.filename = meta.get("filename") or self.filename
        self.dest_path = os.path.join(self.dest_dir, self.filename)
        chunks = []
        for c in meta.get("chunks", []):
            s, e, d = int(c["s"]), int(c["e"]), int(c.get("d", 0))
            if d > (e - s + 1):
                d = e - s + 1
            chunks.append({"s": s, "e": e, "d": d})
        self.done = sum(c["d"] for c in chunks)
        return chunks

    def _save_meta(self):
        if not self.part_path or not self.total:
            return
        try:
            with self._lock:
                chunks = [dict(c) for c in self._chunks]
                done = self.done
            data = {
                "url": self.url,
                "total": self.total,
                "filename": self.filename,
                "done": done,
                "chunks": chunks,
                "ts": time.time(),
            }
            tmp = self.meta_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.meta_path)
        except Exception:
            pass

    def _meta_loop(self):
        while not self._meta_stop.wait(1.5):
            self._save_meta()

    # ---------------- 主流程 ----------------
    def run(self):
        try:
            self._run()
        except DownloadError as e:
            self.status = "error"
            self.message = str(e)
            self.log(f"[错误] {e}")
        except Exception as e:
            self.status = "error"
            self.message = f"{type(e).__name__}: {e}"
            self.log(f"[错误] {type(e).__name__}: {e}")
        finally:
            self._meta_stop.set()
            self.active_conns = 0

    def _part_is_old_resume(self, cand: str) -> bool:
        """判断 cand 旁的 .part 是不是本程序上次退出留下的旧断点（可续传）。

        双开同链接时，另一进程正在写的分片 mtime 很新、且 meta 可能还没落下；
        这种情况不能沿用，必须避让改名，避免两个进程写同一个 .part。
        """
        part = cand + ".part"
        meta = part + ".json"
        if not os.path.exists(part):
            return False
        try:
            with open(meta, "r", encoding="utf-8") as f:
                m = json.load(f)
        except Exception:
            return False  # 无 meta：视为他者占用或损坏残留，不复用
        if m.get("url") != self.url:
            return False
        if self.total and int(m.get("total", -1)) != int(self.total):
            return False
        try:
            age = time.time() - os.path.getmtime(part)
        except OSError:
            return False
        return age > 30  # 30 秒内被写过，认为有进程正在下载，避让

    def _unique_path(self, name: str) -> str:
        """同名文件避让：成品完整则复用跳过；旧断点沿用；其余在主名后加 (1)(2)。"""
        base, ext = os.path.splitext(name)
        cand = os.path.join(self.dest_dir, name)
        for i in range(1, 60):
            if os.path.exists(cand):
                # 已有成品：大小一致才幂等跳过复用，不同文件不覆盖
                try:
                    if self.total and os.path.getsize(cand) == self.total:
                        return cand
                except OSError:
                    pass
            elif not os.path.exists(cand + ".part"):
                return cand
            elif self._part_is_old_resume(cand):
                return cand
            # 成品被占 / 他者活跃分片占用：换下一个序号
            cand = os.path.join(self.dest_dir, f"{base} ({i}){ext}")
        raise DownloadError("同名文件过多，请清理目录后重试")

    def _run(self):
        os.makedirs(self.dest_dir, exist_ok=True)
        self.status = "probing"
        self.log("正在探测链接…")
        if self.info is None:
            self.info = probe(self.url, headers=self.headers)
        self.total = self.info.total
        self.filename = self.info.filename
        self.dest_path = self._unique_path(self.filename)
        self.filename = os.path.basename(self.dest_path)
        self.part_path = self.dest_path + ".part"
        self.meta_path = self.part_path + ".json"

        if not self.total:
            raise DownloadError("无法获取文件大小（服务器未返回 Content-Length）")

        self._nconn_max = self._resolve_max()

        if os.path.exists(self.dest_path):
            sz = os.path.getsize(self.dest_path)
            if sz == self.total:
                self.done = self.total
                self.status = "done"
                self.message = "文件已存在且完整，跳过"
                self.log(f"已是完整文件（{fmt_size(sz)}），跳过下载")
                return

        # 断点续传 or 全新下载
        resumed = False
        if self._meta_matches():
            self._chunks = self._load_meta()
            self.done = sum(c["d"] for c in self._chunks)
            resumed = self.done > 0
            self.log(f"发现断点：已完成 {fmt_size(self.done)}，继续传输")
        else:
            self._chunks = self._plan(self.total, self._nconn_max)
            if os.path.exists(self.part_path):
                try:
                    os.remove(self.part_path)
                except OSError:
                    pass

        if not resumed:
            # 预分配文件，避免边下边扩容带来的碎片与元数据开销
            with open(self.part_path, "wb") as f:
                f.truncate(self.total)

        self._cursor = 0
        self.done = sum(c["d"] for c in self._chunks)
        self._acc = 0
        self._t_last = time.time()
        self.speed = 0.0

        self._meta_stop.clear()
        threading.Thread(target=self._meta_loop, daemon=True).start()
        self.status = "running"

        if self.info.range_ok:
            nconn = self._resolve_conns()
            if not hasattr(self, "_nconn_max") or not self._nconn_max:
                self._nconn_max = nconn
            self.log(f"开始下载：{fmt_size(self.total)}，{nconn} 条连接起跑（上限 {self._nconn_max}）")
            self._run_parallel(nconn)
            if self._range_failed and not self._cancel.is_set():
                # 服务器拒绝分段：整块重写为单连接模式
                self._range_failed = False
                self._pause.clear()
                for c in self._chunks:
                    c["d"] = 0
                self.done = 0
                try:
                    os.remove(self.part_path)
                except OSError:
                    pass
                with open(self.part_path, "wb") as f:
                    f.truncate(self.total)
                self.log("已切换为单连接模式重新下载")
                self._run_single()
        else:
            self.log("服务器不支持分段，使用单连接下载")
            self._run_single()

        if self._cancel.is_set():
            self.status = "cancelled"
            self._save_meta()
            return
        if self._pause.is_set():
            self.status = "paused"
            self.message = "已暂停，可继续"
            self._save_meta()
            self.log(f"[暂停] 已完成 {fmt_size(self.done)} / {fmt_size(self.total)}，进度已保留")
            return

        # 完整性校验：预分配文件长度恒等于总大小，必须按块的完成量核对
        missing = self.total - sum(c["d"] for c in self._chunks)
        if self.info.range_ok and missing > 0:
            raise DownloadError(f"有 {fmt_size(missing)} 数据未下完（断点已保留，可继续下载）")
        size = os.path.getsize(self.part_path) if os.path.exists(self.part_path) else 0
        if size != self.total:
            raise DownloadError(f"下载中断：本地 {size} 字节 ≠ 远端 {self.total} 字节（断点已保留）")
        os.replace(self.part_path, self.dest_path)
        try:
            os.remove(self.meta_path)
        except OSError:
            pass
        self.done = self.total
        self.status = "done"
        self.message = self.dest_path
        self.log(f"[完成] {self.filename}  {fmt_size(self.total)}")

    def _resolve_conns(self) -> int:
        if self.connections and self.connections > 0:
            return max(1, min(64, int(self.connections)))
        return self._auto_conns(self.total)

    # ---------------- 单连接 ----------------
    def _run_single(self):
        hdr = build_headers(self.info.final_url or self.url, self.headers)
        conn, resp, final = _request(self.info.final_url, hdr, 25)
        try:
            if resp.status >= 400:
                raise DownloadError(f"HTTP {resp.status}")
            scheme, host, port, path = _split_url(final)
            fd = os.open(self.part_path, os.O_RDWR | O_BINARY)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                self.done = 0
                while True:
                    if self._cancel.is_set() or self._pause.is_set():
                        break
                    data = resp.read(BLOCK)
                    if not data:
                        break
                    off = 0
                    while off < len(data):
                        off += os.write(fd, data[off:])
                    self._add(len(data))
                try:
                    os.fsync(fd)
                except OSError:
                    pass
            finally:
                os.close(fd)
            if not (self._cancel.is_set() or self._pause.is_set()) and self.total:
                if os.path.getsize(self.part_path) != self.total:
                    raise DownloadError("下载中断，断点已保留")
        finally:
            try:
                resp.close()
                conn.close()
            except Exception:
                pass

    # ---------------- 多连接抢块 ----------------
    def _run_parallel(self, nconn: int):
        self._pause.clear()
        self._active_lock = threading.Lock()
        self._workers = []
        maxc = max(nconn, int(getattr(self, "_nconn_max", nconn)))

        def spawn(i):
            t = threading.Thread(target=self._worker, args=(i,), daemon=True)
            t.start()
            self._workers.append(t)

        for i in range(min(nconn, len(self._chunks))):
            spawn(i)

        t0 = time.time()
        # 自适应爬坡：单连接速度被服务器掐住时，逐批加连接直到吃满带宽或到上限
        while True:
            if self._cancel.is_set() or self._pause.is_set():
                break
            time.sleep(0.8)
            alive = sum(1 for t in self._workers if t.is_alive())
            if alive == 0:
                break
            remaining = self.total - self.done
            if (len(self._workers) < maxc and remaining > 24 * 1024 * 1024
                    and time.time() - t0 > 2.5 and self.speed > 0):
                per = self.speed / max(1, self.active_conns)
                if per < 2.0 * 1024 * 1024:
                    for _ in range(min(4, maxc - len(self._workers))):
                        spawn(len(self._workers))
        for t in list(self._workers):
            t.join()

    def _worker(self, wid: int):
        conn = None
        resp = None
        fd = -1
        scheme = host = None
        port = None
        path = None
        with self._active_lock:
            self.active_conns += 1
        try:
            fd = os.open(self.part_path, os.O_RDWR | O_BINARY)
            while True:
                if self._cancel.is_set() or self._pause.is_set():
                    break
                ch = self._next_chunk()
                if ch is None:
                    break
                size = ch["e"] - ch["s"] + 1
                attempt = 0
                while ch["d"] < size:
                    if self._cancel.is_set() or self._pause.is_set():
                        break
                    start = ch["s"] + ch["d"]
                    try:
                        if conn is None:
                            scheme, host, port, path = _split_url(self.info.final_url)
                            conn = _connect(scheme, host, port, 20)
                        hdr = build_headers(self.info.final_url, self.headers,
                                            f"bytes={start}-{ch['e']}")
                        if not hdr.get("Referer"):
                            hdr["Referer"] = self.info.final_url
                        conn.request("GET", path, headers=hdr)
                        resp = conn.getresponse()
                        if resp.status == 200:
                            raise _NoRange()
                        if resp.status == 416:
                            raise DownloadError("服务器拒绝该分段（HTTP 416）")
                        if resp.status != 206:
                            raise DownloadError(f"分段请求失败 HTTP {resp.status}")
                        os.lseek(fd, start, os.SEEK_SET)
                        remaining = ch["e"] - start + 1
                        while remaining > 0:
                            if self._cancel.is_set() or self._pause.is_set():
                                break
                            data = resp.read(min(BLOCK, remaining))
                            if not data:
                                raise ConnectionError("连接提前关闭")
                            off = 0
                            while off < len(data):
                                off += os.write(fd, data[off:])
                            remaining -= len(data)
                            self._add(len(data), ch)
                        if remaining > 0:
                            raise ConnectionError("分段未读完")
                        resp = None
                    except _NoRange:
                        self.log("[提示] 服务器中途不支持分段，切换为单连接模式")
                        self._range_failed = True
                        self._pause.set()
                        break
                    except DownloadError as e:
                        self.log(f"[连接{wid}] {e}")
                        try:
                            if resp is not None:
                                resp.close()
                        except Exception:
                            pass
                        try:
                            if conn is not None:
                                conn.close()
                        except Exception:
                            pass
                        conn = None
                        resp = None
                        break
                    except (OSError, http.client.HTTPException) as e:
                        if self._cancel.is_set() or self._pause.is_set():
                            break
                        attempt += 1
                        try:
                            if resp is not None:
                                resp.close()
                        except Exception:
                            pass
                        try:
                            if conn is not None:
                                conn.close()
                        except Exception:
                            pass
                        conn = None
                        resp = None
                        if attempt >= 4:
                            self.log(f"[连接{wid}] 分段重试 4 次仍失败：{e}")
                            break
                        time.sleep(0.5 * attempt)
                        continue
                # 该块若彻底失败会留下缺口，收尾时按块完成量统一核对
        finally:
            try:
                if resp is not None:
                    resp.close()
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            try:
                if fd >= 0:
                    os.fsync(fd)
                    os.close(fd)
            except Exception:
                pass
            with self._active_lock:
                self.active_conns -= 1


# --------------------------------------------------------------------------
# 链接类型识别（界面层据此决定走 HTTP 引擎、BT 引擎，还是交给网盘客户端）
# --------------------------------------------------------------------------

# 这些是"网盘分享页"，网页端不签发直链，只能调起客户端，不能当直链下
NETDISK_HOSTS = (
    "pan.baidu.com", "yun.baidu.com", "eyun.baidu.com",
    "aliyundrive.com", "alipan.com",
    "115.com", "115cdn.com",
    "cloud.189.cn",
    "share.weiyun.com",
    "cowtransfer.com",
    "lanzou",          # 蓝奏云子域名很多，用前缀匹配
)

# 这些是"客户端协议"，只能交给系统里注册过的客户端处理
CLIENT_SCHEMES = ("baiduyunguanjia:", "pan://", "xunlei:", "thunderbolt:")


def decode_thunder(link: str) -> str:
    """迅雷私有链接 thunder://BASE64(AA<真实URL>ZZ) 还原成真实 URL。

    解不开/不是这个格式就抛 DownloadError，让上层提示，而不是静默失败。
    """
    import base64
    body = link.strip()[len("thunder://"):].strip()
    if not body:
        raise DownloadError("迅雷链接为空")
    pad = "=" * (-len(body) % 4)
    try:
        raw = base64.b64decode(body + pad).decode("utf-8", "ignore")
    except Exception as e:
        raise DownloadError(f"迅雷链接解码失败：{e}")
    if raw.startswith("AA") and raw.endswith("ZZ"):
        return raw[2:-2]
    raise DownloadError("迅雷链接格式不正确（应以 AA 开头、ZZ 结尾）")


def classify_link(raw: str) -> tuple[str, str]:
    """返回 (kind, value)。

    kind:
      http      —— 普通 http/https 直链，走自研多连接引擎
      bt        —— 磁力链接或本地 .torrent 文件，走 libtorrent
      netdisk   —— 网盘分享页，网页端无直链，交给客户端/浏览器
      client    —— 网盘/迅雷客户端协议，交给系统协议处理器
      bad       —— 明确不支持的格式（ed2k、mms 等），返回原因
    """
    s = (raw or "").strip().strip('"').strip("'")
    low = s.lower()

    if not s:
        return "bad", "空链接"

    if low.startswith("thunder://"):
        try:
            return "http", decode_thunder(s)
        except DownloadError as e:
            return "bad", str(e)

    if low.startswith("magnet:"):
        return ("bt", s) if "xt=urn:btih:" in low or "xt=urn:btmh:" in low else ("bad", "磁力链接缺少 info-hash")

    if low.endswith(".torrent") and os.path.exists(s):
        return "bt", os.path.abspath(s)

    if low.startswith("http://") or low.startswith("https://"):
        host = urllib.parse.urlsplit(s).hostname or ""
        host = host.lower()
        if any(host == h or host.endswith("." + h) or host.startswith(h) for h in NETDISK_HOSTS):
            return "netdisk", s
        return "http", s

    if low.startswith(CLIENT_SCHEMES):
        return "client", s

    if low.startswith("ed2k://"):
        return "bad", "eD2k 电驴链接暂不支持（libtorrent 不处理 ed2k 协议）"
    if low.startswith(("ftp://", "sftp://")):
        return "bad", "FTP/SFTP 暂不支持，请用 http/https 直链或磁力"

    return "bad", "无法识别的链接格式"

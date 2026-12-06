# -*- coding: utf-8 -*-
"""验证「自定义请求头」：模拟一个只认 Cookie + Referer 的防盗链服务器。

无头 → 403（和百度网盘 dlink 表现一致）；带上正确的 Cookie/Referer → 正常分段下载。
退出码 0 = 全部通过。
"""
import hashlib
import http.server
import os
import shutil
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "..", "src"))

from engine import Downloader, parse_curl, parse_header_lines  # noqa: E402

SIZE = 8 * 1024 * 1024
PORT = 51907
NEED_COOKIE = "BDUSS=abc123def456"
NEED_REFERER = "https://pan.baidu.com/"

TMP = tempfile.mkdtemp(prefix="tf_hdr_")
SRC = os.path.join(TMP, "src.bin")
DST = os.path.join(TMP, "dst")


class Gate(http.server.BaseHTTPRequestHandler):
    # 用 1.0，每个请求一条连接，避免 keep-alive 读到客户端关闭时的报错噪音
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def do_GET(self):
        cookie = self.headers.get("Cookie") or ""
        referer = self.headers.get("Referer") or ""
        if NEED_COOKIE not in cookie or NEED_REFERER not in referer:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        rng = self.headers.get("Range")
        start, end = 0, SIZE - 1
        if rng and rng.startswith("bytes="):
            a, _, b = rng.split("=", 1)[1].partition("-")
            start = int(a) if a else 0
            end = min(int(b) if b else SIZE - 1, SIZE - 1)
        body_len = end - start + 1

        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(body_len))
        self.send_header("Accept-Ranges", "bytes")
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{SIZE}")
        self.send_header("Content-Disposition", 'attachment; filename="gate.bin"')
        self.end_headers()

        left = body_len
        with open(SRC, "rb") as f:
            f.seek(start)
            while left > 0:
                chunk = f.read(min(256 * 1024, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (ConnectionError, OSError):
                    return
                left -= len(chunk)


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main():
    os.makedirs(DST, exist_ok=True)
    with open(SRC, "wb") as f:
        f.write(os.urandom(SIZE))

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Gate)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{PORT}/gate.bin"
    ok = True

    # 1) 不带请求头 → 必须 403 失败
    d1 = Downloader(url, DST, headers=None, sink=lambda l, t: None)
    d1.run()
    print(f"[1] 无请求头      status={d1.status} msg={d1.message}")
    if d1.status != "error" or "403" not in d1.message:
        print("    期望被 403 拒绝，实际不是 → 测试无效")
        ok = False

    # 2) 带 Cookie + Referer → 必须下完且 md5 一致
    d2 = Downloader(url, DST, headers={"Cookie": NEED_COOKIE, "Referer": NEED_REFERER},
                    sink=lambda l, t: print("    " + t) if l == "log" else None)
    d2.run()
    print(f"[2] 带请求头      status={d2.status} total={d2.total} conns={d2.active_conns}")
    if d2.status != "done":
        print(f"    期望 done，实际 {d2.status}: {d2.message}")
        ok = False
    else:
        if md5(SRC) != md5(d2.dest_path):
            print("    md5 不一致！")
            ok = False
        else:
            print(f"    md5 一致：{md5(SRC)}  大小 {os.path.getsize(d2.dest_path)}")

    # 3) 解析器单测
    lines = "Cookie: BDUSS=abc123def456\nReferer: https://pan.baidu.com/\n# 注释行\nRange: bytes=1-2\n"
    h = parse_header_lines(lines)
    print(f"[3a] parse_header_lines → {h}")
    if h.get("Cookie") != NEED_COOKIE or h.get("Referer") != NEED_REFERER or "Range" in h:
        print("    解析结果不对（Range 应被剔除）")
        ok = False

    curl = ("curl 'https://d.pcs.baidu.com/file/abc?fid=1' "
            "-H 'User-Agent: netdisk' "
            "-H 'Cookie: BDUSS=abc123def456' "
            "-H 'Referer: https://pan.baidu.com/' "
            "--compressed")
    u, hh = parse_curl(curl)
    print(f"[3b] parse_curl → url={u} headers={hh}")
    if not u or hh.get("Cookie") != NEED_COOKIE or hh.get("User-Agent") != "netdisk":
        print("    cURL 解析不对")
        ok = False

    srv.shutdown()
    shutil.rmtree(TMP, ignore_errors=True)
    print("\n结果：", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

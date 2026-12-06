"""测试用 HTTP 服务器：支持 Range 分段，并对每条连接限速。

用来验证多连接分段确实能线性提速（真实 CDN 常对单连接限速）。
用法: python server.py <被服务的文件> <端口> [每连接限速 MB/s] [--norange]
"""
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FILE = os.path.abspath(sys.argv[1])
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8000
LIMIT_MB = float(sys.argv[3]) if len(sys.argv) > 3 else 12.0
NO_RANGE = "--norange" in sys.argv

TOTAL = os.path.getsize(FILE)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", str(TOTAL))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()

    def do_GET(self):
        rng = self.headers.get("Range")
        start, end = 0, TOTAL - 1
        partial = False
        if rng and not NO_RANGE:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                s, e = m.group(1), m.group(2)
                if s == "" and e:
                    start, end = max(0, TOTAL - int(e)), TOTAL - 1
                else:
                    start = int(s)
                    end = min(TOTAL - 1, int(e)) if e else TOTAL - 1
                if start >= TOTAL:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{TOTAL}")
                    self.end_headers()
                    return
                partial = True

        length = end - start + 1
        if partial:
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{TOTAL}")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "none" if NO_RANGE else "bytes")
        self.end_headers()

        chunk = 64 * 1024
        sent = 0
        t0 = time.time()
        budget = LIMIT_MB * 1024 * 1024
        with open(FILE, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                n = min(chunk, remaining)
                data = f.read(n)
                if not data:
                    break
                self.wfile.write(data)
                remaining -= len(data)
                sent += len(data)
                if budget > 0:
                    elapsed = time.time() - t0
                    need = sent / budget - elapsed
                    if need > 0:
                        time.sleep(min(need, 0.2))


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    print(f"serving {FILE} ({TOTAL} bytes) on {PORT}, limit {LIMIT_MB} MB/s/conn, norange={NO_RANGE}", flush=True)
    srv.serve_forever()

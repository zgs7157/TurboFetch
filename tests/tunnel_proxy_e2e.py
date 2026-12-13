"""经本地代理的 Serveo 隧道端到端测试。

用法：python tests/tunnel_proxy_e2e.py [serveo_proxy|serveo|cloudflare|auto]
起一个本地假服务 → 开隧道 → 从公网 https 请求它 → 打印结果并清理。
"""
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import tunnel as tf_tunnel  # noqa: E402


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"ok": True, "path": self.path, "tag": "proxy-e2e"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def main():
    provider = (sys.argv[1] if len(sys.argv) > 1 else "serveo_proxy").strip()
    srv = ThreadingHTTPServer(("127.0.0.1", 47960), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    t = tf_tunnel.Tunnel(47960, provider=provider,
                         on_log=lambda m: print("[tunnel]", m, flush=True))
    t.start()
    deadline = time.time() + 70
    while time.time() < deadline and not t.url:
        time.sleep(0.5)
    if not t.url:
        print("结果： FAIL 没拿到公网地址")
        t.stop()
        srv.shutdown()
        return 1

    print("URL:", t.url, "channel:", t.channel_text, "proxy:", t.proxy_label)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    ok = False
    for i in range(6):
        try:
            with opener.open(t.url + "/health?probe=1", timeout=20) as r:
                data = json.loads(r.read().decode())
            print(f"公网请求 {i+1}: HTTP {r.status} {data}")
            ok = r.status == 200 and data.get("ok") is True
            if ok:
                break
        except Exception as e:
            print(f"公网请求 {i+1} 失败：{e}")
        time.sleep(3)

    t.stop()
    srv.shutdown()
    print("结果：", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
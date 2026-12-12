"""公网隧道端到端自测：起本地接收服务 → 起隧道 → 从公网地址请求 /health、/tasks。

用法：
    python tests\\tunnel_e2e.py            # 自动优选（Cloudflare 不通则回退 Serveo）
    python tests\\tunnel_e2e.py serveo     # 只测 Serveo
    python tests\\tunnel_e2e.py cloudflare # 只测 Cloudflare

需要 GUI 关掉，纯命令行跑，不会弹窗口。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from ext_server import ExtServer  # noqa: E402
from tunnel import Tunnel  # noqa: E402

TOKEN = "tunnel-test-token"
PORT = 47940
PROVIDER = sys.argv[1] if len(sys.argv) > 1 else "auto"


def main() -> int:
    tasks = [{"index": 1, "name": "示例任务.iso", "url": "http://example.com/a.iso",
              "status": "下载中", "done": 10, "total": 100, "speed": 1024.0,
              "speed_text": "1.0 KB/s", "error": "", "active": True}]
    srv = ExtServer(TOKEN, on_push=lambda d: {"ok": True, "index": 1},
                    port=PORT, host="127.0.0.1",
                    get_tasks=lambda: tasks,
                    on_action=lambda d: {"ok": True})
    port = srv.start()
    print(f"本地服务端口：{port} 通道：{PROVIDER}", flush=True)

    url_holder = {}

    def on_url(u):
        url_holder["url"] = u
        print(f"公网地址：{u}", flush=True)

    tun = Tunnel(port, provider=PROVIDER, on_url=on_url,
                 on_log=lambda m: print(f"[tunnel] {m}", flush=True),
                 on_exit=lambda c: print(f"[tunnel] 退出 code={c}", flush=True))
    tun.start()

    deadline = time.time() + 120
    while time.time() < deadline and "url" not in url_holder:
        time.sleep(0.5)
    base = url_holder.get("url")
    if not base:
        print("没拿到公网地址")
        tun.stop()
        srv.stop()
        return 1

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 绕开本机代理

    def call(path):
        req = urllib.request.Request(base + path, headers={"X-Token": TOKEN})
        with opener.open(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    for i in range(10):
        try:
            code, body = call("/health")
            break
        except Exception as e:
            print(f"第 {i+1} 次 health 失败：{e}", flush=True)
            time.sleep(3)
    else:
        tun.stop()
        srv.stop()
        return 1

    code, body = call("/tasks")
    print(f"通道：{tun.channel_text}  地址：{base}")
    print(f"/health -> {code} {body}")
    print(f"/tasks  -> {code} 任务数 {len(body.get('tasks', []))}")

    ok = bool(body.get("tasks")) and body["tasks"][0]["name"] == "示例任务.iso"
    print("结果：", "PASS" if ok else "FAIL")

    tun.stop()
    srv.stop()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
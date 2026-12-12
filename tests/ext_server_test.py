# -*- coding: utf-8 -*-
"""ExtServer 本地接收服务自测：鉴权、入队回调、坏 JSON、端口顺延。"""
import json
import os
import sys
import urllib.request
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from ext_server import ExtServer  # noqa: E402

TOKEN = "test-token-123"
received = []


def on_push(payload):
    received.append(payload)


def req(method, url, token=None, body=None, ctype="application/json"):
    headers = {}
    if token is not None:
        headers["X-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = ctype
    r = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8") or "{}")


def main():
    srv = ExtServer(TOKEN, on_push, port=47891)
    port = srv.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 1. 无 token / 错 token → 401
        st, _ = req("GET", f"{base}/health")
        assert st == 401, f"无 token 应 401，实际 {st}"
        st, _ = req("GET", f"{base}/health", token="wrong")
        assert st == 401, f"错 token 应 401，实际 {st}"
        # 2. 对 token → 200
        st, obj = req("GET", f"{base}/health", token=TOKEN)
        assert st == 200 and obj["ok"] is True, f"健康检查失败 {st} {obj}"
        print("PASS 鉴权：401/401/200")

        # 3. 错 token 推送 → 401，回调不触发
        st, _ = req("POST", f"{base}/push", token="nope",
                    body={"url": "https://x/a.zip"})
        assert st == 401 and len(received) == 0, "错 token 推送应被拒"
        # 4. 对 token 推送 → 200，回调收到完整 payload
        payload = {
            "url": "https://d.pcs.baidu.com/file/a.zip?sign=xx",
            "headers": {"Cookie": "BDUSS=abc; STOKEN=zzz", "Referer": "https://pan.baidu.com/"},
            "filename": "a.zip",
            "source": "百度网盘",
        }
        st, obj = req("POST", f"{base}/push", token=TOKEN, body=payload)
        assert st == 200 and obj["ok"] is True, f"推送失败 {st} {obj}"
        assert len(received) == 1 and received[0]["url"] == payload["url"]
        assert received[0]["headers"]["Cookie"] == "BDUSS=abc; STOKEN=zzz"
        assert received[0]["source"] == "百度网盘"
        print("PUSH 入队回调：url/headers/source 一致")

        # 5. 坏 JSON → 400
        r = urllib.request.Request(f"{base}/push", data=b"{bad json",
                                  headers={"X-Token": TOKEN,
                                           "Content-Type": "application/json"},
                                  method="POST")
        try:
            urllib.request.urlopen(r, timeout=5)
            raise AssertionError("坏 JSON 应返回 400")
        except urllib.error.HTTPError as e:
            assert e.code == 400, f"坏 JSON 应 400，实际 {e.code}"
        print("PASS 坏 JSON → 400")

        # 6. 端口顺延：先用裸 socket 占住 47900，服务应避让到下一空闲端口
        import socket
        lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        lock.bind(("127.0.0.1", 47900))
        lock.listen(1)
        srv2 = ExtServer("other", lambda p: None, port=47900)
        port2 = srv2.start()
        assert port2 != 47900, f"端口被占应顺延，实际仍 {port2}"
        st2, obj2 = req("GET", f"http://127.0.0.1:{port2}/health", token="other")
        assert st2 == 200, f"顺延实例健康检查失败 {st2}"
        print(f"PASS 端口顺延：47900 被占 → {port2}")
        lock.close()
        srv2.stop()
    finally:
        srv.stop()

    print("ALL EXT SERVER TESTS PASSED")


if __name__ == "__main__":
    main()

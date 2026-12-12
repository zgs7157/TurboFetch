# -*- coding: utf-8 -*-
"""TurboFetch 本地接收 / 控制服务。

默认只绑定 127.0.0.1；打开"允许局域网访问"后改绑 0.0.0.0，供手机遥控端使用。
所有请求必须带正确 token（query 参数 ``token`` 或头 ``X-Token``）。

接口：
  GET  /health           连接测试，返回 {"ok": true, ...}
  GET  /tasks            任务列表快照
  POST /push             body: {"url": str, "headers": {k: v},
                                "filename"?: str, "source"?: str}
  POST /action           body: {"index": int(从1开始), "action": "pause|resume|cancel|remove"}
  OPTIONS *              跨域预检（浏览器扩展 / 手机端发起，需要 CORS 头）
"""
from __future__ import annotations

import json

from beacon import device_id
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

DEFAULT_PORT = 47810
# 端口被占用时依次顺延的上限
PORT_SCAN = 20


class ExtServer:
    """后台线程里跑的本地 HTTP 服务，回调全部交回界面层线程执行。"""

    def __init__(self, token: str, on_push, port: int = DEFAULT_PORT,
                 host: str = "127.0.0.1", get_tasks=None, on_action=None):
        self.token = token
        self.on_push = on_push
        self.port = port
        self.host = host
        # 这两个回调由界面层实现成"同步返回结果"（内部走主线程桥接）
        self.get_tasks = get_tasks
        self.on_action = on_action
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---------------- 生命周期 ----------------
    def start(self) -> int:
        """起服务并实际监听；端口被占就顺延找空闲端口，返回最终端口。"""
        handler = self._handler_factory()
        last_err: OSError | None = None
        for p in range(self.port, self.port + PORT_SCAN):
            try:
                self._httpd = ThreadingHTTPServer((self.host, p), handler)
                self.port = p
                break
            except OSError as e:
                last_err = e
        if self._httpd is None:
            raise RuntimeError(f"本地服务端口均被占用：{last_err}")
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        daemon=True, name="tf-ext-server")
        self._thread.start()
        return self.port

    def stop(self):
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None

    # ---------------- 内部 ----------------
    def _handler_factory(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            # 静默认认访问日志，避免刷控制台
            def log_message(self, *args):  # noqa: D401
                pass

            def _send(self, code: int, obj: dict):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def _authorized(self) -> bool:
                q = parse_qs(urlparse(self.path).query)
                tok = q.get("token", [""])[0] or self.headers.get("X-Token", "")
                return bool(tok) and secrets.compare_digest(tok, outer.token)

            def _read_json(self) -> dict:
                n = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(n) if n > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8") or "{}")
                if not isinstance(payload, dict):
                    raise ValueError("payload 必须是 JSON 对象")
                return payload

            def do_OPTIONS(self):
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Token")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.end_headers()

            def do_GET(self):
                path = urlparse(self.path).path
                if path not in ("/health", "/tasks"):
                    return self._send(404, {"ok": False, "error": "not found"})
                if not self._authorized():
                    return self._send(401, {"ok": False, "error": "unauthorized"})

                if path == "/health":
                    return self._send(200, {
                        "ok": True, "service": "TurboFetch", "port": outer.port,
                        "lan": outer.host not in ("127.0.0.1", "localhost"),
                        # 设备 ID：token 的 sha256 前 10 位，给手机端认"是不是同一台"
                        "did": device_id(outer.token),
                    })

                if outer.get_tasks is None:
                    return self._send(200, {"ok": True, "tasks": []})
                try:
                    tasks = outer.get_tasks() or []
                except Exception as e:
                    return self._send(500, {"ok": False, "error": str(e)})
                self._send(200, {"ok": True, "tasks": tasks})

            def do_POST(self):
                path = urlparse(self.path).path
                if path not in ("/push", "/action"):
                    return self._send(404, {"ok": False, "error": "not found"})
                if not self._authorized():
                    return self._send(401, {"ok": False, "error": "unauthorized"})
                try:
                    payload = self._read_json()
                except Exception as e:
                    return self._send(400, {"ok": False, "error": f"bad json: {e}"})

                if path == "/push":
                    # 回调只入队事件，真正的入队在界面主线程完成，避免跨线程碰 tkinter
                    try:
                        outer.on_push(payload)
                    except Exception as e:  # 回调异常不能打挂服务线程
                        return self._send(500, {"ok": False, "error": str(e)})
                    return self._send(200, {"ok": True})

                if outer.on_action is None:
                    return self._send(501, {"ok": False, "error": "action 未启用"})
                try:
                    idx = int(payload.get("index", 0))
                except (TypeError, ValueError):
                    return self._send(400, {"ok": False, "error": "index 必须是整数"})
                act = str(payload.get("action", "")).strip().lower()
                if not idx or not act:
                    return self._send(400, {"ok": False, "error": "缺少 index 或 action"})
                try:
                    res = outer.on_action(idx, act)
                except Exception as e:
                    return self._send(500, {"ok": False, "error": str(e)})
                if not isinstance(res, dict):
                    res = {"ok": False, "error": "内部返回格式错误"}
                self._send(200 if res.get("ok") else 400, res)

        return Handler
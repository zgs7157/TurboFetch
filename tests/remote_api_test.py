# -*- coding: utf-8 -*-
"""手机遥控 API 测试：/tasks 快照、/action 动作、局域网绑定切换。

分两层验证：
  1. HTTP 层 —— 服务线程能取到任务快照、错误序号返回 400；
  2. 逻辑层 —— 直接调 _apply_action，确认 pause / resume / cancel / remove 的状态迁移。
测试期间不触发真实下载（不调用 _kick_queue）。
"""
import json
import os
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import tkinter as tk  # noqa: E402
import gui  # noqa: E402

tmp = tempfile.mkdtemp(prefix="tf_remote_")
gui.CFG_PATH = os.path.join(tmp, "config.json")
gui.TASKS_PATH = os.path.join(tmp, "tasks.json")
# 本机可能已有正式实例占用 47810；Windows 的 SO_REUSEADDR 会让两个进程绑同一端口，
# 请求会被先绑的那个接走，所以测试固定换一个不冲突的端口。
gui.DEFAULT_PORT = 47930

root = tk.Tk()
app = gui.App(root)
root.update()

BASE = f"http://127.0.0.1:{app.ext_port}"
HDR = {"X-Token": app.ext_token, "Content-Type": "application/json"}
# 本机常驻系统代理，本地请求必须绕开，否则会被代理截走
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def pump(seconds=0.2):
    end = time.time() + seconds
    while time.time() < end:
        app._poll()
        root.update()
        time.sleep(0.01)


def http_get(path):
    req = urllib.request.Request(BASE + path, headers=HDR)
    with OPENER.open(req, timeout=8) as r:
        return r.status, json.loads(r.read().decode("utf-8"))


def http_post(path, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, headers=HDR, method="POST")
    try:
        with OPENER.open(req, timeout=8) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def call_in_main(fn, timeout=10.0):
    """在后台线程发起请求，主线程持续 pump 处理 remote 事件。"""
    box = {}

    def worker():
        try:
            box["v"] = fn()
        except Exception as e:  # noqa: BLE001
            box["e"] = e

    th = threading.Thread(target=worker)
    th.start()
    end = time.time() + timeout
    while th.is_alive() and time.time() < end:
        pump(0.02)
    th.join(1)
    if "e" in box:
        raise box["e"]
    return box.get("v")


try:
    # 造三个任务：一个排队、一个已暂停、一个失败
    app.tasks.clear()
    t1 = gui.Task("http://127.0.0.1:1/a.bin", "http", tmp); t1.name = "a.bin"; t1.status = "排队中"
    t2 = gui.Task("http://127.0.0.1:1/b.bin", "http", tmp); t2.name = "b.bin"; t2.status = "已暂停"
    t3 = gui.Task("http://127.0.0.1:1/c.bin", "http", tmp); t3.name = "c.bin"; t3.status = "失败"
    app.tasks.extend([t1, t2, t3])
    app._refresh_tree()

    # --- HTTP 层 ---
    code, body = call_in_main(lambda: http_get("/tasks"))
    assert code == 200 and body.get("ok"), f"/tasks 失败：{code} {body}"
    assert len(body["tasks"]) == 3, f"任务数不对：{len(body['tasks'])}"
    first = body["tasks"][0]
    for k in ("index", "name", "status", "done", "total", "speed", "error"):
        assert k in first, f"快照缺少字段 {k}"
    print(f"PASS GET /tasks 返回 {len(body['tasks'])} 条，字段齐全")

    code, body = call_in_main(lambda: http_post("/action", {"index": 999, "action": "pause"}))
    assert code == 400 and not body.get("ok"), f"越界序号应 400，实际 {code}"
    print("PASS 越界序号 → 400")

    code, body = call_in_main(lambda: http_post("/action", {"index": 1, "action": "fly"}))
    assert code == 400, f"未知动作应 400，实际 {code}"
    print("PASS 未知动作 → 400")

    code, body = call_in_main(lambda: http_post("/action", {"index": 1, "action": "pause"}))
    assert code == 200 and t1.status == "已暂停", f"pause 失败：{code} {body} {t1.status}"
    print("PASS pause：排队中 → 已暂停")

    # resume 会唤醒队列线程真实下载；测试里把 _kick_queue 换成空实现，只验证状态迁移
    orig_kick = app._kick_queue
    app._kick_queue = lambda: None
    code, body = call_in_main(lambda: http_post("/action", {"index": 2, "action": "resume"}))
    app._kick_queue = orig_kick
    assert code == 200 and t2.status == "排队中", f"resume 失败：{code} {body} {t2.status}"
    pump(0.1)
    print("PASS resume：已暂停 → 排队中")

    # cancel 只对"进行中/排队中/已暂停"有意义，先把失败态改回排队中再测
    t3.status = "排队中"
    code, body = call_in_main(lambda: http_post("/action", {"index": 3, "action": "cancel"}))
    assert code == 200 and t3.status == "已取消", f"cancel 失败：{code} {body} {t3.status}"
    print("PASS cancel → 已取消")

    code, body = call_in_main(lambda: http_post("/action", {"index": 3, "action": "remove"}))
    assert code == 200 and len(app.tasks) == 2, f"remove 失败：{code} {body}"
    print("PASS remove：任务移出队列")

    # --- 局域网绑定切换 ---
    assert app.ext_server._httpd.server_address[0] == "127.0.0.1", "默认应只绑回环"
    app.ext_lan = True
    app._restart_ext_server()
    pump(0.2)
    bound = app.ext_server._httpd.server_address[0]
    assert bound == "0.0.0.0", f"开启局域网后应绑 0.0.0.0，实际 {bound}"
    BASE2 = f"http://127.0.0.1:{app.ext_port}"
    code, body = call_in_main(lambda: http_get("/health"))
    assert code == 200 and body.get("lan") is True, "health 未报告 lan=True"
    print("PASS 局域网开关：改绑 0.0.0.0 且 health.lan=True")

    app.ext_lan = False
    app._restart_ext_server()
    pump(0.15)
    assert app.ext_server._httpd.server_address[0] == "127.0.0.1", "关闭后应恢复只绑回环"
    print("PASS 局域网开关：关闭后恢复 127.0.0.1")

    print("REMOTE API TESTS PASSED")
finally:
    app.stop_flag.set()
    app._real_quit()
    try:
        if root.winfo_exists():
            root.destroy()
    except tk.TclError:
        pass


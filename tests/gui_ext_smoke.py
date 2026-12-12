# -*- coding: utf-8 -*-
"""GUI 冒烟：扩展服务启动、推送事件桥接入队、per-task 请求头绑定。配置/任务落到临时文件。"""
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import tkinter as tk  # noqa: E402
import gui  # noqa: E402

tmp = tempfile.mkdtemp(prefix="tf_smoke_")
gui.CFG_PATH = os.path.join(tmp, "config.json")
gui.TASKS_PATH = os.path.join(tmp, "tasks.json")

root = tk.Tk()
app = gui.App(root)
root.update()

try:
    assert app.ext_server is not None, "扩展服务未启动"
    assert app.ext_token and len(app.ext_token) >= 16, "token 未生成"
    print(f"PASS 服务启动：127.0.0.1:{app.ext_port}  token={app.ext_token[:6]}…")

    # 模拟扩展后台推送
    app._on_ext_push({
        "url": "https://d.pcs.baidu.com/file/demo.zip?sign=demo",
        "headers": {"Cookie": "BDUSS=demo123", "Referer": "https://pan.baidu.com/"},
        "filename": "demo.zip",
        "source": "百度网盘",
    })
    # 主线程排空队列事件并入队
    app._poll()
    root.update()
    time.sleep(0.2)
    app._poll()
    root.update()

    t = next((x for x in app.tasks if x.name == "demo.zip"), None)
    assert t is not None, "推送任务未进队列"
    assert t.headers.get("Cookie") == "BDUSS=demo123", "per-task Cookie 未绑定"
    assert t.headers.get("Referer") == "https://pan.baidu.com/", "per-task Referer 未绑定"
    assert t.kind == "http", f"应为 http 直链，实际 {t.kind}"
    print("PASS 推送入队：任务名 / Cookie / Referer / 类型 均正确")

    # 去重：再推同一条不应新增
    app._on_ext_push({"url": t.url, "headers": {"Cookie": "x"}})
    app._poll(); root.update()
    assert len([x for x in app.tasks if x.url == t.url]) == 1, "重复推送未去重"
    print("PASS 重复链接去重")

    # 持久化落盘包含 headers
    app._save_tasks()
    with open(gui.TASKS_PATH, encoding="utf-8") as f:
        data = json.load(f)
    saved = next(x for x in data["tasks"] if x["name"] == "demo.zip")
    assert saved["headers"]["Cookie"] == "BDUSS=demo123", "落盘未带 headers"
    print("PASS 任务持久化携带请求头")

    print("GUI EXT SMOKE PASSED")
finally:
    app._real_quit()
    try:
        if root.winfo_exists():
            root.destroy()
    except tk.TclError:
        pass

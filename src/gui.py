# -*- coding: utf-8 -*-
"""TurboFetch 界面层（tkinter 深色主题）"""
from __future__ import annotations

import json
import os
import queue
import secrets
import shutil
import sys
import threading
import time
import tkinter as tk
import urllib.parse
from tkinter import filedialog, font, messagebox, ttk

from engine import (Downloader, classify_link, fmt_eta, fmt_size, fmt_speed,
                    parse_curl, parse_header_lines)
from ext_server import ExtServer, DEFAULT_PORT
from tunnel import Tunnel, find_cloudflared, find_ssh
from beacon import Beacon, device_id
import netproxy

try:
    from bt import BtDownloader
except Exception as _e:          # 打包缺 libtorrent 时 BT 不可用，但 HTTP 仍要能跑
    BtDownloader = None
    _BT_IMPORT_ERR = f"{type(_e).__name__}: {_e}"
else:
    _BT_IMPORT_ERR = ""

try:
    import pystray
    from PIL import Image, ImageDraw
except Exception as _e:          # 缺托盘依赖时退化为普通窗口，下载功能不受影响
    pystray = None
    Image = None
    ImageDraw = None
    _TRAY_IMPORT_ERR = f"{type(_e).__name__}: {_e}"
else:
    _TRAY_IMPORT_ERR = ""

APP_NAME = "极速下载器"
APP_EN = "TurboFetch"
ACCENT = "#3fb950"
BLUE = "#2f81f7"
BG = "#0d1117"
PANEL = "#151b23"
CARD = "#11161d"
LINE = "#232b36"
FG = "#e6edf3"
DIM = "#8b949e"
WARN = "#d29922"
ERR = "#f85149"
def _pick_data_dir() -> str:
    """挑一个放 config.json / tasks.json 的目录。

    优先级：
      1. 环境变量 TURBOFETCH_HOME（显式指定，方便调试或多开）
      2. 程序所在目录下的 data 子目录（安装/便携版据此把配置留在程序所在盘，
         例如装到 D 盘时配置也在 D 盘，不占 C 盘）
      3. %APPDATA%\\TurboFetch（程序目录不可写时的兜底，如装在 Program Files）
    """
    env = (os.environ.get("TURBOFETCH_HOME") or "").strip()
    if env:
        try:
            os.makedirs(env, exist_ok=True)
            return env
        except OSError:
            pass

    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cand = os.path.join(base, "data")
    try:
        os.makedirs(cand, exist_ok=True)
        probe = os.path.join(cand, ".write_probe")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("1")
        os.remove(probe)
        return cand
    except OSError:
        pass

    fallback = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                            "TurboFetch")
    try:
        os.makedirs(fallback, exist_ok=True)
    except OSError:
        pass
    return fallback


DATA_DIR = _pick_data_dir()


def _migrate_legacy_config(target: str) -> None:
    """老版本把配置放在 %APPDATA%\\TurboFetch，新版放在程序目录 data。

    首次以新版启动且目标目录还没有配置文件时，把老配置搬过来，
    保证升级后下载目录、连接数、扩展 token 不丢。
    """
    legacy = os.path.join(os.environ.get("APPDATA", ""), "TurboFetch")
    if not legacy or os.path.abspath(legacy) == os.path.abspath(target):
        return
    for name in ("config.json", "tasks.json"):
        src = os.path.join(legacy, name)
        dst = os.path.join(target, name)
        if os.path.isfile(src) and not os.path.exists(dst):
            try:
                shutil.copy2(src, dst)
            except OSError:
                pass


_migrate_legacy_config(DATA_DIR)
CFG_PATH = os.path.join(DATA_DIR, "config.json")
TASKS_PATH = os.path.join(DATA_DIR, "tasks.json")
# 这些状态视为“未完成”，需要落盘并在下次启动时恢复
ACTIVE_STATES = ("排队中", "下载中", "已暂停")


class Task:
    def __init__(self, url: str, kind: str = "http", dir: str = ""):
        self.url = url
        self.kind = kind
        self.dir = dir or ""
        self.down = None
        self.status = "排队中"
        self.done = 0
        self.total = 0
        self.speed = 0.0
        self.name = ""
        self.error = ""
        # 该任务专属请求头（Cookie / Referer / UA），来自浏览器扩展推送；
        # 为空时回退到全局 extra_headers
        self.headers: dict = {}


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.q = queue.Queue()
        self.tasks: list[Task] = []
        self.current: Task | None = None
        self.worker: threading.Thread | None = None
        self.stop_flag = threading.Event()
        self.tray = None
        self._exiting = False
        self._hidden = False
        self._idle_notified = False
        cfg = self._load_cfg()
        self.dir_var = tk.StringVar(value=cfg.get("dir") or self._default_dir())
        self.conn_var = tk.StringVar(value=cfg.get("conn") or "自动（按文件大小）")
        self.extra_headers: dict = cfg.get("headers") or {}
        self._last_task_save = 0.0

        # 浏览器扩展本地配对：token 首次启动生成并落盘，端口默认固定、占用则顺延
        self.ext_token = cfg.get("ext_token") or secrets.token_hex(16)
        self.ext_port = int(cfg.get("ext_port") or DEFAULT_PORT)
        # 是否允许局域网访问（手机遥控端需要）；默认只监听回环
        self.ext_lan = bool(cfg.get("ext_lan"))
        # 公网隧道：任意网络都能连，含云手机
        # 通道：auto = Cloudflare 优先、Serveo 回退；也可手工指定其中一条
        self.ext_tunnel = bool(cfg.get("ext_tunnel"))
        self.ext_tunnel_provider = str(cfg.get("ext_tunnel_provider") or "auto")
        self.tunnel_url = str(cfg.get("ext_tunnel_url") or "")
        self.tunnel: Tunnel | None = None
        self.beacon: Beacon | None = None
        self.ext_server: ExtServer | None = None
        self.ext_push_count = 0
        self._ext_calls: list = []

        self._restore_tasks()
        self._build_ui()
        self._init_tray()
        self._start_ext_server()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._refresh_tree()
        self._poll()
        # 重启后自动接着下载上次排队中的任务；已暂停的保留状态，等用户点继续
        if any(t.status == "排队中" for t in self.tasks):
            self._kick_queue()

    # ---------------- 配置 ----------------
    @staticmethod
    def _load_cfg() -> dict:
        try:
            with open(CFG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_cfg(self):
        try:
            os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
            with open(CFG_PATH, "w", encoding="utf-8") as f:
                json.dump({"dir": self.dir_var.get(), "conn": self.conn_var.get(),
                           "headers": self.extra_headers,
                           "ext_token": self.ext_token, "ext_port": self.ext_port,
                           "ext_lan": bool(self.ext_lan),
                           "ext_tunnel": bool(self.ext_tunnel),
                           "ext_tunnel_provider": self.ext_tunnel_provider,
                           "ext_tunnel_url": self.tunnel_url},
                          f, ensure_ascii=False)
        except Exception:
            pass

    # ---------------- 浏览器扩展本地接收服务 ----------------
    def _start_ext_server(self):
        try:
            self.ext_server = ExtServer(
                self.ext_token, self._on_ext_push,
                port=self.ext_port,
                host="0.0.0.0" if self.ext_lan else "127.0.0.1",
                get_tasks=self._ext_get_tasks,
                on_action=self._ext_action)
            self.ext_port = self.ext_server.start()
            self._save_cfg()
            if self.ext_lan:
                self._log(f"接收服务已启动：0.0.0.0:{self.ext_port}（局域网可访问，手机遥控端可用）")
            else:
                self._log(f"接收服务已启动：127.0.0.1:{self.ext_port}（仅本机，浏览器扩展可用）")
        except Exception as e:
            self.ext_server = None
            self._log(f"接收服务启动失败：{e}")
        if self.ext_server is not None:
            self._sync_beacon()
        if self.ext_tunnel and self.ext_server is not None:
            self._start_tunnel()

    def _sync_beacon(self):
        """局域网访问开着时才广播：让手机在设备列表里自动看到这台电脑。"""
        if self.ext_lan and self.ext_server is not None:
            if self.beacon is None:
                self.beacon = Beacon(self.ext_port, self.ext_token, lan=True,
                                     on_log=lambda m: self.q.put(("log", m)))
                self.beacon.start()
                self._log(f"设备发现已开启（UDP 47812）：手机 App 的设备列表能直接看到这台电脑"
                          f"（设备 ID {device_id(self.ext_token)}）")
        elif self.beacon is not None:
            self.beacon.stop()
            self.beacon = None

    # ---------------- 公网隧道 ----------------
    def _start_tunnel(self):
        if self.ext_server is None:
            self._log("接收服务未启动，无法开公网隧道")
            return
        if self.tunnel is not None and self.tunnel.running:
            return
        self.tunnel = Tunnel(
            self.ext_port,
            provider=self.ext_tunnel_provider,
            on_url=lambda u: self.q.put(("tunnel_url", u)),
            on_log=lambda m: self.q.put(("log", m)),
            on_exit=lambda c: self.q.put(("tunnel_exit", c)))
        self.tunnel.start()

    def _stop_tunnel(self):
        self._stop_tunnel_silent()
        self._save_cfg()

    def _stop_tunnel_silent(self):
        if self.tunnel is not None:
            self.tunnel.stop()
            self.tunnel = None
        self.tunnel_url = ""

    def _provider_label(self) -> str:
        return {"auto": "自动", "cloudflare": "Cloudflare", "serveo": "Serveo",
                "serveo_proxy": "Serveo（经本地代理）"}.get(
            self.ext_tunnel_provider, self.ext_tunnel_provider)

    def _restart_ext_server(self):
        """切换局域网开关后重启服务。"""
        if self.ext_server is not None:
            try:
                self.ext_server.stop()
            except Exception:
                pass
            self.ext_server = None
        self._start_ext_server()

    # ---- 服务线程 → 主线程的同步调用桥 ----
    def _ext_invoke(self, fn, timeout: float = 6.0):
        """在服务线程里请求主线程执行 fn 并取回结果（tkinter 只能在主线程碰）。"""
        box = {"done": threading.Event(), "value": None, "error": None}
        self.q.put(("remote", (fn, box)))
        if not box["done"].wait(timeout):
            raise TimeoutError("主线程响应超时")
        if box["error"] is not None:
            raise box["error"]
        return box["value"]

    def _ext_get_tasks(self):
        return self._ext_invoke(self._tasks_snapshot)

    def _ext_action(self, idx: int, act: str):
        res = self._ext_invoke(lambda: self._apply_action(idx, act))
        return res or {"ok": False, "error": "无返回"}

    # ---- 以下两个方法只在主线程执行 ----
    @staticmethod
    def _fmt_speed(v: float) -> str:
        try:
            return fmt_speed(v or 0)
        except Exception:
            return "0 B/s"

    def _tasks_snapshot(self) -> list:
        out = []
        for i, t in enumerate(self.tasks, 1):
            out.append({
                "index": i,
                "name": t.name or self._display_name(t),
                "url": t.url,
                "kind": t.kind,
                "status": t.status,
                "done": int(t.done or 0),
                "total": int(t.total or 0),
                "speed": float(t.speed or 0),
                "speed_text": self._fmt_speed(t.speed),
                "dir": t.dir or "",
                "error": t.error or "",
                "active": t is self.current,
            })
        return out

    def _apply_action(self, idx: int, act: str) -> dict:
        if idx < 1 or idx > len(self.tasks):
            return {"ok": False, "error": f"任务序号越界：{idx}"}
        t = self.tasks[idx - 1]

        if act == "remove":
            if t is self.current:
                return {"ok": False, "error": "正在下载的任务不能删除，请先取消"}
            self.tasks.remove(t)
            self._refresh_tree()
            self._save_tasks()
            self._log(f"手机端已删除任务：{t.name or t.url[:50]}")
            return {"ok": True}

        if act == "pause":
            if t is self.current and t.down and t.down.status in ("running", "probing"):
                t.down.pause()
                self._log("手机端请求暂停，等待当前数据块落地…")
                self._refresh_tree()
                return {"ok": True}
            if t.status == "排队中":
                t.status = "已暂停"
                self._refresh_tree()
                self._save_tasks()
                return {"ok": True}
            return {"ok": False, "error": f"当前状态无法暂停：{t.status}"}

        if act == "resume":
            if t.status in ("已暂停", "失败") or t.status.startswith("失败"):
                if t.down is not None:
                    t.down.status = "idle"
                t.status = "排队中"
                t.error = ""
                self._refresh_tree()
                self._save_tasks()
                self._kick_queue()
                self._log("手机端请求继续下载（沿用断点）")
                return {"ok": True}
            return {"ok": False, "error": f"当前状态无需继续：{t.status}"}

        if act == "cancel":
            if t is self.current and t.down:
                t.down.cancel()
                self._log("手机端请求取消，正在清理…")
            elif t.status in ("排队中", "已暂停"):
                t.status = "已取消"
            self._refresh_tree()
            self._save_tasks()
            return {"ok": True}

        return {"ok": False, "error": f"未知动作：{act}"}

    def _ext_addr_text(self) -> str:
        return f"http://127.0.0.1:{self.ext_port}"

    def _phone_addr_text(self) -> str:
        if self.tunnel_url:
            return self.tunnel_url
        if not self.ext_lan:
            return f"http://{self._lan_ip()}:{self.ext_port}（需先开启局域网访问）"
        return f"http://{self._lan_ip()}:{self.ext_port}"

    def _public_addr_text(self) -> str:
        if self.tunnel is not None and self.tunnel.running:
            chan = self.tunnel.channel_text
            if self.tunnel_url:
                return f"{self.tunnel_url}" + (f"（{chan}）" if chan else "")
            return "隧道已启动，正在申请域名…"
        if self.tunnel_url:
            return f"{self.tunnel_url}（已失效，需重新开始隧道）"
        return "未开启（开启后任意网络可连，含云手机）"

    def _lan_ip(self) -> str:
        """取本机局域网 IPv4（不产生真实流量）。"""
        import socket
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.4)
            s.connect(("223.5.5.5", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "127.0.0.1"

    def _on_ext_push(self, payload: dict):
        """服务线程回调：只投递事件，真正入队在主线程 _poll 里完成。"""
        try:
            self.q.put(("push", payload))
        except Exception:
            pass

    def _enqueue_external(self, payload: dict):
        """把扩展抓到的直链 + 请求头接入队列（主线程执行）。"""
        url = (payload.get("url") or "").strip()
        if not url:
            self._log("扩展推送：缺少 url，已忽略")
            return
        headers = payload.get("headers") or {}
        if not isinstance(headers, dict):
            headers = {}
        filename = (payload.get("filename") or "").strip()
        source = (payload.get("source") or "").strip()

        kind, val = classify_link(url)
        if kind == "bad":
            self._log(f"扩展推送的链接无法识别：{val}")
            return
        if kind == "client":
            self._log("扩展推送的是客户端协议链接，未作为直链下载")
            return
        # 扩展通道进来的 http(s) 一律按直链放行（网盘 CDN 直链可能被归类成分享页）
        if val.lower().startswith(("http://", "https://")):
            kind = "http"

        if any(t.url == val and t.status in ("排队中", "下载中", "已暂停")
               for t in self.tasks):
            self._log("扩展推送：相同链接已在队列，跳过重复项")
            return

        d = self.dir_var.get().strip()
        if not os.path.isdir(d):
            d = self._default_dir()
        t = Task(val, kind, d)
        t.headers = {str(k): str(v) for k, v in headers.items() if v not in (None, "")}
        if filename:
            t.name = filename
        self.tasks.append(t)
        self.ext_push_count += 1
        tag = f"（来自 {source}）" if source else ""
        self._log(f"扩展推送入队：{t.name or val[:60]}{tag}")
        self._refresh_tree()
        self._save_tasks()
        self._kick_queue()
        self.statusbar.configure(
            text=f"队列共 {len(self.tasks)} 个任务 · 扩展已推送 {self.ext_push_count} 次")

    # ---------------- 任务队列持久化（断电重启恢复） ----------------
    @staticmethod
    def _is_open(t: Task) -> bool:
        return t.status in ACTIVE_STATES or t.status.startswith("失败")

    def _save_tasks(self):
        """把未完成任务序列化到 tasks.json；已完成 / 已取消的不落盘。"""
        try:
            os.makedirs(os.path.dirname(TASKS_PATH), exist_ok=True)
            data = {"tasks": [
                {"url": t.url, "kind": t.kind, "dir": t.dir, "status": t.status,
                 "done": t.done, "total": t.total, "name": t.name, "error": t.error,
                 "headers": t.headers}
                for t in self.tasks if self._is_open(t)
            ]}
            tmp = TASKS_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, TASKS_PATH)
        except Exception:
            pass

    def _restore_tasks(self):
        """启动时读回上次未完成的任务；进程已死的“下载中”回退为暂停，保留断点待续。"""
        try:
            with open(TASKS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return
        for item in data.get("tasks", []):
            url = (item.get("url") or "").strip()
            if not url:
                continue
            kind = item.get("kind") or "http"
            d = item.get("dir") or ""
            if not d or not os.path.isdir(d):
                d = self.dir_var.get() or self._default_dir()
            t = Task(url, kind, d)
            t.done = int(item.get("done") or 0)
            t.total = int(item.get("total") or 0)
            t.name = item.get("name") or ""
            t.error = item.get("error") or ""
            t.headers = item.get("headers") or {}
            st = item.get("status") or "排队中"
            if st == "下载中":
                st = "已暂停"
            t.status = st
            self.tasks.append(t)

    def on_close(self):
        if self._exiting:
            return
        # 有任务在跑 / 排队 / 已暂停：关窗不等于退出，转入托盘后台继续下载
        if self._has_active_task():
            self._minimize_to_tray()
            self._log("已转入系统托盘后台下载，单击托盘图标可恢复；右键菜单可退出")
            if self.tray is not None:
                try:
                    self.tray.notify("下载在后台继续进行，单击托盘图标恢复主界面。", APP_NAME)
                except Exception:
                    pass
            return
        self._real_quit()

    def _real_quit(self):
        if self._exiting:
            return
        self._exiting = True
        self._save_cfg()
        self._save_tasks()
        try:
            if self.tunnel is not None:
                self.tunnel.stop()
                self.tunnel = None
            if self.beacon is not None:
                self.beacon.stop()
                self.beacon = None
        except Exception:
            pass
        try:
            if self.ext_server is not None:
                self.ext_server.stop()
        except Exception:
            pass
        try:
            if self.current and self.current.down:
                self.current.down.pause()
        except Exception:
            pass
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
        self.root.destroy()

    # ---------------- 系统托盘 / 后台下载 ----------------
    def _has_active_task(self) -> bool:
        return any(t.status in ("排队中", "下载中", "已暂停") for t in self.tasks)

    def _tray_icon_image(self):
        if Image is None or ImageDraw is None:
            return None
        img = Image.new("RGBA", (32, 32), (13, 17, 23, 255))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([1, 1, 31, 31], radius=7, outline=(35, 43, 54, 255), width=1)
        # 向下箭头（绿色）
        d.polygon([(16, 25), (9, 15), (13, 15), (13, 9), (19, 9), (19, 15), (23, 15)],
                  fill=(63, 185, 80, 255))
        # 底部横线（蓝色）
        d.rounded_rectangle([9, 27, 23, 29], radius=2, fill=(47, 129, 247, 255))
        return img

    def _init_tray(self):
        if pystray is None:
            return
        try:
            menu = pystray.Menu(
                pystray.MenuItem("显示主界面", self._tray_show, default=True),
                pystray.MenuItem("退出", self._tray_quit),
            )
            self.tray = pystray.Icon(APP_EN, self._tray_icon_image(), APP_NAME, menu)
            self.tray.run_detached()
        except Exception as e:
            self.tray = None
            self._log(f"系统托盘不可用：{e}")

    def _minimize_to_tray(self):
        if self.tray is None:
            self.root.iconify()
            return
        self._hidden = True
        self.root.withdraw()
        self._refresh_tray_tip()

    def _restore_window(self):
        self._hidden = False
        self.root.deiconify()
        try:
            self.root.lift()
            self.root.focus_force()
            self.root.attributes("-topmost", True)
            self.root.attributes("-topmost", False)
        except tk.TclError:
            pass

    def _tray_show(self, *_args):
        # 托盘线程回调，切回 tkinter 主线程操作窗口
        self.root.after(0, self._restore_window)

    def _tray_quit(self, *_args):
        self.root.after(0, self._real_quit)

    def _refresh_tray_tip(self):
        if self.tray is None:
            return
        try:
            cur = self.current
            if cur and cur.down and cur.down.status in ("running", "probing"):
                self.tray.title = f"{APP_NAME} · {cur.status} · {fmt_speed(cur.speed)}"
            else:
                self.tray.title = APP_NAME
        except Exception:
            pass

    # ---------------- 界面 ----------------
    def _default_dir(self) -> str:
        p = os.path.join(os.path.expanduser("~"), "Downloads")
        return p if os.path.isdir(p) else os.path.expanduser("~")

    def _build_ui(self):
        r = self.root
        r.title(f"{APP_NAME} · {APP_EN}")
        r.geometry("1040x720")
        r.minsize(900, 620)
        r.configure(bg=BG)

        cn = font.Font(family="Microsoft YaHei UI", size=10)
        cn_b = font.Font(family="Microsoft YaHei UI", size=10, weight="bold")
        big = font.Font(family="Microsoft YaHei UI", size=22, weight="bold")
        mid = font.Font(family="Microsoft YaHei UI", size=12)

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", background=CARD, fieldbackground=CARD, foreground=FG,
                        rowheight=30, borderwidth=0, font=cn)
        style.configure("Treeview.Heading", background=PANEL, foreground=DIM,
                        borderwidth=0, font=cn)
        style.map("Treeview", background=[("selected", "#1f3b6b")],
                  foreground=[("selected", "#ffffff")])
        style.configure("bar.Horizontal.TProgressbar", troughcolor=PANEL,
                        background=ACCENT, borderwidth=0, thickness=10)

        # 顶部标题
        head = tk.Frame(r, bg=BG)
        head.pack(fill="x", padx=22, pady=(18, 6))
        tk.Label(head, text=APP_NAME, bg=BG, fg=FG, font=("Microsoft YaHei UI", 18, "bold")).pack(side="left")
        tk.Label(head, text="  多连接抢块 · 预分配直写 · 断点续传 · 磁力/种子",
                 bg=BG, fg=DIM, font=cn).pack(side="left", pady=(6, 0))

        self.speed_big = tk.Label(head, text="0.00 MB/s", bg=BG, fg=ACCENT, font=big)
        self.speed_big.pack(side="right")

        # 链接输入卡片
        card = tk.Frame(r, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="x", padx=22, pady=(8, 0))

        row1 = tk.Frame(card, bg=CARD)
        row1.pack(fill="x", padx=14, pady=(12, 6))
        tk.Label(row1, text="下载直链", bg=CARD, fg=DIM, font=cn).pack(side="left")
        tk.Label(row1, text="（每行一个，可批量粘贴）", bg=CARD, fg="#5a6673", font=cn).pack(side="left")
        tk.Button(row1, text="从剪贴板粘贴", command=self.paste_clipboard, bg=PANEL, fg=FG,
                  relief="flat", activebackground="#1c2430", activeforeground=FG, font=cn,
                  cursor="hand2", padx=10, pady=2, borderwidth=0).pack(side="right")

        wrap = tk.Frame(card, bg=CARD)
        wrap.pack(fill="x", padx=14)
        self.url_text = tk.Text(wrap, height=3, bg="#0a0e14", fg=FG, insertbackground=FG,
                                relief="flat", font=("Consolas", 10), wrap="none",
                                padx=10, pady=8, highlightthickness=1,
                                highlightbackground=LINE, highlightcolor=BLUE)
        self.url_text.pack(side="left", fill="x", expand=True)
        self.url_text.bind("<Return>", lambda e: (self.start(), "break")[1])
        sb = tk.Scrollbar(wrap, command=self.url_text.yview, width=10)
        sb.pack(side="right", fill="y")

        # 选项行
        row2 = tk.Frame(card, bg=CARD)
        row2.pack(fill="x", padx=14, pady=(10, 6))
        tk.Label(row2, text="保存到", bg=CARD, fg=DIM, font=cn).pack(side="left")
        ent = tk.Entry(row2, textvariable=self.dir_var, bg="#0a0e14", fg=FG, relief="flat",
                       insertbackground=FG, font=cn, highlightthickness=1,
                       highlightbackground=LINE, highlightcolor=BLUE)
        ent.pack(side="left", fill="x", expand=True, padx=8, ipady=5)

        tk.Button(row2, text="浏览", command=self.browse, bg=PANEL, fg=FG, relief="flat",
                  activebackground="#1c2430", activeforeground=FG, font=cn, cursor="hand2",
                  padx=12, pady=4, borderwidth=0).pack(side="left", padx=(0, 10))

        tk.Label(row2, text="连接数", bg=CARD, fg=DIM, font=cn).pack(side="left")
        self.conn_box = ttk.Combobox(row2, textvariable=self.conn_var, width=16, state="readonly",
                                     values=["自动（按文件大小）", "4", "8", "12", "16", "24", "32", "48", "64"],
                                     font=cn)
        self.conn_box.pack(side="left", padx=8)

        # 按钮行
        row3 = tk.Frame(card, bg=CARD)
        row3.pack(fill="x", padx=14, pady=(4, 12))
        self.btn_start = self._button(row3, "开始下载", self.start, ACCENT, "#0d1117", bold=True, w=14)
        self.btn_start.pack(side="left")
        self.btn_pause = self._button(row3, "暂停", self.pause, PANEL, FG, w=8)
        self.btn_pause.pack(side="left", padx=8)
        self.btn_cancel = self._button(row3, "取消", self.cancel, PANEL, FG, w=8)
        self.btn_cancel.pack(side="left")
        self.btn_tray = self._button(row3, "后台下载", self._minimize_to_tray, PANEL, FG, w=11)
        self.btn_tray.pack(side="left", padx=8)
        self.btn_headers = self._button(row3, "请求头", self.edit_headers, PANEL, FG, w=10)
        self.btn_headers.pack(side="left", padx=8)
        self._sync_header_btn()
        self.btn_ext = self._button(row3, "扩展", self.edit_extension, PANEL, FG, w=10)
        self.btn_ext.pack(side="left", padx=8)
        self.btn_open = self._button(row3, "打开文件夹", self.open_dir, PANEL, FG, w=11)
        self.btn_open.pack(side="right")
        self.btn_clear = self._button(row3, "清空列表", self.clear, PANEL, FG, w=10)
        self.btn_clear.pack(side="right", padx=8)

        # 当前任务进度
        prog = tk.Frame(r, bg=BG)
        prog.pack(fill="x", padx=22, pady=(14, 4))
        self.cur_name = tk.Label(prog, text="等待任务", bg=BG, fg=FG,
                                 font=("Microsoft YaHei UI", 11, "bold"), anchor="w")
        self.cur_name.pack(fill="x")
        self.bar = ttk.Progressbar(prog, style="bar.Horizontal.TProgressbar", maximum=1000)
        self.bar.pack(fill="x", pady=(8, 4))
        line = tk.Frame(prog, bg=BG)
        line.pack(fill="x")
        self.stat_left = tk.Label(line, text="0 B / 0 B    0%", bg=BG, fg=DIM, font=cn)
        self.stat_left.pack(side="left")
        self.stat_right = tk.Label(line, text="剩余 --:--    连接 0", bg=BG, fg=DIM, font=cn)
        self.stat_right.pack(side="right")

        # 状态栏（先占底部，避免被扩展控件挤掉）
        self.statusbar = tk.Label(r, text="就绪 · 支持 http(s) 直链 / 磁力 / 种子文件", bg=PANEL, fg=DIM,
                                  anchor="w", font=("Microsoft YaHei UI", 9), padx=14, pady=6)
        self.statusbar.pack(fill="x", side="bottom")

        # 日志
        logf = tk.Frame(r, bg=BG)
        logf.pack(fill="x", side="bottom", padx=22, pady=(10, 8))
        self.log = tk.Text(logf, height=4, bg="#0a0e14", fg=DIM, relief="flat",
                           font=("Consolas", 9), padx=10, pady=6, wrap="word",
                           highlightthickness=1, highlightbackground=LINE, state="disabled")
        self.log.pack(side="left", fill="x", expand=True)
        lsb = tk.Scrollbar(logf, command=self.log.yview, width=10)
        lsb.pack(side="right", fill="y")
        self.log.configure(yscrollcommand=lsb.set)

        # 任务列表（吃掉剩余空间）
        mid2 = tk.Frame(r, bg=BG)
        mid2.pack(fill="both", expand=True, padx=22, pady=(10, 0))
        cols = ("idx", "name", "size", "progress", "speed", "status")
        self.tree = ttk.Treeview(mid2, columns=cols, show="headings", height=6, style="Treeview")
        for c, t, w, anchor in (
            ("idx", "#", 46, "center"),
            ("name", "文件", 330, "w"),
            ("size", "大小", 110, "e"),
            ("progress", "进度", 90, "e"),
            ("speed", "速度", 110, "e"),
            ("status", "状态", 130, "w"),
        ):
            self.tree.heading(c, text=t, anchor=anchor)
            self.tree.column(c, width=w, anchor=anchor, stretch=(c == "name"))
        self.tree.pack(side="left", fill="both", expand=True)
        tsc = tk.Scrollbar(mid2, command=self.tree.yview, width=10)
        tsc.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=tsc.set)
        self.tree.bind("<Double-1>", self._open_selected)

    def _button(self, parent, text, cmd, bg, fg, bold=False, w=10):
        return tk.Button(parent, text=text, command=cmd, bg=bg, fg=fg, relief="flat",
                         activebackground="#1c2430", activeforeground=FG, cursor="hand2",
                         font=("Microsoft YaHei UI", 10, "bold" if bold else "normal"),
                         padx=14, pady=6, width=w, borderwidth=0)

    # ---------------- 交互 ----------------
    def paste_clipboard(self):
        try:
            txt = self.root.clipboard_get()
        except tk.TclError:
            self._log("剪贴板里没有文本")
            return
        txt = (txt or "").strip()
        if not txt:
            return
        cur = self.url_text.get("1.0", "end").strip()
        self.url_text.delete("1.0", "end")
        self.url_text.insert("1.0", (cur + "\n" if cur else "") + txt)

    def browse(self):
        d = filedialog.askdirectory(initialdir=self.dir_var.get() or self._default_dir())
        if d:
            self.dir_var.set(os.path.normpath(d))

    def open_dir(self):
        d = self.dir_var.get()
        if os.path.isdir(d):
            os.startfile(d)  # noqa: S606
        else:
            messagebox.showwarning(APP_NAME, "保存目录不存在")

    def _open_selected(self, _evt=None):
        sel = self.tree.selection()
        if not sel:
            return
        t = self.tasks[int(self.tree.item(sel[0], "values")[0]) - 1]
        if t.down and t.down.dest_path and os.path.exists(t.down.dest_path):
            os.startfile(t.down.dest_path)  # noqa: S606

    def clear(self):
        if self.current:
            messagebox.showinfo(APP_NAME, "请先取消正在进行的任务")
            return
        self.tasks.clear()
        self._refresh_tree()
        self._save_tasks()

    def _conns(self) -> int:
        v = self.conn_var.get()
        return 0 if v.startswith("自动") else int(v)

    # ---------------- 自定义请求头 ----------------
    # ---------------- 浏览器扩展配对面板 ----------------
    def edit_extension(self):
        top = tk.Toplevel(self.root)
        top.title("浏览器扩展配对")
        top.configure(bg=BG)
        top.geometry("760x600")
        top.transient(self.root)

        addr_var = tk.StringVar(value=self._ext_addr_text())
        phone_var = tk.StringVar(value=self._phone_addr_text())
        public_var = tk.StringVar(value=self._public_addr_text())
        running = self.ext_server is not None

        tk.Label(top, text="浏览器扩展配对 / 手机遥控", bg=BG, fg=FG,
                 font=("Microsoft YaHei UI", 11, "bold"), anchor="w").pack(
            fill="x", padx=18, pady=(16, 2))
        tk.Label(top,
                 text="扩展在网盘页面拦截下载请求，把直链和 Cookie / Referer 自动推送到这里入队；"
                      "手机遥控端连同一个服务，可以看进度、加链接、暂停继续。",
                 bg=BG, fg=DIM, font=("Microsoft YaHei UI", 9), anchor="w",
                 justify="left", wraplength=710).pack(fill="x", padx=18, pady=(0, 10))

        info = tk.Label(top, text="", bg=BG, fg=DIM, font=("Microsoft YaHei UI", 9), anchor="w")
        info.pack(fill="x", padx=18)

        def copy(text, label):
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(text)
                info.configure(text=f"已复制{label}", fg=ACCENT)
            except tk.TclError:
                info.configure(text="复制失败，请手动选择复制", fg=WARN)

        def row(label, value, btn_label, copy_label):
            box = tk.Frame(top, bg=BG)
            box.pack(fill="x", padx=18, pady=6)
            tk.Label(box, text=label, bg=BG, fg=DIM, width=10, anchor="w",
                     font=("Microsoft YaHei UI", 10)).pack(side="left")
            ent = tk.Entry(box, bg="#0a0e14", fg=FG, relief="flat",
                           insertbackground=FG, font=("Consolas", 10))
            ent.pack(side="left", fill="x", expand=True, padx=(0, 8), ipady=5)
            is_var = isinstance(value, tk.StringVar)
            if is_var:
                ent.configure(textvariable=value, state="readonly")
            else:
                ent.insert(0, value)
                ent.configure(state="readonly")
            tk.Button(box, text=btn_label,
                      command=lambda: copy(value.get() if is_var else value, copy_label),
                      bg=PANEL, fg=FG, relief="flat", activebackground="#1c2430",
                      activeforeground=FG, cursor="hand2", padx=10, pady=4,
                      borderwidth=0, font=("Microsoft YaHei UI", 9)).pack(side="right")

        row("服务地址", addr_var, "复制地址", "服务地址")
        row("配对 token", self.ext_token, "复制 token", "token")
        row("手机连接地址", phone_var, "复制手机地址", "手机地址")
        row("公网地址", public_var, "复制公网地址", "公网地址")
        row("设备 ID", device_id(self.ext_token), "复制设备 ID", "设备 ID")

        proxy_var = tk.StringVar(value="检测中…")
        self._proxy_var = proxy_var
        row("本地代理", proxy_var, "复制", "本地代理")

        def _detect_proxy():
            proxy_var.set("检测中…")

            def work():
                try:
                    netproxy.clear_cache()
                    p = netproxy.detect(use_cache=False)
                    txt = p.label if p else "未检测到（直连公网）"
                except Exception as e:  # 探测失败不该拖垮界面
                    txt = f"检测失败：{e}"
                self.q.put(("proxy_info", txt))

            threading.Thread(target=work, daemon=True, name="tf-proxy-detect").start()

        # 打开面板先自动探一次，避免用户以为"没有代理选项"
        _detect_proxy()

        lan_box = tk.Frame(top, bg=BG)
        lan_box.pack(fill="x", padx=18, pady=(2, 4))
        lan_var = tk.BooleanVar(value=bool(self.ext_lan))

        def on_toggle_lan():
            self.ext_lan = bool(lan_var.get())
            self._save_cfg()
            self._restart_ext_server()
            addr_var.set(self._ext_addr_text())
            phone_var.set(self._phone_addr_text())
            info.configure(
                text=("已开启局域网访问，手机连同一 Wi-Fi 后用上面的手机地址" if self.ext_lan
                      else "已关闭局域网访问，服务只监听本机"),
                fg=ACCENT if self.ext_lan else DIM)

        tk.Checkbutton(lan_box, text="允许局域网访问（手机遥控端需要，需同一 Wi-Fi）",
                       variable=lan_var, command=on_toggle_lan, bg=BG, fg=FG,
                       selectcolor="#0a0e14", activebackground=BG, activeforeground=FG,
                       font=("Microsoft YaHei UI", 9), anchor="w").pack(side="left")
        tk.Label(lan_box, text="  ⚠ 开启后局域网内设备凭 token 可操作下载队列",
                 bg=BG, fg=WARN, font=("Microsoft YaHei UI", 8)).pack(side="left")

        tun_box = tk.Frame(top, bg=BG)
        tun_box.pack(fill="x", padx=18, pady=(2, 2))
        tun_var = tk.BooleanVar(value=bool(self.ext_tunnel))

        def on_toggle_tunnel():
            self.ext_tunnel = bool(tun_var.get())
            self._save_cfg()
            if self.ext_tunnel:
                self._start_tunnel()
                public_var.set(self._public_addr_text())
                info.configure(text="已开启公网隧道，几秒后拿到 https 地址即可复制给手机（任意网络可连）",
                               fg=ACCENT)
            else:
                self._stop_tunnel()
                public_var.set(self._public_addr_text())
                phone_var.set(self._phone_addr_text())
                info.configure(text="已关闭公网隧道，公网地址失效", fg=DIM)

        tk.Checkbutton(tun_box, text="开启公网隧道（云手机 / 外网都能连）",
                       variable=tun_var, command=on_toggle_tunnel, bg=BG, fg=FG,
                       selectcolor="#0a0e14", activebackground=BG, activeforeground=FG,
                       font=("Microsoft YaHei UI", 9), anchor="w").pack(side="left")

        prov_box = tk.Frame(top, bg=BG)
        prov_box.pack(fill="x", padx=18, pady=(0, 6))
        prov_var = tk.StringVar(value=self.ext_tunnel_provider)
        have_cf = find_cloudflared() is not None
        have_ssh = find_ssh() is not None

        def on_prov():
            self.ext_tunnel_provider = prov_var.get()
            self._save_cfg()
            if self.ext_tunnel:
                self._stop_tunnel_silent()
                self._start_tunnel()
                public_var.set(self._public_addr_text())
                info.configure(text=f"已切换通道：{self._provider_label()}", fg=ACCENT)

        tk.Label(prov_box, text="通道", bg=BG, fg=DIM, width=10, anchor="w",
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        for val, text, ok in (("auto", "自动优选", have_cf or have_ssh),
                             ("cloudflare", "Cloudflare", have_cf),
                             ("serveo", "Serveo", have_ssh),
                             ("serveo_proxy", "Serveo（代理）", have_ssh)):
            rb = tk.Radiobutton(prov_box, text=text, value=val, variable=prov_var,
                                command=on_prov, bg=BG, fg=FG if ok else DIM,
                                selectcolor="#0a0e14", activebackground=BG,
                                activeforeground=FG, font=("Microsoft YaHei UI", 9),
                                anchor="w")
            rb.pack(side="left", padx=(0, 10))
            if not ok:
                rb.configure(state="disabled")

        tk.Label(top, text="手机 App「设备列表」里点「扫描局域网」会自动发现这台电脑，"
                          "同一台电脑只填一次 token，以后直接点设备就连（有公网 IPv4/IPv6 时同样适用）",
                 bg=BG, fg=ACCENT, font=("Microsoft YaHei UI", 8), anchor="w",
                 justify="left", wraplength=710).pack(fill="x", padx=18, pady=(2, 0))
        tk.Label(top, text="自动优选 = Cloudflare 优先；连不上 Cloudflare / Serveo 直连超时时，"
                          "自动扫本机代理（Steam++ 26561、Clash 7890、v2rayN 10808 …）并改走代理；"
                          "两条都是 https 临时域名，重启会变；token 仍是唯一凭据",
                 bg=BG, fg=DIM, font=("Microsoft YaHei UI", 8), anchor="w",
                 justify="left", wraplength=710).pack(fill="x", padx=18, pady=(0, 2))
        tk.Label(top, text="临时域名，重启程序会变；token 仍是唯一凭据，地址泄露也进不来",
                 bg=BG, fg=WARN, font=("Microsoft YaHei UI", 8), anchor="w").pack(
            fill="x", padx=18, pady=(0, 4))

        def _tick():
            # 隧道域名是异步拿到的，面板开着时每秒同步一次显示
            try:
                if not top.winfo_exists():
                    return
                public_var.set(self._public_addr_text())
                phone_var.set(self._phone_addr_text())
                if self.tunnel_url and tun_var.get():
                    info.configure(text=f"公网地址已就绪：{self.tunnel_url}", fg=ACCENT)
                top.after(1000, _tick)
            except tk.TclError:
                pass

        top.after(1000, _tick)

        status = "运行中" if self.ext_server is not None else "未启动"
        sc = ACCENT if self.ext_server is not None else ERR
        tk.Label(top, text=f"接收服务：{status}    本次已推送 {self.ext_push_count} 次",
                 bg=BG, fg=sc, font=("Microsoft YaHei UI", 10, "bold"),
                 anchor="w").pack(fill="x", padx=18, pady=(6, 10))

        steps = (
            "浏览器扩展（Chrome / Edge）：\n"
            "1. 打开扩展管理页（chrome://extensions 或 edge://extensions），打开右上角「开发者模式」；\n"
            "2. 点「加载已解压的扩展程序」，选择源码目录下的 extension 文件夹；\n"
            "3. 点扩展图标，把上面的服务地址（127.0.0.1 那条）和 token 填进去并保存；\n"
            "4. 登录网盘网页，在页面上点下载，抓到的直链会自动进到本工具队列。\n\n"
            "手机遥控端：填「手机连接地址」和同一个 token 即可（手机与电脑同一 Wi-Fi）。\n"
            "云手机 / 外网：勾选「开启公网隧道」，通道选「自动优选」，几秒后出现 https 地址\n"
            "（Cloudflare 的 xxx.trycloudflare.com 或 Serveo 的 xxx.serveousercontent.com），\n"
            "把整条地址复制进 App，token 不变。临时域名，重启程序后会重新分配。\n"
            "手机 App 也支持自动发现：设备列表里点「扫描局域网」，同一网络下会列出这台电脑，\n"
            "第一次填 token 后即保存，以后点一下就重连；电脑有公网 IPv4/IPv6 时会自动改用公网地址。\n\n"
            "说明：token 只存在本机配置里；不开局域网时服务只监听 127.0.0.1，不对外暴露；\n"
            "网盘直链带签名时效，抓到后请尽快下载，过期需在页面重新点一次。"
        )
        tk.Label(top, text=steps, bg="#0a0e14", fg=DIM, justify="left", wraplength=710,
                 font=("Microsoft YaHei UI", 9), anchor="w", padx=12, pady=10).pack(
            fill="both", expand=True, padx=18, pady=(0, 16))

    def _sync_header_btn(self):
        n = len(self.extra_headers)
        if n:
            self.btn_headers.configure(text=f"请求头 ({n})", fg=ACCENT,
                                       font=("Microsoft YaHei UI", 10, "bold"))
        else:
            self.btn_headers.configure(text="请求头 (未填)", fg=WARN,
                                       font=("Microsoft YaHei UI", 10, "bold"))

    @staticmethod
    def _bduss_len(cookie: str) -> int | None:
        """取 Cookie 里 BDUSS 值的长度；没有就返回 None。真实的 BDUSS 一般 100 字符以上。"""
        for part in (cookie or "").split(";"):
            p = part.strip()
            if p.lower().startswith("bduss="):
                return len(p.split("=", 1)[1].strip())
        return None

    @staticmethod
    def _looks_like_headers(t: str) -> bool:
        """粗判一段文本是不是请求头或 cURL，用来决定要不要自动填进对话框。"""
        s = (t or "").strip()
        if not s:
            return False
        if s.lower().startswith("curl"):
            return True
        good = 0
        for line in s.splitlines():
            line = line.strip()
            if not line or ":" not in line:
                continue
            name = line.split(":", 1)[0].strip().rstrip("\\^").strip()
            if 0 < len(name) <= 45 and " " not in name and "/" not in name:
                good += 1
        return good >= 1

    def edit_headers(self):
        """手填 Key: Value，或直接粘贴浏览器 Copy as cURL。"""
        top = tk.Toplevel(self.root)
        top.title("自定义请求头")
        top.configure(bg=BG)
        top.geometry("820x560")
        top.transient(self.root)

        tk.Label(top, text="每行一个  Key: Value（最常用的是 Cookie、Referer、User-Agent）",
                 bg=BG, fg=FG, font=("Microsoft YaHei UI", 11, "bold"), anchor="w").pack(
            fill="x", padx=18, pady=(16, 2))
        tk.Label(top,
                 text="省事做法：浏览器打开该页面并登录 → F12 → Network（网络）→ 在页面上点一次下载 → "
                      "右键列表里那条文件请求 → Copy as cURL → 整段粘到下面 → 保存。"
                      "链接和 Cookie / Referer / User-Agent 会被自动拆好。",
                 bg=BG, fg=DIM, font=("Microsoft YaHei UI", 9), anchor="w",
                 justify="left", wraplength=770).pack(fill="x", padx=18, pady=(0, 8))

        txt = tk.Text(top, bg="#0a0e14", fg=FG, insertbackground=FG, relief="flat",
                      font=("Consolas", 10), wrap="word", padx=10, pady=8,
                      highlightthickness=1, highlightbackground=LINE, highlightcolor=BLUE)
        txt.pack(fill="both", expand=True, padx=18)
        if self.extra_headers:
            txt.insert("1.0", "\n".join(f"{k}: {v}" for k, v in self.extra_headers.items()))

        info = tk.Label(top, text="", bg=BG, fg=DIM, font=("Microsoft YaHei UI", 9),
                        anchor="w", justify="left", wraplength=770)
        info.pack(fill="x", padx=18, pady=(8, 0))

        cur = len(self.extra_headers)
        if cur:
            info.configure(text=f"当前生效：{cur} 项 —— 下载任务会带上这些请求头。", fg=ACCENT)
        else:
            info.configure(text="当前生效：0 项 —— 等于没设置，403 不会被解决。", fg=WARN)
            try:
                clip = (self.root.clipboard_get() or "").strip()
            except tk.TclError:
                clip = ""
            if self._looks_like_headers(clip):
                txt.insert("1.0", clip)
                info.configure(text="已从剪贴板读到内容并填进来了 —— 确认无误后点「保存」。", fg=BLUE)

        btns = tk.Frame(top, bg=BG)
        btns.pack(fill="x", padx=18, pady=12)

        def do_paste():
            try:
                t = (self.root.clipboard_get() or "").strip()
            except tk.TclError:
                info.configure(text="剪贴板里没有文本。先在浏览器里 Copy as cURL。", fg=WARN)
                return
            if not t:
                info.configure(text="剪贴板是空的。先在浏览器里 Copy as cURL。", fg=WARN)
                return
            txt.delete("1.0", "end")
            txt.insert("1.0", t)
            if t.lower().startswith("curl"):
                u, h = parse_curl(t)
                msg = f"已识别 cURL：{len(h)} 个请求头"
                if u:
                    msg += "（那条链接会同时填进主输入框）"
                info.configure(text=msg + "，点「保存」生效", fg=BLUE)
            else:
                info.configure(text=f"已粘贴 {len(t.splitlines())} 行，点「保存」生效", fg=BLUE)

        def do_clear():
            txt.delete("1.0", "end")
            info.configure(text="已清空。点「保存」才会真正移除全部请求头。", fg=DIM)

        def do_save():
            raw = txt.get("1.0", "end").strip()
            if not raw:
                if self.extra_headers:
                    if messagebox.askyesno(
                            APP_NAME,
                            f"框里是空的，点保存会清掉当前生效的 {len(self.extra_headers)} 个请求头。\n确定清空？"):
                        self.extra_headers = {}
                        self._sync_header_btn()
                        self._save_cfg()
                        self._log("请求头已清空：0 项")
                        top.destroy()
                    return
                info.configure(text="框里什么都没有，保存等于没设。先点「从剪贴板粘贴」，"
                                    "把 cURL 或 Cookie: BDUSS=… 粘进来。", fg=WARN)
                return

            if raw.lower().startswith("curl"):
                u, h = parse_curl(raw)
                if not h:
                    info.configure(text="这段 cURL 里没找到请求头 —— 多半没复制完整。"
                                        "要右键那条文件请求选 Copy as cURL，不是复制链接。", fg=WARN)
                    return
                new_h = dict(h)
                if u:
                    self.url_text.delete("1.0", "end")
                    self.url_text.insert("1.0", u)
            else:
                new_h = parse_header_lines(raw)
                if not new_h:
                    info.configure(text="没识别出请求头。格式必须是每行一个「头名: 值」，例如\n"
                                        "Cookie: BDUSS=xxxx; STOKEN=xxxx\n"
                                        "Referer: https://pan.baidu.com/", fg=WARN)
                    return

            self.extra_headers = new_h
            self._sync_header_btn()
            self._save_cfg()
            self._log("请求头已保存：" + f"{len(new_h)} 项（{'、'.join(new_h)}）")
            ck = next((v for k, v in new_h.items() if k.lower() == "cookie"), "")
            n_bd = self._bduss_len(ck)
            if n_bd is not None and n_bd < 30:
                self._log(f"警告：Cookie 里的 BDUSS 只有 {n_bd} 个字符，真实值一般 100 字符以上，"
                          "这条很可能是示例/占位值 —— 这样存下去仍然会 403")
                info.configure(text=f"注意：BDUSS 只有 {n_bd} 个字符，像是示例值（真实值通常 100+）。"
                                    "已保存，但八成还是 403。", fg=WARN)
            if any(k.lower() == "cookie" for k in new_h):
                self._log("Cookie 已带上。百度网盘直链的 UA 已自动设为 pan.baidu.com，不用手填")
            else:
                self._log("提醒：这批请求头里没有 Cookie，需要登录的站点仍会 403")
            top.destroy()

        for text, cmd in (("从剪贴板粘贴", do_paste), ("清空", do_clear)):
            tk.Button(btns, text=text, command=cmd, bg=PANEL, fg=FG, relief="flat",
                      activebackground="#1c2430", activeforeground=FG, cursor="hand2",
                      font=("Microsoft YaHei UI", 10), padx=14, pady=6,
                      borderwidth=0).pack(side="left", padx=(0, 8))
        tk.Button(btns, text="保存", command=do_save, bg=ACCENT, fg="#0d1117", relief="flat",
                  activebackground="#2ea043", activeforeground="#0d1117", cursor="hand2",
                  font=("Microsoft YaHei UI", 10, "bold"), padx=20, pady=6,
                  borderwidth=0).pack(side="right")
        tk.Button(btns, text="取消", command=top.destroy, bg=PANEL, fg=FG, relief="flat",
                  activebackground="#1c2430", activeforeground=FG, cursor="hand2",
                  font=("Microsoft YaHei UI", 10), padx=14, pady=6,
                  borderwidth=0).pack(side="right", padx=8)

    def _headers(self) -> dict:
        return dict(self.extra_headers)

    def start(self):
        if self.worker and self.worker.is_alive():
            self._log("当前任务仍在运行，已忽略新的开始请求")
            return
        raw = self.url_text.get("1.0", "end").strip()
        if not raw:
            try:
                raw = (self.root.clipboard_get() or "").strip()
            except tk.TclError:
                raw = ""
            if raw:
                self.url_text.insert("1.0", raw)
        items = self._parse_items(raw)
        if not items:
            messagebox.showwarning(APP_NAME,
                                   "请先粘贴 http(s) 直链、磁力链接，或 .torrent 文件路径（每行一个）")
            return
        d = self.dir_var.get().strip()
        if not os.path.isdir(d):
            messagebox.showwarning(APP_NAME, "保存目录无效，请重新选择")
            return

        added = 0
        for kind, val in items:
            if kind in ("netdisk", "client"):
                self._handoff(kind, val)
                continue
            if kind == "bad":
                self._log(f"跳过：{val}")
                continue
            if any(t.url == val and t.status in ("排队中", "下载中", "已暂停") for t in self.tasks):
                continue
            self.tasks.append(Task(val, kind, d))
            added += 1
        self.url_text.delete("1.0", "end")
        self._refresh_tree()
        self._save_tasks()
        if added:
            self._kick_queue()
            self.statusbar.configure(text=f"队列共 {len(self.tasks)} 个任务")
        else:
            self.statusbar.configure(text="没有可加入队列的直链任务")

    def _parse_items(self, raw: str) -> list[tuple[str, str]]:
        """逐行识别链接类型，返回 [(kind, value)]；整段 cURL 会顺手拆出链接和请求头。"""
        raw = (raw or "").strip()
        out = []
        if raw.lower().startswith("curl"):
            u, h = parse_curl(raw)
            if h:
                self.extra_headers = {**self.extra_headers, **h}
                self._sync_header_btn()
                self._save_cfg()
                self._log(f"从 cURL 里提取了 {len(h)} 个请求头（Cookie/Referer 等）")
            if u:
                out.append(classify_link(u))
            if out:
                return out
        for line in raw.splitlines():
            s = line.strip()
            if not s:
                continue
            kind, val = classify_link(s)
            out.append((kind, val))
        return out

    def _handoff(self, kind: str, val: str):
        """网盘分享页 / 客户端协议不能当直链下，交给浏览器或客户端处理。"""
        if kind == "client":
            self._log(f"客户端协议链接，交给系统客户端：{val[:70]}")
            try:
                os.startfile(val)  # noqa: S606
                self.statusbar.configure(text="已交给网盘客户端处理")
            except OSError:
                messagebox.showinfo(APP_NAME,
                                    "系统里没有能打开这个协议的程序。\n"
                                    "请先安装对应网盘客户端，再从网页版点“下载”让它接管。")
            return

        self._log("检测到网盘分享页：网页端只调客户端、不签发直链")
        if messagebox.askyesno(
                APP_NAME,
                "这是网盘分享页，网页端现在只肯调客户端、不给直链。\n\n"
                "用默认浏览器打开它，在页面上点“下载”让客户端接管？\n"
                "（下完之后本工具仍可用于有直链的站点）"):
            try:
                os.startfile(val)  # noqa: S606
                self.statusbar.configure(text="已打开网盘分享页，请在页面点“下载”")
            except Exception as e:
                messagebox.showwarning(APP_NAME, f"打开浏览器失败：{e}")

    def pause(self):
        cur = self.current
        if not cur or not cur.down:
            return
        if cur.down.status in ("running", "probing"):
            cur.down.pause()
            self._log("已请求暂停，等待当前数据块落地…")
        elif cur.down.status in ("paused", "error"):
            # 继续：把任务放回队列，用 .part 断点接上
            cur.down.status = "idle"
            cur.status = "排队中"
            self._log("继续下载（沿用断点）")
            self._kick_queue()
        self._refresh_tree()
        self._save_tasks()

    def _kick_queue(self):
        if not self.worker or not self.worker.is_alive():
            self.worker = threading.Thread(target=self._run_queue, daemon=True)
            self.worker.start()

    def cancel(self):
        if self.current and self.current.down:
            self.current.down.cancel()
            self._log("已请求取消，正在清理…")
        self.stop_flag.set()
        for t in self.tasks:
            if t.status in ("排队中", "已暂停"):
                t.status = "已取消"
        self._refresh_tree()
        self._save_tasks()

    # ---------------- 队列执行 ----------------
    def _run_queue(self):
        self.stop_flag.clear()
        while True:
            if self.stop_flag.is_set():
                break
            nxt = next((t for t in self.tasks if t.status == "排队中"), None)
            if nxt is None:
                break
            self.current = nxt
            nxt.status = "下载中"
            if nxt.down is None:
                if nxt.kind == "bt":
                    if BtDownloader is None:
                        nxt.status = "失败：BT 引擎缺失（" + _BT_IMPORT_ERR + "）"
                        nxt.error = nxt.status
                        self.current = None
                        self.q.put(("task", nxt))
                        continue
                    nxt.down = BtDownloader(
                        nxt.url, nxt.dir or self.dir_var.get(), connections=self._conns(),
                        sink=lambda lvl, txt: self.q.put(("log", txt)))
                else:
                    hdrs = nxt.headers or self._headers()
                    if hdrs:
                        self.q.put(("log", "本次任务请求头：" + "、".join(hdrs)))
                    else:
                        self.q.put(("log", "本次任务未设请求头 —— 需要登录/防盗链的站点必然 403"))
                    nxt.down = Downloader(
                        nxt.url, nxt.dir or self.dir_var.get(), connections=self._conns(),
                        sink=lambda lvl, txt: self.q.put(("log", txt)),
                        headers=hdrs)
            d = nxt.down
            try:
                d.run()
            except Exception as e:
                nxt.error = str(e)
            nxt.total = d.total or nxt.total
            nxt.done = d.done
            nxt.name = d.filename or nxt.name
            nxt.speed = 0
            if d.status == "done":
                nxt.status = "已完成"
                nxt.done = nxt.total
            elif d.status == "paused":
                nxt.status = "已暂停"
            elif d.status == "cancelled":
                nxt.status = "已取消"
                for p in (d.part_path, d.meta_path):
                    if p and os.path.exists(p):
                        try:
                            os.remove(p)
                        except OSError:
                            pass
            else:
                nxt.status = "失败：" + (d.message or "未知错误")
            self.q.put(("task", nxt))
        if self.current and self.current.down and self.current.down.status == "paused":
            # 暂停时保留 current：按钮才能变成“继续”，后面的任务也不会插队开始
            self.q.put(("idle", None))
        else:
            self.current = None
            self.q.put(("idle", None))

    # ---------------- 刷新 ----------------
    def _poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "task":
                    self._refresh_tree()
                    self._save_tasks()
                elif kind == "push":
                    self._enqueue_external(payload)
                elif kind == "tunnel_url":
                    self.tunnel_url = str(payload or "")
                    self._save_cfg()
                    chan = self.tunnel.channel_text if self.tunnel is not None else ""
                    self._log(f"公网地址已就绪（{chan or self._provider_label()}）：{self.tunnel_url}"
                              "（手机/云手机用它连，token 不变）")
                elif kind == "tunnel_exit":
                    if self.ext_tunnel and not self._exiting:
                        self._log(f"公网隧道已退出（code={payload}），可在「扩展」面板重新开启")
                elif kind == "proxy_info":
                    var = getattr(self, "_proxy_var", None)
                    if var is not None:
                        try:
                            var.set(str(payload))
                        except tk.TclError:
                            pass
                elif kind == "remote":
                    fn, box = payload
                    try:
                        box["value"] = fn()
                    except Exception as e:
                        box["error"] = e
                    finally:
                        box["done"].set()
                elif kind == "idle":
                    if self.current is None:
                        self.bar.configure(value=0)
                        self.stat_left.configure(text="空闲")
                        self.stat_right.configure(text="剩余 --:--    连接 0")
                        self.speed_big.configure(text="0.00 MB/s", fg=ACCENT)
        except queue.Empty:
            pass

        cur = self.current
        if cur and cur.down and cur.down.status in ("running", "probing"):
            d = cur.down
            cur.done = d.done
            cur.total = d.total or cur.total
            cur.speed = d.speed
            total = cur.total
            done = cur.done
            pct = (done / total * 100) if total else 0
            self.bar.configure(value=int(pct * 10))
            self.cur_name.configure(text=d.filename or self._display_name(cur))
            if cur.kind == "bt" and total == 0:
                self.bar.configure(value=0)
                self.stat_left.configure(text="正在从 peer 获取种子元数据…")
                self.stat_right.configure(
                    text=f"连接 {d.active_conns} 个 peer    瞬时 {fmt_speed(d.speed)}")
            else:
                self.stat_left.configure(text=f"{fmt_size(done)} / {fmt_size(total)}    {pct:.1f}%")
                eta = (total - done) / d.speed if d.speed > 0 else -1
                self.stat_right.configure(
                    text=f"剩余 {fmt_eta(eta)}    连接 {d.active_conns}    瞬时 {fmt_speed(d.speed)}")
            self.speed_big.configure(text=fmt_speed(d.speed), fg=ACCENT)
            self.btn_pause.configure(text="暂停")
            idx = self.tasks.index(cur) + 1
            if self.tree.exists(str(idx)):
                self.tree.item(str(idx), values=self._row(cur))
        elif cur:
            self.cur_name.configure(text=self._display_name(cur))
            if cur.total:
                pct = (cur.done / cur.total * 100) if cur.total else 0
                self.bar.configure(value=int(pct * 10))
                self.stat_left.configure(
                    text=f"{fmt_size(cur.done)} / {fmt_size(cur.total)}    {pct:.1f}%")
            else:
                self.stat_left.configure(text=f"{fmt_size(cur.done)} / -")
            self.stat_right.configure(text=f"状态：{cur.status}")
            self.speed_big.configure(text="0.00 MB/s", fg=DIM)
            self.btn_pause.configure(text="继续" if cur.status == "已暂停" else "暂停")
            idx = self.tasks.index(cur) + 1
            if self.tree.exists(str(idx)):
                self.tree.item(str(idx), values=self._row(cur))
        else:
            self.btn_pause.configure(text="暂停")
            if not any(t.status == "下载中" for t in self.tasks):
                self.speed_big.configure(text="0.00 MB/s", fg=DIM)

        self._refresh_tray_tip()
        if self._hidden and self.tray is not None:
            if self._has_active_task():
                self._idle_notified = False
            elif self.tasks and not self._idle_notified:
                try:
                    self.tray.notify("队列任务已结束，单击图标查看结果。", APP_NAME)
                except Exception:
                    pass
                self._idle_notified = True

        if time.time() - self._last_task_save >= 2:
            self._last_task_save = time.time()
            self._save_tasks()

        self.root.after(120, self._poll)

    def _display_name(self, t: Task) -> str:
        """列表/标题行显示的名字：BT 用种子里的文件名，磁力取 dn，其余取 URL 末段。"""
        if t.name:
            return t.name
        if t.down is not None and getattr(t.down, "filename", ""):
            return t.down.filename
        low = t.url.lower()
        if low.startswith("magnet:"):
            for part in t.url.split("&"):
                if part.lower().startswith("dn="):
                    return urllib.parse.unquote(part[3:]) or "磁力任务"
            return "磁力任务 " + t.url[20:32]
        return t.url.rstrip("/").split("/")[-1] or t.url[:60]

    def _row(self, t: Task):
        pct = (t.done / t.total * 100) if t.total else 0
        return (
            self.tasks.index(t) + 1,
            self._display_name(t)[:60],
            fmt_size(t.total) if t.total else "-",
            f"{pct:.1f}%",
            fmt_speed(t.speed) if t.speed else "-",
            t.status,
        )

    def _refresh_tree(self):
        self.tree.delete(*self.tree.get_children())
        for i, t in enumerate(self.tasks, 1):
            self.tree.insert("", "end", iid=str(i), values=self._row(t))

    def _log(self, text: str):
        t = time.strftime("%H:%M:%S")
        self.log.configure(state="normal")
        self.log.insert("end", f"[{t}] {text}\n")
        self.log.see("end")
        self.log.configure(state="disabled")


def main():
    root = tk.Tk()
    app = App(root)
    args = [a for a in sys.argv[1:]
            if a.lower().startswith(("http://", "https://", "magnet:", "thunder://"))]
    if args:
        app.url_text.insert("1.0", "\n".join(args))
    try:
        root.mainloop()
    finally:
        if getattr(app, "tray", None) is not None:
            try:
                app.tray.stop()
            except Exception:
                pass


if __name__ == "__main__":
    main()

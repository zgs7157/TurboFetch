"""公网隧道：给手机 / 云手机一个能从任意网络访问的 https 地址。

两条通道，都不需要注册账号：

1. Cloudflare quick tunnel（cloudflared.exe）
   → https://xxx.trycloudflare.com
   速度最好，但部分网络（例如国内部分宽带/机房）连不上 api.trycloudflare.com，
   连不上时自动回退到下面这条。
2. Serveo（系统自带 ssh.exe，Windows 10/11 默认就有）
   → https://xxx.serveousercontent.com
   国内基本可达；免费隧道由服务端随机分配域名，断开就失效。

两者都是临时域名，程序重启后地址会变，所以界面要给一键复制。
token 仍然是唯一鉴权手段，公网地址泄露也进不去。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time

PROVIDER_AUTO = "auto"
PROVIDER_CF = "cloudflare"
PROVIDER_SERVEO = "serveo"

CF_EXE = "cloudflared.exe" if os.name == "nt" else "cloudflared"
# 注意排掉 api.trycloudflare.com：cloudflared 的日志里会打印这个 API 域名
CF_URL_RE = re.compile(r"https://(?!api\.)[a-z0-9][a-z0-9-]*\.trycloudflare\.com")
SERVEO_URL_RE = re.compile(r"https://[a-z0-9][a-z0-9-]*\.serveousercontent\.com")

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def app_dir() -> str:
    """打包后取 exe 所在目录，源码运行时取项目根目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def find_cloudflared() -> str | None:
    cand = os.path.join(app_dir(), CF_EXE)
    if os.path.isfile(cand):
        return cand
    return shutil.which("cloudflared")


def find_ssh() -> str | None:
    cand = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                        "System32", "OpenSSH", "ssh.exe")
    if os.path.isfile(cand):
        return cand
    return shutil.which("ssh")


class Tunnel:
    """对外只暴露 start/stop/running/url/provider_used，内部按通道起子进程。"""

    def __init__(self, port: int, provider: str = PROVIDER_AUTO,
                 on_url=None, on_log=None, on_exit=None):
        self.port = int(port)
        self.provider = provider or PROVIDER_AUTO
        self.on_url = on_url
        self.on_log = on_log
        self.on_exit = on_exit
        self.url = ""
        self.provider_used = ""
        self.proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._supervisor: threading.Thread | None = None
        self._stopping = False
        self._lock = threading.Lock()

    # ---------------- 对外 ----------------
    def start(self) -> bool:
        if self.proc is not None:
            return True
        self._stopping = False
        self.url = ""
        self.provider_used = ""
        self._supervisor = threading.Thread(target=self._boot, daemon=True,
                                            name="tf-tunnel-boot")
        self._supervisor.start()
        return True

    def stop(self):
        self._stopping = True
        self.url = ""
        with self._lock:
            self._kill_current()

    @property
    def running(self) -> bool:
        p = self.proc
        return p is not None and p.poll() is None

    @property
    def channel_text(self) -> str:
        if self.provider_used == PROVIDER_CF:
            return "Cloudflare"
        if self.provider_used == PROVIDER_SERVEO:
            return "Serveo"
        return ""

    # ---------------- 内部 ----------------
    def _boot(self):
        order = [PROVIDER_CF, PROVIDER_SERVEO] if self.provider == PROVIDER_AUTO \
            else [self.provider]
        for idx, prov in enumerate(order):
            if self._stopping:
                return
            ok = self._try(prov, fallback=idx < len(order) - 1)
            if ok or self._stopping:
                return
            self._log("这条通道不通，换下一条…")

    def _try(self, provider: str, fallback: bool) -> bool:
        args, finder, rex, label = self._cmd_for(provider)
        if not args:
            self._log(f"{label} 不可用：没找到 {finder}")
            return False
        exe = finder
        self._log(f"正在用 {label} 申请公网地址…")
        try:
            with self._lock:
                self.proc = subprocess.Popen(
                    args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                    errors="replace", bufsize=1, creationflags=NO_WINDOW)
        except Exception as e:
            self._log(f"{label} 启动失败：{e}")
            self.proc = None
            return False
        self.provider_used = provider
        self._thread = threading.Thread(target=self._pump, args=(rex, label),
                                        daemon=True, name="tf-tunnel-pump")
        self._thread.start()

        # 等地址：25 秒拿不到就判定不通
        deadline = time.time() + 25
        while time.time() < deadline:
            if self._stopping:
                return True
            if self.url:
                return True
            p = self.proc
            if p is None or p.poll() is not None:
                break
            time.sleep(0.3)
        if self.url:
            return True
        self._log(f"{label} 没拿到地址")
        with self._lock:
            self._kill_current()
        return False

    def _cmd_for(self, provider: str):
        if provider == PROVIDER_CF:
            exe = find_cloudflared()
            if not exe:
                return None, CF_EXE, CF_URL_RE, "Cloudflare"
            return ([exe, "tunnel", "--url", f"http://127.0.0.1:{self.port}",
                     "--no-autoupdate", "--loglevel", "info"],
                    CF_EXE, CF_URL_RE, "Cloudflare")
        exe = find_ssh()
        if not exe:
            return None, "ssh.exe", SERVEO_URL_RE, "Serveo"
        return ([exe, "-F", "none",
                 "-o", "StrictHostKeyChecking=no",
                 "-o", "UserKnownHostsFile=NUL",
                 "-o", "ServerAliveInterval=15",
                 "-o", "ServerAliveCountMax=3",
                 "-o", "ExitOnForwardFailure=yes",
                 "-R", f"80:127.0.0.1:{self.port}", "serveo.net"],
                "ssh.exe", SERVEO_URL_RE, "Serveo")

    def _pump(self, rex, label: str):
        p = self.proc
        if p is None or p.stdout is None:
            return
        for line in p.stdout:
            line = (line or "").strip()
            if not line:
                continue
            if self._stopping:
                break
            m = rex.search(line)
            if m:
                if m.group(0) != self.url:
                    self.url = m.group(0)
                    if self.on_url:
                        self.on_url(self.url)
                continue
            low = line.lower()
            if "error" in low or "failed" in low or "warning" in low:
                self._log(f"{label}：{line[:160]}")
        # 只有"当前这条通道"意外退出才算真退出；切换通道时被主动杀掉的进程不报
        if self.proc is p and not self._stopping and self.on_exit:
            self.on_exit(p.returncode)

    def _kill_current(self):
        p, self.proc = self.proc, None
        if p is None:
            return
        try:
            p.terminate()
            try:
                p.wait(timeout=5)
            except Exception:
                p.kill()
        except Exception:
            pass

    def _log(self, msg: str):
        if self.on_log:
            self.on_log(msg)
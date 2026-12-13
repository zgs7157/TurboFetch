"""公网隧道：给手机 / 云手机一个能从任意网络访问的 https 地址。

三条路径，都不需要注册账号：

1. Cloudflare quick tunnel（cloudflared.exe）
   → https://xxx.trycloudflare.com
   速度最好，但部分网络（国内部分宽带/机房）连不上 api.trycloudflare.com。
   cloudflared 自己不吃 HTTP 代理，所以只走直连；直连探测不通就直接跳过。
2. Serveo 直连（系统自带 ssh.exe，Windows 10/11 默认就有）
   → https://xxx.serveousercontent.com
   先试 22 端口，22 被封就换 443。
3. Serveo 经本地代理
   直连 serveo 22/443 都超时时，自动扫本机常见代理端口
   （Steam++/Watt Toolkit 26561、Clash 7890/7897、v2rayN 10808/10809 …），
   用进程内 TCP 中转把 ssh 塞进代理，再连 serveo。整条链路不需要外部 nc。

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

import netproxy

PROVIDER_AUTO = "auto"
PROVIDER_CF = "cloudflare"
PROVIDER_SERVEO = "serveo"
PROVIDER_SERVEO_PROXY = "serveo_proxy"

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
        self.proxy_label = ""
        self.proc: subprocess.Popen | None = None
        self._relay: netproxy.LocalRelay | None = None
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
        self.proxy_label = ""
        self._supervisor = threading.Thread(target=self._boot, daemon=True,
                                            name="tf-tunnel-boot")
        self._supervisor.start()
        return True

    def stop(self):
        self._stopping = True
        self.url = ""
        with self._lock:
            self._kill_current()
        self._stop_relay()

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
        if self.provider_used == PROVIDER_SERVEO_PROXY:
            return "Serveo（经本地代理）"
        return ""

    # ---------------- 内部 ----------------
    def _boot(self):
        if self.provider == PROVIDER_CF:
            plan = [PROVIDER_CF]
        elif self.provider == PROVIDER_SERVEO:
            plan = [PROVIDER_SERVEO]
        elif self.provider == PROVIDER_SERVEO_PROXY:
            plan = [PROVIDER_SERVEO_PROXY]
        else:
            plan = [PROVIDER_CF, PROVIDER_SERVEO, PROVIDER_SERVEO_PROXY]

        for idx, prov in enumerate(plan):
            if self._stopping:
                return
            if self._try(prov):
                return
            if self._stopping:
                return
            if idx < len(plan) - 1:
                self._log("这条通道不通，换下一条…")

    def _try(self, provider: str) -> bool:
        if provider == PROVIDER_CF:
            return self._try_cloudflare()
        if provider == PROVIDER_SERVEO:
            return self._try_serveo_direct()
        return self._try_serveo_proxy()

    # ---- Cloudflare：只直连 ----
    def _try_cloudflare(self) -> bool:
        exe = find_cloudflared()
        if not exe:
            self._log(f"Cloudflare 不可用：没找到 {CF_EXE}")
            return False
        if not netproxy.probe("api.trycloudflare.com", 443, timeout=4.0):
            self._log("直连 api.trycloudflare.com:443 超时；cloudflared 不支持代理，跳过 Cloudflare")
            return False
        args = [exe, "tunnel", "--url", f"http://127.0.0.1:{self.port}",
                "--no-autoupdate", "--loglevel", "info"]
        return self._run(args, CF_URL_RE, "Cloudflare", PROVIDER_CF, 25)

    # ---- Serveo：直连 ----
    def _try_serveo_direct(self) -> bool:
        exe = find_ssh()
        if not exe:
            self._log("Serveo 不可用：没找到 ssh.exe")
            return False
        port = 0
        for p in (22, 443):
            if netproxy.probe("serveo.net", p, timeout=4.0):
                port = p
                break
        if not port:
            self._log("直连 serveo.net 的 22 / 443 都超时，改走本地代理")
            return False
        self._log(f"Serveo 直连端口 {port}")
        args = self._ssh_args(exe, "serveo.net", port)
        return self._run(args, SERVEO_URL_RE, "Serveo", PROVIDER_SERVEO, 30)

    # ---- Serveo：经本地代理 ----
    def _try_serveo_proxy(self) -> bool:
        exe = find_ssh()
        if not exe:
            self._log("Serveo（代理）不可用：没找到 ssh.exe")
            return False
        self._log("正在检测本机代理（Steam++ / Clash / v2rayN …）…")
        proxy = netproxy.detect()
        if proxy is None:
            self._log("没检测到可用的本地代理，直连也不通，公网隧道开不起来")
            return False
        self.proxy_label = proxy.label
        self._log(f"检测到本地代理 {proxy.label}，经它连 Serveo")
        for tport in (22, 443):
            relay = netproxy.LocalRelay("serveo.net", tport, proxy, on_log=self._log)
            try:
                lport = relay.start()
            except OSError as e:
                self._log(f"代理中转启动失败：{e}")
                return False
            args = self._ssh_args(exe, "127.0.0.1", lport)
            ok = self._run(args, SERVEO_URL_RE, "Serveo（代理）",
                           PROVIDER_SERVEO_PROXY, 30)
            if ok:
                self._relay = relay
                return True
            relay.stop()
            self._log(f"经代理连 serveo:{tport} 失败，换端口再试")
        return False

    def _ssh_args(self, exe: str, host: str, port: int) -> list[str]:
        return [exe, "-F", "none",
                "-p", str(port),
                "-o", "StrictHostKeyChecking=no",
                "-o", "UserKnownHostsFile=NUL",
                "-o", "ServerAliveInterval=15",
                "-o", "ServerAliveCountMax=3",
                "-o", "ExitOnForwardFailure=yes",
                "-R", f"80:127.0.0.1:{self.port}", host]

    def _run(self, args, rex, label: str, provider: str, wait: int) -> bool:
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

        deadline = time.time() + wait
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

    def _stop_relay(self):
        relay, self._relay = self._relay, None
        if relay is not None:
            try:
                relay.stop()
            except Exception:
                pass

    def _log(self, msg: str):
        if self.on_log:
            self.on_log(msg)
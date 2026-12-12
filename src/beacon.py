"""设备发现信标：让同一局域网（或能直连公网地址）的手机不用手填 URL。

两件事：
1. 每 5 秒向 UDP 47812 广播一次自己的信息：设备名、端口、局域网 IPv4、
   全局 IPv6、公网 IPv4（能查到的话）、设备 ID。
   —— 设备 ID 是 token 的 sha256 前 10 位，用来让手机认出"这台就是配过对的那台"，
      本身不能用来认证，token 全程不广播。
2. 同时监听 47812，收到 {"app":"TurboFetch","q":"discover"} 就单播回一次，
   手机扫码/进设备页时不必等满一个广播周期。
"""
from __future__ import annotations

import hashlib
import json
import socket
import threading
import time

BEACON_PORT = 47812
BROADCAST_INTERVAL = 5.0
QUERY = b'{"app":"TurboFetch","q":"discover"}'


def device_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:10]


def _is_global_ipv6(addr: str) -> bool:
    low = addr.lower()
    if "%" in low:
        low = low.split("%", 1)[0]
    if low.startswith(("fe80", "::1", "fc", "fd")):
        return False
    return low.startswith("2") or low.startswith("3")  # 2000::/3 全局单播


def local_ipv4() -> list[str]:
    ips: list[str] = []
    # 主出口地址（不会真的发包）
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 53))
        ips.append(s.getsockname()[0])
    except Exception:
        pass
    finally:
        try:
            s.close()
        except Exception:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith(("127.", "169.254.")):
                ips.append(ip)
    except Exception:
        pass
    out: list[str] = []
    for ip in ips:
        if ip not in out and not ip.startswith(("127.", "169.254.")):
            out.append(ip)
    return out


def global_ipv6() -> list[str]:
    out: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6):
            ip = info[4][0]
            if _is_global_ipv6(ip) and ip not in out:
                out.append(ip)
    except Exception:
        pass
    return out


def public_ipv4(timeout: float = 4.0) -> str:
    """查公网 IPv4；查不到就返回空串（不重试、不抛异常）。"""
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for url in ("http://ip.3322.net/", "https://api.ipify.org"):
        try:
            with opener.open(url, timeout=timeout) as r:
                txt = r.read(64).decode("utf-8", "replace").strip()
            parts = txt.replace("\n", " ").split()
            for p in parts:
                if p.count(".") == 3 and all(x.isdigit() for x in p.split(".")):
                    return p
        except Exception:
            continue
    return ""


class Beacon:
    """后台广播 + 应答发现请求。"""

    def __init__(self, port: int, token: str, lan: bool = True,
                 name: str | None = None, on_log=None):
        self.port = int(port)
        self.token = token
        self.lan = lan
        self.name = name or socket.gethostname()
        self.on_log = on_log
        self.did = device_id(token)
        self.wan = ""
        self._stop = threading.Event()
        self._socket: socket.socket | None = None
        self._threads: list[threading.Thread] = []

    # ---- 对外 ----
    def start(self):
        if self._socket is not None:
            return
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind(("0.0.0.0", BEACON_PORT))
            s.settimeout(1.0)
            self._socket = s
        except Exception as e:
            self._log(f"设备发现信标启动失败：{e}")
            return
        self._stop.clear()
        for fn, nm in ((self._broadcast_loop, "tf-beacon-tx"),
                       (self._listen_loop, "tf-beacon-rx"),
                       (self._wan_loop, "tf-beacon-wan")):
            t = threading.Thread(target=fn, daemon=True, name=nm)
            t.start()
            self._threads.append(t)

    def stop(self):
        self._stop.set()
        s, self._socket = self._socket, None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
        self._threads.clear()

    def payload(self) -> dict:
        v4 = local_ipv4()
        wan = self.wan
        if wan and wan not in v4:
            v4 = v4 + [wan]
        return {"app": "TurboFetch", "v": 1, "name": self.name, "did": self.did,
                "port": self.port, "lan": bool(self.lan),
                "ipv4": v4, "ipv6": global_ipv6()}

    # ---- 内部 ----
    def _broadcast_loop(self):
        while not self._stop.is_set():
            s = self._socket
            if s is None:
                return
            try:
                data = json.dumps(self.payload(), ensure_ascii=False).encode("utf-8")
                s.sendto(data, ("255.255.255.255", BEACON_PORT))
            except Exception:
                pass
            self._stop.wait(BROADCAST_INTERVAL)

    def _listen_loop(self):
        while not self._stop.is_set():
            s = self._socket
            if s is None:
                return
            try:
                data, addr = s.recvfrom(2048)
            except socket.timeout:
                continue
            except Exception:
                return
            try:
                msg = json.loads(data.decode("utf-8", "replace"))
            except Exception:
                continue
            if msg.get("q") != "discover" or msg.get("app") != "TurboFetch":
                continue
            try:
                # 直接回到请求方端口：手机是在同一个 socket 上收，测试脚本也能用临时端口收
                s.sendto(json.dumps(self.payload(), ensure_ascii=False).encode("utf-8"), addr)
            except Exception:
                pass

    def _wan_loop(self):
        # 公网 IPv4 变化很慢，10 分钟查一次足够
        while not self._stop.is_set():
            ip = public_ipv4()
            if ip:
                self.wan = ip
            self._stop.wait(600)

    def _log(self, msg: str):
        if self.on_log:
            self.on_log(msg)
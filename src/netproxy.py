"""本地代理探测与 TCP 中转。

很多国内网络需要挂本地代理（Steam++ / Watt Toolkit、Clash、v2rayN 等）才能
访问 Cloudflare API 或 serveo。ssh.exe 虽然支持 ProxyCommand，但在 Windows 上
拼一条带引号的命令行太容易翻车，所以这里自己在进程内起一个本地监听端口：
ssh 连 127.0.0.1:随机端口 → 我们把字节流用 HTTP CONNECT 塞进本地代理 →
到达 serveo.net:22。整条链路不依赖外部 nc / corkscrew。

对外三个函数：
  detect()       扫常见本地代理端口 + 系统/环境变量代理，返回可用的 Proxy 或 None
  probe(host,p)  直连 TCP 探测（几秒超时，用来判断"要不要走代理"）
  LocalRelay     本地端口 → 代理 → 目标的单跳中转，start() 返回本地端口号
"""
from __future__ import annotations

import os
import select
import socket
import threading
import time

# 常见本地代理端口：Steam++/Watt Toolkit 26561、Clash 7890/7897/7891、
# v2rayN 10808/10809、Surge 6152、Fiddler/Charles 8888、通用 8080/1080
COMMON_PORTS = (26561, 7890, 7897, 7891, 10809, 10808, 1080, 8889, 6152, 8888, 8080, 3128)

_CACHE = {"at": 0.0, "proxy": None, "checked": False}
_CACHE_TTL = 60.0
_LOCK = threading.Lock()


class Proxy:
    __slots__ = ("host", "port", "source")

    def __init__(self, host: str, port: int, source: str = ""):
        self.host = host
        self.port = int(port)
        self.source = source

    @property
    def label(self) -> str:
        src = f"（{self.source}）" if self.source else ""
        return f"{self.host}:{self.port}{src}"

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"Proxy({self.host}:{self.port})"


def probe(host: str, port: int, timeout: float = 4.0) -> bool:
    """直连 TCP 是否通。DNS 失败、超时、被拒都算不通。"""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _parse_proxy_url(url: str) -> Proxy | None:
    if not url:
        return None
    raw = url.strip()
    if "://" not in raw:
        raw = "http://" + raw
    scheme, rest = raw.split("://", 1)
    if scheme.lower() not in ("http", "https"):
        return None  # socks 不支持（CONNECT 语义不同）
    rest = rest.split("/", 1)[0]
    if "@" in rest:  # 去掉 user:pass@
        rest = rest.rsplit("@", 1)[1]
    host, _, port_s = rest.rpartition(":")
    if not host:
        host, port_s = rest, "80"
    try:
        return Proxy(host, int(port_s), "系统代理")
    except ValueError:
        return None


def _env_proxies() -> list[Proxy]:
    out = []
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        p = _parse_proxy_url(os.environ.get(key, ""))
        if p is not None:
            out.append(p)
    return out


def _system_proxy() -> Proxy | None:
    """Windows 的 Internet 选项代理（Clash/v2rayN 常见做法）。"""
    if os.name != "nt":
        return None
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        try:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
        finally:
            winreg.CloseKey(key)
        if not enabled or not server:
            return None
        # 形如 "127.0.0.1:7890" 或 "http=127.0.0.1:7890;https=127.0.0.1:7890"
        if "=" in server:
            parts = dict(kv.split("=", 1) for kv in server.split(";") if "=" in kv)
            server = parts.get("https") or parts.get("http") or ""
        p = _parse_proxy_url(server)
        if p is not None:
            p.source = "系统代理"
        return p
    except Exception:
        return None


def http_connect_ok(proxy: Proxy, target: tuple[str, int],
                    timeout: float = 5.0) -> bool:
    """真连一次：向代理发 CONNECT，看是否 200。"""
    host, port = target
    try:
        with socket.create_connection((proxy.host, proxy.port), timeout=timeout) as s:
            req = (f"CONNECT {host}:{port} HTTP/1.1\r\n"
                   f"Host: {host}:{port}\r\n"
                   "Proxy-Connection: keep-alive\r\n\r\n")
            s.sendall(req.encode("latin1"))
            s.settimeout(timeout)
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = s.recv(2048)
                if not chunk:
                    return False
                head += chunk
                if len(head) > 65536:
                    return False
            first = head.split(b"\r\n", 1)[0].decode("latin1", "replace")
            return " 200" in first
    except OSError:
        return False


def detect(target: tuple[str, int] = ("api.trycloudflare.com", 443),
           extra_ports=(), use_cache: bool = True) -> Proxy | None:
    """找一个真的能连通的本地代理，找不到返回 None。"""
    now = time.time()
    with _LOCK:
        if use_cache and _CACHE["checked"] and now - _CACHE["at"] < _CACHE_TTL:
            return _CACHE["proxy"]

    cands: list[Proxy] = []
    for p in _env_proxies():
        cands.append(p)
    sysp = _system_proxy()
    if sysp is not None:
        cands.append(sysp)
    ports = list(dict.fromkeys(list(extra_ports) + list(COMMON_PORTS)))
    for port in ports:
        cands.append(Proxy("127.0.0.1", port, "本地代理"))

    seen = set()
    found: Proxy | None = None
    for p in cands:
        key = (p.host.lower(), p.port)
        if key in seen:
            continue
        seen.add(key)
        if not probe(p.host, p.port, timeout=0.6):
            continue
        if http_connect_ok(p, target, timeout=6.0):
            found = p
            break
        # 有些代理只放行部分域名，退一步用 serveo 试
        if target[0] != "serveo.net" and http_connect_ok(p, ("serveo.net", 22), timeout=5.0):
            found = p
            break

    with _LOCK:
        _CACHE.update({"at": time.time(), "proxy": found, "checked": True})
    return found


def clear_cache():
    with _LOCK:
        _CACHE.update({"at": 0.0, "proxy": None, "checked": False})


class LocalRelay:
    """127.0.0.1:随机端口 → 本地代理(CONNECT) → target。ssh 只需连这个本地端口。"""

    def __init__(self, target_host: str, target_port: int, proxy: Proxy,
                 connect_timeout: float = 10.0, on_log=None):
        self.target_host = target_host
        self.target_port = int(target_port)
        self.proxy = proxy
        self.connect_timeout = connect_timeout
        self.on_log = on_log
        self.port = 0
        self._srv: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.conns: list[socket.socket] = []
        self._conn_lock = threading.Lock()

    def start(self) -> int:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(16)
        srv.settimeout(0.5)
        self._srv = srv
        self.port = srv.getsockname()[1]
        self._thread = threading.Thread(target=self._accept_loop, daemon=True,
                                        name="tf-proxy-relay")
        self._thread.start()
        self._log(f"代理中转已就绪：127.0.0.1:{self.port} → "
                  f"{self.proxy.host}:{self.proxy.port} → "
                  f"{self.target_host}:{self.target_port}")
        return self.port

    def stop(self):
        self._stop.set()
        srv, self._srv = self._srv, None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        with self._conn_lock:
            conns, self.conns = list(self.conns), []
        for c in conns:
            try:
                c.close()
            except OSError:
                pass

    # ---------------- 内部 ----------------
    def _accept_loop(self):
        while not self._stop.is_set():
            srv = self._srv
            if srv is None:
                return
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True,
                             name="tf-relay-conn").start()

    def _connect_upstream(self) -> tuple[socket.socket, bytes]:
        up = socket.create_connection((self.proxy.host, self.proxy.port),
                                      timeout=self.connect_timeout)
        req = (f"CONNECT {self.target_host}:{self.target_port} HTTP/1.1\r\n"
               f"Host: {self.target_host}:{self.target_port}\r\n"
               "Proxy-Connection: keep-alive\r\n\r\n")
        up.sendall(req.encode("latin1"))
        up.settimeout(self.connect_timeout)
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = up.recv(4096)
            if not chunk:
                up.close()
                raise OSError("代理提前断开")
            head += chunk
            if len(head) > 65536:
                up.close()
                raise OSError("代理响应头过大")
        first = head.split(b"\r\n", 1)[0].decode("latin1", "replace")
        if " 200" not in first:
            up.close()
            raise OSError(f"代理拒绝 CONNECT：{first}")
        # CONNECT 成功后对端可能已经发了数据（SSH banner 就是这样），必须留着
        return up, head.split(b"\r\n\r\n", 1)[1]

    def _handle(self, conn: socket.socket):
        up = None
        try:
            up, early = self._connect_upstream()
            conn.settimeout(None)
            up.settimeout(None)
            with self._conn_lock:
                self.conns.extend([conn, up])
            if early:
                conn.sendall(early)
            self._pump(conn, up)
        except OSError as e:
            self._log(f"代理中转失败：{e}")
            try:
                conn.close()
            except OSError:
                pass
            if up is not None:
                try:
                    up.close()
                except OSError:
                    pass
            return
        finally:
            with self._conn_lock:
                self.conns = [c for c in self.conns if c is not conn and c is not up]

    def _pump(self, a: socket.socket, b: socket.socket):
        socks = [a, b]
        while not self._stop.is_set():
            try:
                r, _, x = select.select(socks, [], socks, 30)
            except (OSError, ValueError):
                return
            if x:
                return
            if not r:
                continue
            for s in r:
                other = b if s is a else a
                try:
                    data = s.recv(65536)
                except OSError:
                    return
                if not data:
                    try:
                        other.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    socks.remove(s)
                    if len(socks) < 2:
                        return
                    continue
                try:
                    other.sendall(data)
                except OSError:
                    return

    def _log(self, msg: str):
        if self.on_log:
            self.on_log(msg)
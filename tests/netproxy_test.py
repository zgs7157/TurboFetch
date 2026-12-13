"""netproxy 自测：假 HTTP 代理 + 假 SSH 服务，验证探测与本地中转。

不碰真实网络、不需要外网，跑完自己清理端口。
"""
import select
import socket
import sys
import threading
import time
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + r"\src")

import netproxy  # noqa: E402


def _serve_socket():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))
    s.listen(16)
    return s, s.getsockname()[1]


def _pump(a, b, seconds=20):
    socks = [a, b]
    end = time.time() + seconds
    while socks and time.time() < end:
        r, _, x = select.select(socks, [], socks, 0.5)
        if x:
            return
        for s in r:
            other = b if s is a else a
            try:
                data = s.recv(65536)
            except OSError:
                return
            if not data:
                return
            try:
                other.sendall(data)
            except OSError:
                return


class FakeSSH:
    """连上就先发 banner（模拟 SSH 协议开头），之后回显。"""

    def __init__(self):
        self.srv, self.port = _serve_socket()
        self.conns = 0
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.conns += 1
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, c):
        try:
            c.sendall(b"SSH-2.0-FakeServeo\r\n")
            while True:
                d = c.recv(4096)
                if not d:
                    break
                c.sendall(b"echo:" + d)
        except OSError:
            pass
        finally:
            c.close()

    def close(self):
        self.srv.close()


class FakeProxy:
    """只支持 CONNECT，成功转发后双向泵数据。"""

    def __init__(self, allow=True):
        self.allow = allow
        self.srv, self.port = _serve_socket()
        self.hits = 0
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.hits += 1
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, c):
        up = None
        try:
            head = b""
            c.settimeout(5)
            while b"\r\n\r\n" not in head:
                d = c.recv(4096)
                if not d:
                    return
                head += d
            line = head.split(b"\r\n", 1)[0].decode("latin1")
            if not self.allow or not line.startswith("CONNECT "):
                c.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return
            target = line.split(" ")[1]
            host, _, port = target.rpartition(":")
            up = socket.create_connection((host, int(port)), timeout=5)
            c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            c.settimeout(None)
            _pump(c, up)
        except OSError:
            pass
        finally:
            for s in (c, up):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    def close(self):
        self.srv.close()


def main():
    ok = True
    ssh = FakeSSH()
    good = FakeProxy(allow=True)
    bad = FakeProxy(allow=False)
    dead = 47955  # 没人监听

    # 1) 直连探测
    assert netproxy.probe("127.0.0.1", ssh.port, 2) is True
    assert netproxy.probe("127.0.0.1", dead, 0.5) is False
    print("PASS 直连探测：通 / 不通")

    # 2) CONNECT 校验
    assert netproxy.http_connect_ok(netproxy.Proxy("127.0.0.1", good.port), ("127.0.0.1", ssh.port))
    assert not netproxy.http_connect_ok(netproxy.Proxy("127.0.0.1", bad.port), ("127.0.0.1", ssh.port))
    print("PASS CONNECT 200 / 403 判定")

    # 3) detect 扫描指定端口
    netproxy.clear_cache()
    found = netproxy.detect(target=("127.0.0.1", ssh.port), extra_ports=[bad.port, good.port])
    assert found is not None and found.port == good.port, found
    print(f"PASS detect 跳过 403 代理，选中 {found.label}")

    # 4) 本地中转：banner 必须先到，之后双向通
    relay = netproxy.LocalRelay("127.0.0.1", ssh.port, found)
    lp = relay.start()
    c = socket.create_connection(("127.0.0.1", lp), timeout=5)
    c.settimeout(5)
    banner = c.recv(64)
    assert banner.startswith(b"SSH-2.0"), banner
    c.sendall(b"hello")
    back = c.recv(64)
    assert back == b"echo:hello", back
    c.close()
    relay.stop()
    print("PASS 代理中转：banner 透传 + 双向收发")

    # 5) 环境变量代理能被识别
    os.environ["HTTPS_PROXY"] = f"http://127.0.0.1:{good.port}"
    netproxy.clear_cache()
    e = netproxy.detect(target=("127.0.0.1", ssh.port), extra_ports=[])
    assert e is not None and e.port == good.port, e
    print("PASS 环境变量 HTTPS_PROXY 识别")
    os.environ.pop("HTTPS_PROXY", None)

    # 6) 死端口绝不会被选中（本机可能本来就有真代理在跑，允许返回它）
    netproxy.clear_cache()
    p6 = netproxy.detect(target=("127.0.0.1", ssh.port), extra_ports=[dead])
    assert p6 is None or p6.port != dead, p6
    print(f"PASS 死端口不误判（结果：{p6.label if p6 else 'None'}）")

    ssh.close()
    good.close()
    bad.close()
    print("结果：", "PASS" if ok else "FAIL")


if __name__ == "__main__":
    main()
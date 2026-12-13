"""探测本机代理对目标的可达性（手动跑，不参与自动测试）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + r"\src")
import netproxy  # noqa: E402


def main():
    p = netproxy.detect()
    print("detected:", p.label if p else "None")
    if p is None:
        return
    for host, port in (("api.trycloudflare.com", 443), ("serveo.net", 22),
                       ("serveo.net", 443), ("ssh.localhost.run", 22)):
        print(f"{host}:{port} direct={netproxy.probe(host, port, 4)} "
              f"proxy={netproxy.http_connect_ok(p, (host, port), 8)}")


if __name__ == "__main__":
    main()
"""设备发现信标自测：起 Beacon，模拟手机广播 discover，检查回报内容。

    python tests\\beacon_test.py
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from beacon import BEACON_PORT, Beacon, device_id  # noqa: E402

TOKEN = "beacon-test-token"


def main() -> int:
    logs = []
    b = Beacon(47940, TOKEN, lan=True, name="测试机", on_log=logs.append)
    b.start()
    time.sleep(0.5)

    # 模拟手机：任意端口发 discover，等单播回包
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    c.settimeout(5)
    c.sendto(json.dumps({"app": "TurboFetch", "q": "discover"}).encode(), ("127.0.0.1", BEACON_PORT))
    got = None
    try:
        data, _ = c.recvfrom(4096)
        got = json.loads(data.decode("utf-8"))
    except socket.timeout:
        pass
    c.close()

    ok = bool(got) and got.get("did") == device_id(TOKEN) and got.get("port") == 47940
    print("payload:", got)
    print("device_id:", device_id(TOKEN), "name:", got.get("name") if got else None)
    print("ipv4:", got.get("ipv4") if got else None)
    print("ipv6:", got.get("ipv6") if got else None)
    print("结果：", "PASS" if ok else "FAIL")

    b.stop()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
# -*- coding: utf-8 -*-
"""本地做种服务：给打包版 exe 做端到端 BT 测试用。

生成 40MB 随机文件 → 造种 → 在 127.0.0.1:51413 做种 → 把带 x.pe 直连提示的磁力
写到 tests/_bt_magnet.txt，然后一直做种直到进程被杀。
"""
import hashlib
import os
import time

import libtorrent as lt

HERE = os.path.dirname(os.path.abspath(__file__))
SEED_DIR = os.path.join(HERE, "_bt_seed_srv")
DATA = os.path.join(SEED_DIR, "payload.bin")
MAGNET_FILE = os.path.join(HERE, "_bt_magnet.txt")
PORT = 51413


def main():
    os.makedirs(SEED_DIR, exist_ok=True)
    total = 40 * 1024 * 1024
    if not os.path.exists(DATA) or os.path.getsize(DATA) != total:
        with open(DATA, "wb") as f:
            f.write(os.urandom(total))

    piece_len = 262144
    pieces = b""
    with open(DATA, "rb") as f:
        for _ in range(0, total, piece_len):
            pieces += hashlib.sha1(f.read(piece_len)).digest()
    info = {"name": "payload.bin", "piece length": piece_len, "pieces": pieces, "length": total}
    ti = lt.torrent_info({"info": info})

    ses = lt.session({"listen_interfaces": f"127.0.0.1:{PORT}",
                      "enable_dht": False, "enable_lsd": False,
                      "enable_upnp": False, "enable_natpmp": False,
                      "upload_rate_limit": 0, "connections_limit": 200})
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = SEED_DIR
    h = ses.add_torrent(p)

    deadline = time.time() + 40
    while time.time() < deadline and not h.status().is_seeding:
        time.sleep(0.3)

    magnet = lt.make_magnet_uri(ti) + f"&x.pe=127.0.0.1:{PORT}"
    with open(MAGNET_FILE, "w", encoding="utf-8") as f:
        f.write(magnet)
    print("[seed] ready:", h.status().state, "magnet written")
    print(magnet)
    while True:
        time.sleep(1)


if __name__ == "__main__":
    main()

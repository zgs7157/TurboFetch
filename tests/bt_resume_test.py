# -*- coding: utf-8 -*-
"""BT 暂停/继续自测：60MB 本地种子，下到 30% 暂停，再用同一实例继续，最后比对 md5。

用法（Python 3.10+，需 libtorrent）：
  python tests/bt_resume_test.py
"""
import hashlib
import os
import sys
import threading
import time

import libtorrent as lt

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
from bt import BtDownloader  # noqa: E402

SEED_DIR = os.path.join(HERE, "_bt_seed_big")
DST_DIR = os.path.join(HERE, "_bt_dst_big")
PORT = 51415
SIZE_MB = 60


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(blk)
    return h.hexdigest()


def make_ti():
    os.makedirs(SEED_DIR, exist_ok=True)
    data = os.path.join(SEED_DIR, "big.bin")
    total = SIZE_MB * 1024 * 1024
    if not os.path.exists(data) or os.path.getsize(data) != total:
        with open(data, "wb") as f:
            f.write(os.urandom(total))
    piece_len = 524288
    pieces = b""
    with open(data, "rb") as f:
        for _ in range(0, total, piece_len):
            pieces += hashlib.sha1(f.read(piece_len)).digest()
    info = {"name": "big.bin", "piece length": piece_len, "pieces": pieces, "length": total}
    return lt.torrent_info({"info": info}), data


def main():
    if os.path.isdir(DST_DIR):
        for root, _, files in os.walk(DST_DIR):
            for n in files:
                os.remove(os.path.join(root, n))
    os.makedirs(DST_DIR, exist_ok=True)

    ti, src = make_ti()
    src_md5 = md5(src)

    ses = lt.session({"listen_interfaces": f"127.0.0.1:{PORT}",
                      "enable_dht": False, "enable_lsd": False,
                      "enable_upnp": False, "enable_natpmp": False})
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = SEED_DIR
    h = ses.add_torrent(p)
    t0 = time.time()
    while time.time() - t0 < 60 and not h.status().is_seeding:
        time.sleep(0.3)
    print("[seeder]", h.status().state)

    magnet = lt.make_magnet_uri(ti) + f"&x.pe=127.0.0.1:{PORT}"
    dl = BtDownloader(magnet, DST_DIR, extra_peers=[("127.0.0.1", PORT)],
                      listen_port=f"127.0.0.1:{PORT + 1}",
                      sink=lambda lvl, t: print("  [bt]", t))

    # 第一段：跑到 30% 就暂停
    th = threading.Thread(target=dl.run, daemon=True)
    th.start()
    paused_at = 0
    while th.is_alive() and time.time() - t0 < 120:
        if dl.total and dl.done / dl.total > 0.3:
            print(f"[pause] at {dl.done}/{dl.total}")
            dl.pause()
            paused_at = dl.done
            break
        time.sleep(0.2)
    th.join(20)
    print("[state] after pause:", dl.status, "done", dl.done, "total", dl.total)
    if dl.status != "paused":
        print("[test] FAIL: 没能进入 paused 状态")
        sys.exit(1)
    part = os.path.join(DST_DIR, "big.bin")
    size_at_pause = os.path.getsize(part) if os.path.exists(part) else -1
    print("[pause] file on disk", size_at_pause, "bytes; progress", paused_at)

    # 第二段：同一实例继续
    th2 = threading.Thread(target=dl.run, daemon=True)
    th2.start()
    t1 = time.time()
    while th2.is_alive() and time.time() - t1 < 180:
        time.sleep(1)
        print(f"[resume] {dl.status} {dl.done}/{dl.total} {dl.speed/1024/1024:.2f} MB/s")
    th2.join(10)
    ses.pause()
    out = dl.dest_path or part
    ok_state = dl.status == "done"
    ok_size = os.path.exists(out) and os.path.getsize(out) == os.path.getsize(src)
    ok_md5 = ok_size and md5(out) == src_md5
    print("[final]", dl.status, out, os.path.getsize(out) if os.path.exists(out) else "missing")
    print("[test] RESULT", "PASS" if (ok_state and ok_size and ok_md5) else "FAIL",
          f"(state={ok_state} size={ok_size} md5={ok_md5})")
    sys.exit(0 if (ok_state and ok_size and ok_md5) else 1)


if __name__ == "__main__":
    main()

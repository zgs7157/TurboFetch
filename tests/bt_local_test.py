# -*- coding: utf-8 -*-
"""BT 引擎自测：本地造种 + 本地做种，不依赖任何外网 peer。

用法（必须用装了 libtorrent 的 Python 3.10+ 跑）：
  python tests/bt_local_test.py
流程：生成 10MB 随机文件 → 造 .torrent → 起本地做种会话(127.0.0.1:51413)
      → 用磁力(BEP9 x.pe 直连本地做种) 下载 → 比对 md5 与速度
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

SEED_DIR = os.path.join(HERE, "_bt_seed")
DST_DIR = os.path.join(HERE, "_bt_dst")
PORT = 51413


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(blk)
    return h.hexdigest()


def make_torrent(size_mb=10):
    os.makedirs(SEED_DIR, exist_ok=True)
    data_path = os.path.join(SEED_DIR, "data.bin")
    if not os.path.exists(data_path):
        with open(data_path, "wb") as f:
            f.write(os.urandom(size_mb * 1024 * 1024))
    total = os.path.getsize(data_path)
    piece_len = 262144
    pieces = b""
    with open(data_path, "rb") as f:
        for i in range(0, total, piece_len):
            pieces += hashlib.sha1(f.read(piece_len)).digest()
    # libtorrent 2.x 的 torrent_info 只接受 bencode 元数据，自己拼 info 字典最省事
    info = {
        "name": "data.bin",
        "piece length": piece_len,
        "pieces": pieces,
        "length": total,
    }
    meta = {"info": info, "comment": "TurboFetch local BT test"}
    ti = lt.torrent_info(meta)
    torrent_path = os.path.join(HERE, "local_test.torrent")
    with open(torrent_path, "wb") as f:
        # 注意：必须存带 "info" 外层的完整元数据，只 bencode(info) 会得到
        # "torrent file is not a dictionary" 的坏种子
        f.write(lt.bencode(meta))
    return ti, data_path, torrent_path


def start_seeder(ti):
    ses = lt.session({"listen_interfaces": f"127.0.0.1:{PORT}",
                      "enable_dht": False, "enable_lsd": False,
                      "enable_upnp": False, "enable_natpmp": False})
    p = lt.add_torrent_params()
    p.ti = ti
    p.save_path = SEED_DIR
    h = ses.add_torrent(p)
    # 让做种端尽快完成校验并进入 seeding
    deadline = time.time() + 30
    while time.time() < deadline:
        s = h.status()
        if s.is_seeding:
            break
        time.sleep(0.3)
    print("[seeder] state:", h.status().state, "seeding:", h.status().is_seeding)
    return ses, h


def main():
    if os.path.isdir(DST_DIR):
        for root, _, files in os.walk(DST_DIR):
            for n in files:
                os.remove(os.path.join(root, n))
    os.makedirs(DST_DIR, exist_ok=True)

    ti, data_path, torrent_path = make_torrent()
    src_md5 = md5(data_path)
    print("[test] source", data_path, os.path.getsize(data_path), src_md5)

    ses, h = start_seeder(ti)
    magnet = lt.make_magnet_uri(ti) + f"&x.pe=127.0.0.1:{PORT}"
    print("[test] magnet:", magnet[:120], "...")

    dl = BtDownloader(magnet, DST_DIR, extra_peers=[("127.0.0.1", PORT)],
                      listen_port=f"127.0.0.1:{PORT + 1}",
                      sink=lambda lvl, t: print("  [bt]", t))
    th = threading.Thread(target=dl.run, daemon=True)
    t0 = time.time()
    th.start()
    last = 0
    while th.is_alive() and time.time() - t0 < 90:
        time.sleep(1)
        print(f"[progress] {dl.status:8s} {dl.done}/{dl.total} "
              f"{dl.speed / 1024 / 1024:6.2f} MB/s peers={dl.peers}")
    if th.is_alive():
        print("[test] TIMEOUT, cancel")
        dl.cancel()
        th.join(5)
        ses.pause()
        sys.exit(2)

    ses.pause()
    print("[test] status", dl.status, "took", round(time.time() - t0, 1), "s")
    out = dl.dest_path
    if not out or not os.path.exists(out):
        out = os.path.join(DST_DIR, "data.bin")
    got_md5 = md5(out)
    print("[test] dest", out, os.path.getsize(out), got_md5)
    ok = got_md5 == src_md5 and os.path.getsize(out) == os.path.getsize(data_path)
    print("[test] RESULT", "PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

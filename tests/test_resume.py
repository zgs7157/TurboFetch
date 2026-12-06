"""验证：自动连接数 + 中途暂停/继续 + 最终 md5 一致性。"""
import hashlib
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from engine import Downloader  # noqa: E402

URL, DEST, SRC = sys.argv[1], sys.argv[2], sys.argv[3]
d = Downloader(URL, DEST, connections=0, sink=lambda l, t: print("   log:", t))

t0 = time.time()
th = threading.Thread(target=d.run, daemon=True)
th.start()

peak = 0.0
paused_at = None
while th.is_alive():
    time.sleep(0.2)
    peak = max(peak, d.speed)
    if paused_at is None and d.total and d.done > d.total * 0.35:
        paused_at = d.done
        print(f"   >>> 暂停于 {paused_at}/{d.total}，连接={d.active_conns} 峰值={peak/1e6:.1f}MB/s")
        d.pause()

th.join()
print("after pause status:", d.status, "done:", d.done)
assert d.status == "paused", d.status

# 继续
t1 = time.time()
d.run()
print(f"resume status={d.status} 用时 {time.time()-t1:.2f}s msg={d.message}")

src_md5 = hashlib.md5(open(SRC, "rb").read()).hexdigest()
dst = d.dest_path if os.path.exists(d.dest_path) else d.part_path
with open(dst, "rb") as f:
    data = f.read(os.path.getsize(SRC))
print("md5 src:", src_md5)
print("md5 dst:", hashlib.md5(data).hexdigest())
print("SAME:", src_md5 == hashlib.md5(data).hexdigest())
print(f"total time {time.time()-t0:.2f}s, peak speed {peak/1e6:.1f} MB/s")

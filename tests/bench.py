"""引擎基准测试：同一文件，对比 1 / N 条连接的耗时与平均速度。"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from engine import Downloader, fmt_size  # noqa: E402

URL = sys.argv[1]
DEST = sys.argv[2]
CONNS = [int(x) for x in sys.argv[3:]] or [1, 8, 16, 32]

for n in CONNS:
    d = Downloader(URL, DEST, connections=n)
    t0 = time.time()
    d.run()
    dt = time.time() - t0
    ok = d.status == "done"
    exist = os.path.exists(d.dest_path)
    size = os.path.getsize(d.dest_path) if exist else 0
    print(f"conns={n:>2}  status={d.status:<8} {dt:6.2f}s  "
          f"avg={fmt_size(d.total / dt if dt else 0)}/s  "
          f"size={size}/{d.total}  ok={ok}  msg={d.message}")
    if exist:
        os.remove(d.dest_path)
    for p in (d.part_path, d.meta_path):
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass

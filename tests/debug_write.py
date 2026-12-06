"""定位写入越界：小文件、固定连接数，检查每个块的实际完成量与文件尾。"""
import hashlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from engine import Downloader  # noqa: E402

URL, DEST, SRC = sys.argv[1], sys.argv[2], sys.argv[3]
n = int(sys.argv[4]) if len(sys.argv) > 4 else 4

d = Downloader(URL, DEST, connections=n)
d.run()
print("status", d.status, "msg", d.message)
print("total", d.total, "part", os.path.getsize(d.part_path) if d.part_path and os.path.exists(d.part_path) else None)
for c in d._chunks:
    print(f"  chunk {c['s']:>10}-{c['e']:>10} done={c['d']:>10} need={c['e']-c['s']+1:>10}")

src = os.path.getsize(SRC)
print("src", src)
part = d.part_path
if part and os.path.exists(part):
    h1 = hashlib.md5(open(SRC, "rb").read()).hexdigest()
    with open(part, "rb") as f:
        data = f.read(src)
    h2 = hashlib.md5(data).hexdigest()
    print("md5 src", h1, "part", h2, "same", h1 == h2)
    with open(part, "rb") as f:
        tail = f.read()[src:]
    print("extra bytes at end:", len(tail))

# -*- coding: utf-8 -*-
"""百度网盘 dlink 的 UA 规则测试。

百度网页“复制链接”时的原话：
    直接访问超过 50MB 文件的直链会导致服务器返回 403 错误
    请修改用户代理(UA)为 "pan.baidu.com"

所以引擎对百度系直链必须自动发 User-Agent: pan.baidu.com，
同时不能影响普通站点、不能把用户自己指定的 UA 顶掉、不能出现同名头发两遍。

退出码 0 = 全部 PASS。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from engine import BD_UA, BD_UA_HOSTS, UA, build_headers  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"   -> {detail}"))
    if not cond:
        fails.append(name)


print("常量：BD_UA=%r  默认 UA 前 40 字=%r" % (BD_UA, UA[:40]))
check("BD_UA 就是 pan.baidu.com", BD_UA == "pan.baidu.com", BD_UA)

# 1. 百度直链：自动 UA + 自动 Referer + Range 生效
h = build_headers("https://d.pcs.baidu.com/file/abc?fid=1&rt=pr",
                  {"Cookie": "BDUSS=abc123"}, "bytes=0-0")
ua_keys = [k for k in h if k.lower() == "user-agent"]
check("百度直链自动发 UA=pan.baidu.com", len(ua_keys) == 1 and h[ua_keys[0]] == BD_UA, h)
check("百度直链自动补 Referer", h.get("Referer") == "https://pan.baidu.com/", h.get("Referer"))
check("Range 正常带上", h.get("Range") == "bytes=0-0", h.get("Range"))
check("Cookie 透传", h.get("Cookie") == "BDUSS=abc123", h.get("Cookie"))

# 2. 用户指定 UA：netdisk 保留，浏览器 UA 必须被强制换掉，且不重复
h2 = build_headers("https://d.pcs.baidu.com/file/abc", {"user-agent": "netdisk", "Cookie": "BDUSS=x"})
ua2 = [k for k in h2 if k.lower() == "user-agent"]
check("用户指定 netdisk 被保留", len(ua2) == 1 and h2[ua2[0]] == "netdisk", h2)
check("同名 UA 头不会发两遍", len(ua2) == 1, ua2)

h2b = build_headers("https://d.pcs.baidu.com/file/abc",
                    {"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/131.0",
                     "Cookie": "BDUSS=x"})
ua2b = [k for k in h2b if k.lower() == "user-agent"]
check("浏览器 UA 被强制换成 pan.baidu.com", len(ua2b) == 1 and h2b[ua2b[0]] == BD_UA, h2b)

# 3. 普通站点不受影响
h3 = build_headers("https://cdn.example.com/a.zip")
check("普通站点用默认浏览器 UA", h3.get("User-Agent") == UA, h3.get("User-Agent"))
check("普通站点不塞 Referer", "Referer" not in h3, h3)

# 4. 用户塞进来的 Range 必须被剔除（否则分段下坏）
h4 = build_headers("https://cdn.example.com/a.zip", {"Range": "bytes=0-99", "cookie": "a=1"})
check("用户塞的 Range 被剔除", not any(k.lower() == "range" for k in h4), h4)

# 5. 百度系各域名都在名单里
for host in ("pan.baidu.com", "pcs.baidu.com", "d.pcs.baidu.com"):
    check(f"{host} 在 BD_UA_HOSTS", host in BD_UA_HOSTS, sorted(BD_UA_HOSTS))

# 6. CDN 子域（302 后常见）也必须认
for host in ("nj02-sz.pcs.baidu.com", "bj.bcebos.com"):
    hx = build_headers(f"https://{host}/pcs-file/x?fid=1", {"Cookie": "BDUSS=y"})
    check(f"{host} 自动 UA", hx.get("User-Agent") == BD_UA, hx.get("User-Agent"))
    check(f"{host} 自动 Referer", hx.get("Referer") == "https://pan.baidu.com/", hx.get("Referer"))

print()
if fails:
    print("结果：FAIL —— " + "、".join(fails))
    sys.exit(1)
print("结果：PASS")

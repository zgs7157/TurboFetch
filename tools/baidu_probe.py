# -*- coding: utf-8 -*-
"""百度网盘 dlink 诊断工具（TurboFetch 附带）

用途：解释“为什么网盘直链一直 403”。它把三条路都实测一遍，输出结论。

用法（在浏览器里对任意一条 pan.baidu.com / d.pcs.baidu.com 请求右键
Copy as cURL，把内容存成 utf-8 文本文件）：

    python tools/baidu_probe.py curl.txt 273838964448257

参数：
    curl.txt   浏览器 Copy as cURL 的内容（要含 Cookie）
    fsid       可选。目标文件的 fs_id；不给则只做接口连通性测试。

它只做只读请求，不会改动你的网盘。
"""
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, __file__.rsplit("\\", 2)[0] + "\\src")
from engine import parse_curl  # noqa: E402

USER_AGENT_DL = "pan.baidu.com"


def load_cookie(curl_path):
    _u, heads = parse_curl(open(curl_path, encoding="utf-8").read())
    ck = next((v for k, v in heads.items() if k.lower() == "cookie"), "")
    if not ck:
        raise SystemExit("这个 cURL 里没有 Cookie，请确认复制的是网盘页面里的请求")
    return ck


def get(url, ck, ua="pan.baidu.com", extra=None):
    h = {"Cookie": ck, "User-Agent": ua, "Accept": "application/json, text/plain, */*"}
    if extra:
        h.update(extra)
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=30) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def step1_account(ck):
    print("== 1. Cookie 是否有效 ==")
    j = get("https://pan.baidu.com/rest/2.0/xpan/nas?method=uinfo", ck)
    if j.get("errno") == 0:
        print("   OK  账号:", j.get("baidu_name"), "| VIP:", j.get("vip_type"))
        return True
    print("   FAIL errno=%s —— Cookie 过期或无效，重新抓一次" % j.get("errno"))
    return False


def step2_list(ck):
    print("== 2. 能否列目录 ==")
    j = get(
        "https://pan.baidu.com/api/list?dir=%2F&web=1&num=100&clienttype=0&app_id=250528", ck
    )
    print("   errno=%s 文件数=%s" % (j.get("errno"), len(j.get("list") or [])))


def step3_dlink(ck, fsid):
    print("== 3. 取 dlink 并实测 ==")
    j = get(
        "https://pan.baidu.com/rest/2.0/xpan/file?method=filemetas&dlink=1&thumb=0&extra=1&fsids=%5B"
        + str(fsid)
        + "%5D",
        ck,
    )
    info = (j.get("info") or [{}])[0]
    d = info.get("dlink")
    print("   接口 errno=%s size=%s" % (j.get("errno"), info.get("size")))
    if not isinstance(d, str):
        print("   没拿到 dlink")
        return None
    print("   dlink:", d[:100], "...")
    for ua in (USER_AGENT_DL, "Mozilla/5.0"):
        try:
            req = urllib.request.Request(d, headers={"Cookie": ck, "User-Agent": ua, "Range": "bytes=0-1023"})
            with urllib.request.urlopen(req, timeout=30) as r:
                print("   UA=%-14s -> HTTP %s，拿到 %d 字节（可用）" % (ua, r.status, len(r.read())))
                return d
        except urllib.error.HTTPError as e:
            body = e.read()[:120].decode("utf-8", "replace")
            print("   UA=%-14s -> HTTP %s %s" % (ua, e.code, body))
    print("   结论：这条 dlink 签名无效（不是请求头的问题）")
    return None


def step4_pcs(ck, fsid):
    print("== 4. 兜底通道：PCS path 接口 ==")
    j = get(
        "https://pan.baidu.com/rest/2.0/xpan/file?method=filemetas&dlink=0&thumb=0&extra=1&fsids=%5B"
        + str(fsid)
        + "%5D",
        ck,
    )
    info = (j.get("info") or [{}])[0]
    path = info.get("path")
    print("   path:", path)
    if not path:
        print("   拿不到 path")
        return
    q = urllib.parse.urlencode({"method": "download", "app_id": "250528", "path": path})
    u = "https://pcs.baidu.com/rest/2.0/pcs/file?" + q
    t0 = time.time()
    try:
        req = urllib.request.Request(u, headers={"Cookie": ck, "User-Agent": USER_AGENT_DL, "Range": "bytes=0-1048575"})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
            dt = max(time.time() - t0, 1e-6)
            print("   HTTP %s，%d 字节 / %.1fs = %.2f MB/s" % (r.status, len(data), dt, len(data) / dt / 1048576))
            print("   注意：这条通道百度按账号限速，开多少连接都不会更快")
    except urllib.error.HTTPError as e:
        print("   HTTP %s %s" % (e.code, e.read()[:120].decode("utf-8", "replace")))


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    ck = load_cookie(sys.argv[1])
    fsid = sys.argv[2] if len(sys.argv) > 2 else None
    print("Cookie 长度:", len(ck))
    if not step1_account(ck):
        return
    step2_list(ck)
    if fsid:
        step3_dlink(ck, fsid)
        step4_pcs(ck, fsid)


if __name__ == "__main__":
    main()

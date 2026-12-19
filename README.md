# 极速下载器 · TurboFetch

一个只做一件事的工具：把链接以尽可能快的速度下到本地。

- 打包产物为免安装单文件 exe（内置 Python 运行时 + libtorrent，不依赖系统 Python）
- 配置文件：程序目录下的 `data\config.json`（保存目录、连接数、自定义请求头、扩展配对地址与 token）；`data\tasks.json`（未完成任务队列，断电重启后自动恢复）。配置跟随程序所在盘，装在 D 盘就不会往 C 盘写；程序目录不可写时回退 `%APPDATA%\TurboFetch`，老版本升级会自动把旧配置搬过来
- 协议：**GPL-3.0-or-later**（见 [LICENSE](LICENSE)）

## 支持的链接

| 链接类型 | 例子 | 走哪条路 |
| --- | --- | --- |
| http / https 直链 | `https://cdn.example.com/a.zip` | 自研多连接分段引擎（本文下面所有调优都作用在这里） |
| 磁力链接 | `magnet:?xt=urn:btih:...` | libtorrent 2.1.1，BT 原生多 peer 并发 |
| 种子文件 | 把 `.torrent` 的本地路径粘进输入框 | 同上 |
| 迅雷私有链接 | `thunder://QUFodHRw...` | 自动 base64 还原成真实 URL，再走多连接引擎 |
| 网盘分享页 | `https://pan.baidu.com/s/...` | 网页端不签发直链，程序会明确告诉你去拉起网盘客户端 |
| 网盘/迅雷客户端协议 | `baiduyunguanjia://...` | 交给系统里已注册的客户端处理 |
| ed2k / ftp / sftp | — | 明确不支持，日志里给出原因（不假装能下） |

## 为什么快

| 手段 | 说明 |
| --- | --- |
| 多连接分段抢块 | 探测 `Range: bytes=0-0` 确认支持分段后，把文件切成约「连接数×4」个块，多个连接从共享队列抢块，先下完的立刻抢下一块，不出现某个连接提前空转 |
| 连接复用 | 每条连接连续请求多个分段，TLS 握手只做一次，摊薄到可忽略 |
| 自适应爬坡 | 起跑 8～10 条连接；若观测到「单连接平均速度 < 2 MB/s」且剩余量还大，每批 +4 条，最高爬到 24～32 条 —— 专治按连接限速的 CDN |
| 预分配 + 定偏移直写 | 先把 .part 文件预分配到总大小，每个 worker 用独立 fd、seek 到自己的分段偏移顺序写，没有锁竞争、没有文件扩容开销 |
| 关闭压缩 | `Accept-Encoding: identity`，省掉无谓的 gunzip CPU 开销 |
| socket 调优 | `TCP_NODELAY` + 1 MB 接收缓冲 |
| 1 MB 读写块 | 减少 syscall 次数，同时对进度刷新足够细 |

## 实测（同一台机器、同一时间段）

本地限速服务器（每连接 12 MB/s，120 MB 文件）：

| 连接数 | 平均速度 |
| --- | --- |
| 1 | 11.4 MB/s |
| 4 | 40.3 MB/s |
| 8 | 58.2 MB/s |

真实 CDN（Google，72.7 MB）：

| 连接数 | 平均速度 |
| --- | --- |
| 1 | 14.1 MB/s |
| 8 | 30.3 MB/s |
| 16 | 28.1 MB/s |
| 32 | 20.1 MB/s |

结论：8 条左右就能把这台机器的链路吃满；再多在无限速的站上反而是负收益，所以默认「自动」按文件大小起跑 8～10 条，只在检测到单连接被掐速时才往上加。

## BT / 磁力怎么跑

BT 的"多连接"是协议自带的（一个种子里同时从几十上百个 peer 拉不同分片），所以这里不自己造分块逻辑，只用 libtorrent 做三件事：

| 手段 | 说明 |
| --- | --- |
| 不限速 | `download_rate_limit = 0`、`upload_rate_limit = 0`，速度只受 peer 数和链路限制 |
| 连接上限拉高 | `connections_limit` 默认 800（按界面连接数换算时 200～2000），`max_out_request_queue=500`，尽量把能连的 peer 都连上 |
| 发现通道全开 | DHT + LSD（局域网发现）+ UPnP + NAT-PMP，四个公共 DHT 引导节点写进设置，listen 6881-6890 |
| 完成即停做种 | 下完立刻停掉，不占上传带宽 |
| 暂停 = 保留分片 | 分片留在原地，继续时重新加入种子，libtorrent 会校验已有分片再接着下 |

实测（本地做种 + 打包版 exe，40 MB 单文件）：4 秒左右下完，md5 与做种端完全一致；同机 10 MB 磁力任务 1 秒完成。

另外两项验证：
- **暂停/继续**：60 MB 种子下到 30%（25.3 MB）暂停，用同一实例继续，最终 60 MB 完整性 md5 与源一致；
- **`.torrent` 文件**（不走磁力，直接给文件路径）同样能下完且 md5 一致。

公网种子的速度取决于做种人数，不承诺具体数字。

## 网盘为什么不能当直链

百度网盘分享页点"下载"时，网页端调的是 `api/sharedownload`，紧接着就去唤起 `baiduyunguanjia://`（客户端协议），分析日志里写的是 `execution_strategy=guanjia`（强制走客户端）。就算把签名参数拿去直接请求 dlink，返回也是 `{"errno":2,"show_msg":"请求失败"}` —— 签名和时间戳绑定，而且大文件非会员网页端本就不放行。

所以网盘分享链接在这个工具里的定位是：**识别出来 → 明确提示 → 交回客户端**，而不是假装能下。

## 403 / 防盗链：请求头

有些直链明明没坏，服务器就是回 403（日志写「可能需要登录或防盗链」）。它要的是浏览器里的身份 —— Cookie、Referer、有时还要一致的 UA。所以按钮行里加了「请求头」。

| 路径 | 怎么用 |
| --- | --- |
| 浏览器 cURL（推荐） | F12 → Network → 右键那条文件请求 → Copy as cURL，整段粘进输入框或「请求头」对话框，自动拆出 URL + 全部请求头 |
| 手工填 | 「请求头」对话框里每行一个 `Key: Value`（Cookie / Referer / User-Agent …） |
| 自动 Referer | `pan.baidu.com`、`pcs.baidu.com`、`d.pcs.baidu.com`、`aliyundrive.com`、`alipan.com`、`115.com`、`115cdn.com`、`cloud.189.cn` 这些域名自动补一个合理 Referer，手填的优先 |

实现细节：`parse_curl()` 处理 Windows 的 `^`/`\` 续行；`parse_header_lines()` 会剔掉 `Range`、`Accept-Encoding`、`Host` 这类不该由用户接管的头，免得把分段请求弄坏；请求头同时作用于探测、单连接与每个分段的 Range 请求。

带上 Cookie 仍 403 的三种真实原因：链接过期（`expires` / `sign` 通常几分钟就废）、Cookie 不属于这个账号或已失效、链接绑定了复制时的 IP / UA。另外网盘免费账号走任何第三方工具都会被账号级限速，跟连接数无关。

### 百度网盘还必须换 UA（已内置）

百度网页「复制链接」时自己的提示写着：**直接访问超过 50MB 文件的直链会导致服务器返回 403 错误，请修改用户代理(UA)为 `pan.baidu.com`**。所以引擎对 `pan` / `pcs` / `d.pcs.baidu.com`、`bj.bcebos.com` 及其 CDN 子域（后缀 `.pcs.baidu.com` / `.bcebos.com`）自动做三件事：`User-Agent: pan.baidu.com`、`Referer: https://pan.baidu.com/`、透传用户的 Cookie。浏览器 UA（Chrome/Edge 等）会被强制替换；只有用户自己填的 `pan.baidu.com` / `netdisk` 才保留。

结论：百度网盘 dlink 要 **Cookie + UA + Referer 三样齐**，少一样就 403。这道规则由 `tests/header_bd_ua_test.py` 锁住（断言：`netdisk` 这类自定义 UA 保留、浏览器 UA 被强制换成 `pan.baidu.com`、同名头不发两遍、普通站点不受影响）。

### 实测：百度网盘 dlink 本身可能是坏的（2026-11-09）

用真账号（浏览器 Copy as cURL 拿到 2386 字符完整 Cookie）跑 `tools/baidu_probe.py`：

| 检查项 | 结果 |
|---|---|
| Cookie 有效性（`xpan/nas?method=uinfo`） | OK，账号识别正常，**VIP 等级 0（免费账号）** |
| 列目录 | `errno 0`，正常 |
| 取 dlink（`xpan/file?method=filemetas&dlink=1`） | `errno 0`，返回 `d.pcs.baidu.com/file/…&rt=pr&sign=FDtAER-…&expires=8h` |
| 用这条 dlink 下载 | **403 `{"error_code":31362,"error_msg":"sign error"}`**；UA 用 `pan.baidu.com` 和 Chrome 都一样 |
| 把同一条 dlink 粘进浏览器地址栏 | **浏览器自己也 403，同一个 sign error** |
| 换小文件（519 KB 的 jpg）重跑 | **一样 sign error** |
| 兜底：老 PCS `method=download&path=` 接口 | **HTTP 206 能下，但 0.05 MB/s** |
| 8 连接并发同一下载 | 总速仍 **0.05 MB/s**（完全不叠加） |

三条结论：

1. 403 不是本程序的问题：dlink 签发无效，浏览器打开也 403，跟请求头、UA、Cookie 都无关。
2. 官方那句"超过 50MB 请把 UA 改成 `pan.baidu.com`"只是必要条件，改了对这条 dlink 也没用——小文件 519 KB 一样 sign error，说明不是 50MB 规则的事。
3. 唯一真能下动的是 PCS `path` 接口，但百度对**免费账号**按账号封顶 ≈50 KB/s，**连接数无法叠加**（实测 8 连接总速不涨）。

所以"第三方多线程下载器给百度网盘提速"在 VIP=0 的账号上不成立，瓶颈在账号带宽而不是引擎。复现方式：`python tools/baidu_probe.py curl.txt <fsid>`。

验证方式：`tests/header_gate_test.py` 起一个「只认 Cookie + Referer，否则 403」的服务器（HTTP 1.0，带 Range），断言三件事 —— 不带头必然 403 失败、带头能下完且 md5 一致、两种解析器输出正确。当前 PASS。

## 功能

- 粘贴/多行批量链接，队列顺序下载（http 直链、磁力、种子路径、迅雷链接可混着贴）
- 实时速度、剩余时间、连接数（BT 显示 peer 数）、每任务进度与状态
- 暂停 / 继续（HTTP 断点存在 `.part` + `.part.json`；BT 保留分片重新校验后接着下）
- 取消（HTTP 清掉半截文件；BT 连同已下分片一起删）
- 同名文件自动加 ` (1)` ` (2)` 后缀：已有成品、双开两个窗口或重复下载同一链接都不会互相覆盖，也不会写进同一个分片
- 断电 / 重启后自动恢复未完成任务：排队、暂停、失败的任务保留在列表里，下次打开接着断点续传；已完成 / 已取消的不保留
- 已存在同大小完整文件时直接跳过（幂等）
- 双刃校验：结束前核对「各分段完成量之和」与远端总字节数，两者都对才改名成正式文件
- 磁力链接在拿到元数据前显示「正在从 peer 获取种子元数据」，不会卡在 0%
- 自定义请求头（Cookie / Referer / User-Agent / 任意头），支持直接粘贴浏览器 Copy as cURL，设置会被记住
- 手机遥控端：局域网或公网隧道（Cloudflare quick tunnel / Serveo 自动回退）都能连，手机 / 云手机看进度、加链接、暂停继续
- 后台托盘下载：点「后台下载」或有关闭窗口时，主界面最小化到系统托盘，下载在后台继续；单击托盘图标恢复，右键菜单可退出；队列结束会弹气泡提醒

## 目录结构

```
TurboFetch/
├─ src/engine.py        下载引擎（标准库实现）+ 链接类型识别 classify_link()
├─ src/bt.py            BT 引擎（libtorrent 封装，接口与 Downloader 一致）
├─ src/gui.py           tkinter 深色界面，按链接类型分流到两个引擎
├─ src/ext_server.py    浏览器扩展 / 手机遥控共用的本地接收服务（token 鉴权）
├─ src/tunnel.py        公网隧道：cloudflared quick tunnel + Serveo(ssh) 自动回退
├─ extension/           MV3 浏览器扩展（百度 / 夸克 / 阿里云盘 / 115 直链与 Cookie 提取）
├─ tools/baidu_probe.py 百度网盘直链诊断脚本（账号 / 列目录 / dlink 实测 / 兜底测速）
├─ tests/server.py      带 Range + 单连接限速的测试服务器
├─ tests/bench.py       1/4/8/16/32 连接测速对比
├─ tests/test_resume.py 暂停/继续 + md5 一致性验证
├─ tests/debug_write.py 分段直写正确性调试
├─ tests/bt_local_test.py      本地造种+做种+磁力下载自测（不依赖外网 peer）
├─ tests/bt_resume_test.py      种子下到 30% 暂停→继续→md5 校验
├─ tests/bt_seed_server.py      端到端 BT 测试的本地做种服务
├─ tests/header_gate_test.py    只认 Cookie+Referer 的防盗链闸门测试
├─ tests/header_bd_ua_test.py  百度 UA / Referer / 同名头规则测试
├─ tests/ext_server_test.py     扩展本地服务鉴权 / 入队回调 / 端口顺延自测
├─ tests/gui_ext_smoke.py       扩展推送桥接入队与持久化冒烟
├─ tests/remote_api_test.py     /tasks /action 遥控接口联调
├─ tests/tunnel_e2e.py          公网隧道端到端（起服务→隧道→公网请求 /health /tasks）
├─ icon.py              生成 app.ico（仅打包时需要 PIL）
├─ app.ico              程序图标（由 icon.py 生成）
├─ README.md
└─ LICENSE              GPL-3.0-or-later
```

## 从源码运行

HTTP 下载与 GUI 只依赖 Python 标准库 + tkinter（Windows / macOS 自带）：

```
python src/gui.py
```

系统托盘（后台下载）为可选增强：`pip install pystray pillow`；没装时程序退化为普通窗口，下载功能不受影响。

BT / 磁力功能需要 [libtorrent](https://github.com/arvidn/libtorrent)（`pip install libtorrent`）；没装时 BT 不可用，HTTP 下载不受影响。

## 重新打包

libtorrent 是单个 `.pyd`，必须显式收进包，否则打出来的 exe 一碰磁力就报"BT 引擎缺失"：

```powershell
python -m PyInstaller --clean --onefile --noconsole --icon app.ico `
  --name TurboFetch --hidden-import libtorrent --collect-all libtorrent `
  --hidden-import pystray._win32 `
  --distpath dist --workpath build --specpath build src\gui.py
```

注意：`--specpath build` 时 `--icon app.ico` 会被解析成 `build\app.ico` 而报 FileNotFoundError，icon 必须给绝对路径。托盘功能依赖 `pystray` 与 `Pillow`（`pip install pystray pillow`）；打包时需把 `pystray._win32` 后端显式收进包，否则托盘图标不出现。

## 命令行传链（可选）

```
TurboFetch.exe "https://example.com/file.zip"
TurboFetch.exe "magnet:?xt=urn:btih:..."
```

启动后链接会预填进输入框。

## 浏览器扩展：网盘直链提取

`extension/` 是一个 Chrome / Edge 的 MV3 扩展，注入网盘网页后拦截下载请求，把**直链 + 登录 Cookie / Referer** 自动推送到本机下载器入队，免去手动 Copy as cURL。当前内置百度网盘、夸克网盘、阿里云盘、115 四条规则（`extension/rules.js`，可自行追加）。

**配对步骤**

1. 启动 TurboFetch，点界面上的「扩展」按钮，复制里面的服务地址（`http://127.0.0.1:47810`）和配对 token；
2. 浏览器打开 `chrome://extensions`（Edge 为 `edge://extensions`），开启右上角「开发者模式」；
3. 点「加载已解压的扩展程序」，选择源码目录下的 `extension/` 文件夹；
4. 点扩展图标，填入服务地址和 token，保存，「测试连接」显示在线即可；
5. 登录网盘网页，在页面上点下载，抓到的直链会自动进下载器队列；页面右下角也有「推送到 TurboFetch」按钮可手动兜底。

**配合油猴脚本（Tampermonkey）使用**

已安装 Tampermonkey 并且装了网盘直链类的油猴脚本（例如 LinkSwift 网盘直链下载助手、神速 Down、网盘直链下载助手等）时，在脚本的「直接下载」按钮上点一下即可直接进 TurboFetch 下载器：

- 脚本用 `<a>` / `window.open` 触发直链：页面主线程钩子捕获点击并立即推送，右下角按钮会闪一下「✓ 已推送到 TurboFetch」；
- 脚本用 `GM_download` 或浏览器下载接口：扩展的 `downloads` 监听兜底捕获；推送成功后会自动取消浏览器自带的那份重复下载（下载器离线时不取消，保留浏览器原下载）；
- 脚本先请求网盘 API 再 302 到 CDN：等 `finalUrl` 落到 CDN 后再推，不会把 `pan.quark.cn/api/...` 这类接口地址当直链；
- 直链规则已覆盖 `*.baidupcs.com`、`*.aliyundrive.net`、`*.alicloudccp.com` 等油猴脚本常见 CDN 域名。

> 扩展升级到 1.5.0 新增了 `downloads` 权限，重新加载扩展即可（Edge 扩展管理页点「重新加载」或删掉旧版重新「加载解压缩的扩展」）。

**机制与边界**

- 下载器在 `127.0.0.1` 起一个本地服务，token 首次启动随机生成并存在 `config.json`，只认本机回环地址，不对外暴露；
- 扩展通过 `cookies` 权限补全 HttpOnly 的登录 Cookie，连同 Referer 一起随直链推送；每条任务带自己专属的请求头，不污染全局请求头；
- 网盘直链带签名时效（`sign` / `expires`，通常几分钟），抓到后请尽快下载；过期需回到页面重新点一次下载；
- 扩展只提取浏览器当前登录态下能拿到的直链，不绕过登录、不破解付费/会员限速。

## 手机遥控 / 公网隧道

电脑端「扩展」面板里勾「开启公网隧道」，通道选「自动优选」：

- **Cloudflare quick tunnel**（`cloudflared.exe`，随安装包放在程序目录）：域名 `https://xxx.trycloudflare.com`，速度最好；开隧道前先探 `api.trycloudflare.com:443`，直连不通就直接跳过（cloudflared 本身不支持 HTTP 代理，硬等只会白等 25 秒）。
- **Serveo 直连**（系统自带 `ssh.exe`）：域名 `https://xxx.serveousercontent.com`，国内一般能通；先试 22，22 被封就换 443。
- **Serveo 经本地代理**：直连 Serveo 也超时时，自动扫本机常见代理端口（Steam++/Watt Toolkit `26561`、Clash `7890/7897`、v2rayN `10808/10809`、Surge `6152`、通用 `8080/1080/3128`），还会读 `HTTPS_PROXY` 与 Windows「Internet 选项」里的系统代理。确认能 CONNECT 后，程序在进程内起一个本地 TCP 中转，把 ssh 的字节流塞进代理，所以不需要 `nc` / `corkscrew` 这类外部工具。
  - 面板上「本地代理」一行会显示探测结果（例如 `127.0.0.1:26561（本地代理）`）；通道也可以手动锁成「Serveo（代理）」。

三条都是免注册的临时域名，重启程序会重新分配；token 仍是唯一凭据，地址泄露也进不来。
安卓遥控 App（`TurboFetch-Remote`）设置页填整段地址即可，支持 `http://IP:端口` 和 `https://域名` 两种形式。

### 设备列表（配对一次，以后点一下就重连）

电脑端勾「允许局域网访问」后会广播 UDP 47812 信标（设备名 / 端口 / 局域网 IPv4 / 全局 IPv6 / 公网 IPv4 / 设备 ID），App 的「设备」页可以：

- 扫描局域网自动发现电脑，第一次填 token 即保存；
- 记住每台电脑的所有候选地址，连接时按「局域网 → 公网 IPv6/IPv4 → 隧道 https」顺序自动挑一个能通的；
- 打开 App 自动连回上次那台，长按删除配对记录。

设备 ID 是 token 的 sha256 前 10 位，只用于识别同一台机器，不能用于认证；token 永远不广播，也不随信标外泄。

## 免责声明

本软件仅供学习网络协议、突破 CDN 限速等技术交流使用，请勿用于下载未经授权的 Galgame 资源。

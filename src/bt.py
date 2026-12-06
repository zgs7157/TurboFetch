# -*- coding: utf-8 -*-
"""BT 引擎：磁力链接 / .torrent 种子文件，基于 libtorrent。

BT 的"多连接"是协议自带的：一个种子里同时从几十上百个 peer 拉不同分片，
所以这里不自己写分块逻辑，只做：
1. 会话调优（全局连接上限、无速率限制、DHT/LSD/UPnP 全开、千兆级请求队列）；
2. 把 libtorrent 的统计翻译成与 HTTP 引擎一致的字段（total/done/speed/status），
   让界面层不用区分两种任务；
3. 暂停 = 断点保留（分片文件留在原地，下次重新 add 时 libtorrent 会校验已有分片接着下）；
4. 完成即停止做种，删任务不删文件用 remove，取消才 delete_files。

记录自己踩的坑：
- libtorrent 2.x 的 status.num_peers 已被 num_connections 取代，两个都要兼容读取；
- 磁力链接在拿到元数据之前 total 是 0，进度条必须显示"获取元数据"而不是 0%；
- 同一个 session 反复 add/remove 会累积状态，暂停/继续干脆每次重建 session，简单可靠。
"""

from __future__ import annotations

import os
import threading
import time
import urllib.parse

try:
  import libtorrent as lt
except Exception as _e:  # 打包漏了依赖时不要整程序崩掉
  lt = None
  _IMPORT_ERR = f"{type(_e).__name__}: {_e}"
else:
  _IMPORT_ERR = ""


class BtError(Exception):
  pass


def _state_name(s) -> str:
  try:
    return str(s.state)
  except Exception:
    return ""


class BtDownloader:
  """与 engine.Downloader 接口兼容的 BT 下载器。run() 阻塞；pause()/cancel() 可跨线程调用。"""

  def __init__(self, src: str, dest_dir: str, connections: int = 0, sink=None,
               extra_peers=None, listen_port: str = "0.0.0.0:6881-6890"):
    self.url = src.strip()
    self.dest_dir = dest_dir
    self.connections = connections or 0
    self.sink = sink
    self.extra_peers = list(extra_peers or [])
    self.listen_port = listen_port

    self.total = 0
    self.done = 0
    self.speed = 0.0
    self.filename = ""
    self.dest_path = ""
    self.part_path = ""
    self.meta_path = ""
    self.status = "idle"
    self.message = ""
    self.active_conns = 0
    self.peers = 0
    self.seeds = 0

    self._pause = threading.Event()
    self._cancel = threading.Event()
    self._lock = threading.Lock()

  # ---------------- 对外控制 ----------------
  def pause(self):
    self._pause.set()

  def cancel(self):
    self._cancel.set()

  def log(self, text: str):
    if self.sink:
      try:
        self.sink("log", text)
      except Exception:
        pass

  # ---------------- 会话 ----------------
  def _settings(self) -> dict:
    # 上限给足：BT 靠 peer 数量堆速度，连接数就是带宽的水龙头
    conn_limit = 800
    if self.connections:
      conn_limit = max(200, min(2000, self.connections * 25))
    return {
      "listen_interfaces": self.listen_port,
      "connections_limit": conn_limit,
      "download_rate_limit": 0,          # 不限速
      "upload_rate_limit": 0,
      "active_downloads": 1,
      "active_limit": 9,
      "max_peerlist_size": 20000,
      "max_paused_peerlist_size": 4000,
      "request_queue_time": 3,
      "max_out_request_queue": 500,
      "max_allowed_in_request_queue": 2000,
      "whole_pieces_threshold": 16,
      "enable_dht": True,
      "enable_lsd": True,
      "enable_upnp": True,
      "enable_natpmp": True,
      "dht_bootstrap_nodes": "router.bittorrent.com:6881,dht.transmissionbt.com:6881,"
                             "router.utorrent.com:6881,router.bitcomet.com:6881",
      "alert_mask": 0,
    }

  def _add(self, ses):
    if self.url.lower().startswith("magnet:"):
      p = lt.parse_magnet_uri(self.url)
      p.save_path = self.dest_dir
      h = ses.add_torrent(p)
    else:
      ti = lt.torrent_info(self.url)
      p = lt.add_torrent_params()
      p.ti = ti
      p.save_path = self.dest_dir
      h = ses.add_torrent(p)
    for host, port in self.extra_peers:
      try:
        h.connect_peer((host, int(port)))
      except Exception:
        pass
    return h

  def _pick_dest(self, h, save_dir: str) -> str:
    try:
      ti = h.torrent_file()
      if ti is None:
        return os.path.join(save_dir, self.filename or "")
      files = ti.files()
      best, best_size = -1, -1
      for i in range(files.num_files()):
        sz = files.file_size(i)
        if sz > best_size:
          best, best_size = i, sz
      if best < 0:
        return os.path.join(save_dir, self.filename or "")
      return os.path.join(save_dir, files.file_path(best))
    except Exception:
      return os.path.join(save_dir, self.filename or "")

  def _peer_hints(self):
    """磁力里带的 x.pe=ip:port 直连提示，外加调用方显式给的 peer。"""
    hints = list(self.extra_peers)
    if self.url.lower().startswith("magnet:"):
      query = urllib.parse.urlsplit(self.url).query
      for part in query.split("&"):
        if part.lower().startswith("x.pe="):
          host, _, port = part[5:].rpartition(":")
          try:
            hints.append((host.strip("[]"), int(port)))
          except ValueError:
            pass
    return hints

  # ---------------- 主流程 ----------------
  def run(self):
    # 继续下载时复用同一个实例，必须先把上一轮的暂停标志清掉
    self._pause.clear()
    if lt is None:
      self.status = "error"
      self.message = "BT 引擎不可用（libtorrent 未打包）：" + _IMPORT_ERR
      self.log(f"[BT] {self.message}")
      return
    try:
      self._run()
    except BtError as e:
      self.status = "error"
      self.message = str(e)
      self.log(f"[BT 错误] {e}")
    except Exception as e:
      self.status = "error"
      self.message = f"{type(e).__name__}: {e}"
      self.log(f"[BT 错误] {type(e).__name__}: {e}")
    finally:
      self.active_conns = 0

  def _run(self):
    self.status = "probing"
    self.log("[BT] 建立会话（DHT / LSD / UPnP 全开，不限速）")
    ses = lt.session(self._settings())
    try:
      try:
        h = self._add(ses)
      except Exception as e:
        raise BtError(f"种子/磁力加载失败：{e}")

      last_piece = -1
      hints = self._peer_hints()
      last_hint = 0.0
      stall_warned = False
      t_start = time.time()
      while True:
        if self._cancel.is_set():
          self.log("[BT] 取消，删除已下分片")
          try:
            ses.remove_torrent(h, lt.options_t.delete_files)
          except Exception:
            try:
              ses.remove_torrent(h)
            except Exception:
              pass
          for _ in range(20):
            if not os.path.exists(self.dest_path or "\x00"):
              break
            time.sleep(0.1)
          self.status = "cancelled"
          return

        if self._pause.is_set():
          self.log("[BT] 暂停（分片已保留，继续时会校验后接着下）")
          try:
            h.pause()
          except Exception:
            pass
          self.status = "paused"
          return

        s = h.status()
        meta = bool(getattr(s, "has_metadata", False))
        if meta:
          self.total = int(getattr(s, "total_wanted", 0) or 0)
          self.done = int(getattr(s, "total_wanted_done", 0) or 0)
          self.speed = float(getattr(s, "download_rate", 0) or 0)
          self.peers = int(getattr(s, "num_peers", getattr(s, "num_connections", 0)) or 0)
          self.seeds = int(getattr(s, "num_seeds", 0) or 0)
          self.active_conns = self.peers
          nm = getattr(s, "name", "") or ""
          if nm and nm != self.filename:
            self.filename = nm
            self.dest_path = self._pick_dest(h, self.dest_dir)
          if self.status != "running":
            self.status = "running"
            self.log(f"[BT] 元数据就绪：{self.filename}，共 {self.total} 字节，开始多 peer 拉取")
          st = _state_name(s)
          if ("seeding" in st or "finished" in st or
              (self.total and self.done >= self.total)):
            self.speed = 0.0
            self.done = self.total
            self.status = "done"
            self.log("[BT] 下载完成，已停止做种")
            return
        else:
          self.status = "probing"
          self.speed = float(getattr(s, "download_rate", 0) or 0)
          self.peers = int(getattr(s, "num_peers", getattr(s, "num_connections", 0)) or 0)
          self.active_conns = self.peers
          nm = getattr(s, "name", "") or ""
          if nm:
            self.filename = nm
          # 元数据迟迟拿不到：x.pe 是要主动去连的，只连一次失败就永远 0 peer，必须重试
          if time.time() - last_hint > 5:
            last_hint = time.time()
            for host, port in hints:
              try:
                h.connect_peer((host, int(port)))
              except Exception:
                pass
          if not stall_warned and time.time() - t_start > 45 and self.peers == 0:
            stall_warned = True
            self.log("[BT] 45 秒还没连到任何 peer：这个种子可能没人做种，"
                     "或被网络/防火墙挡住；换个有做种的种子试试")
          if last_piece < 0:
            self.log("[BT] 正在从 peer 获取元数据（磁力链接第一步）")
            last_piece = 0

        time.sleep(0.3)
        t_last = time.time()
    finally:
      try:
        ses.pause()
      except Exception:
        pass
      del ses

"use strict";

const $ = (id) => document.getElementById(id);

async function load() {
  const cfg = await chrome.storage.local.get({
    baseUrl: "http://127.0.0.1:47810",
    token: "",
    logs: []
  });
  $("baseUrl").value = cfg.baseUrl;
  $("token").value = cfg.token;
  renderLogs(cfg.logs);
}

function renderLogs(logs) {
  const ul = $("logs");
  if (!logs || !logs.length) {
    ul.innerHTML = '<li class="empty">暂无记录</li>';
    return;
  }
  ul.innerHTML = "";
  logs.forEach((l) => {
    const li = document.createElement("li");
    const cls = l.status === "ok" ? "ok" : "bad";
    const time = new Date(l.at || Date.now()).toLocaleTimeString();
    const name = (l.url || "").split("/").pop() || l.url || "";
    const tag = l.via ? ` · ${escapeHtml(l.via)}` : "";
    li.innerHTML = `<div class="${cls}">${escapeHtml(l.source || "")}${tag} · ${escapeHtml(l.status)}</div>` +
      `<div class="meta">${escapeHtml(name)}</div><div class="meta">${time}${l.err ? " · " + escapeHtml(l.err) : ""}</div>`;
    ul.appendChild(li);
  });
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}

$("save").addEventListener("click", async () => {
  const baseUrl = $("baseUrl").value.trim().replace(/\/+$/, "");
  const token = $("token").value.trim();
  await chrome.storage.local.set({ baseUrl, token });
  const st = $("status");
  st.textContent = "已保存";
  st.className = "status ok";
});

$("test").addEventListener("click", async () => {
  const baseUrl = $("baseUrl").value.trim().replace(/\/+$/, "");
  const token = $("token").value.trim();
  const st = $("status");
  st.textContent = "检测中…";
  st.className = "status";
  try {
    const resp = await fetch(`${baseUrl}/health?token=${encodeURIComponent(token)}`);
    if (resp.ok) {
      st.textContent = "连接成功，下载器在线";
      st.className = "status ok";
    } else if (resp.status === 401) {
      st.textContent = "401：token 与下载器扩展面板不一致";
      st.className = "status err";
    } else {
      st.textContent = `HTTP ${resp.status}`;
      st.className = "status err";
    }
  } catch (e) {
    st.textContent = "连不上下载器：请先打开 TurboFetch 新版并确认地址为 127.0.0.1:47810";
    st.className = "status err";
  }
});

load();

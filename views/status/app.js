// 状态看板 · 前端：通过 AstrBot 的插件视图 Bridge 拉数据，每 5 秒刷新。
const bridge = window.AstrBotPluginView;
const cards = document.getElementById("cards");
const subtitle = document.getElementById("subtitle");

const IDLE_THRESHOLD = 300; // 与插件默认 idle_threshold_seconds 对齐

function fmtMins(ts) {
  if (!ts) return null;
  return Math.max(0, Math.round((Date.now() / 1000 - ts) / 60));
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function render(data) {
  const users = data.users || [];
  if (!users.length) {
    cards.innerHTML =
      '<div class="empty">还没有设备上报：在聊天里发 <code>/我的ID</code> 拿到会话 ID，填到采集脚本的 user 字段，然后跑采集脚本。</div>';
    subtitle.textContent = "暂无数据";
    return;
  }
  subtitle.textContent = `${users.length} 个会话 · 每 5 秒自动刷新`;
  cards.innerHTML = users
    .map((u) => {
      const devs = Object.entries(u.devices)
        .map(([label, dev]) => {
          const cls = !dev.online ? "off" : dev.idle_seconds > IDLE_THRESHOLD ? "away" : "";
          const state = !dev.online
            ? "离线"
            : dev.idle_seconds > IDLE_THRESHOLD
              ? `空闲 ${Math.round((dev.idle_seconds || 0) / 60)} 分钟`
              : "正在用";
          return `<div class="dev">
            <span class="chip ${cls}">${esc(label)}</span>
            <span class="win">${esc(dev.window) || "（无标题）"}</span>
            <div class="sub">${state} · ${Math.round(dev.report_age ?? 0)} 秒前上报</div>
          </div>`;
        })
        .join("");
      const mins = fmtMins(u.last_chat);
      const chat = mins === null ? "还没聊过" : `${mins} 分钟前`;
      return `<div class="card">
        <h3>${esc(u.umo)}</h3>
        ${devs}
        <div class="sub">距上次聊天：${chat}</div>
      </div>`;
    })
    .join("");
}

async function load() {
  try {
    const result = await bridge.apiGet("status");
    render(result);
  } catch (err) {
    subtitle.textContent = "读取失败：" + err;
  }
}

document.getElementById("btnRefresh").addEventListener("click", load);

await bridge.ready();
await load();
setInterval(load, 5000);

// 状态看板 · 前端：通过 AstrBot 的插件视图 Bridge 拉数据，每 5 秒自动刷新。
const bridge = window.AstrBotPluginView;
const cards = document.getElementById("cards");
const subtitle = document.getElementById("subtitle");
const summary = document.getElementById("summary");
const clock = document.getElementById("clock");

const IDLE_THRESHOLD = 300; // 与插件默认 idle_threshold_seconds 对齐

function fmtMins(ts) {
  if (!ts) return null;
  return Math.max(0, Math.round((Date.now() / 1000 - ts) / 60));
}

function fmtAgo(ts) {
  if (!ts) return "—";
  const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (s < 60) return `${s} 秒前`;
  if (s < 3600) return `${Math.round(s / 60)} 分钟前`;
  return `${Math.round(s / 3600)} 小时前`;
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

// 按设备名猜个图标，猜不到就用一个通用设备图标
function deviceIcon(label) {
  const s = String(label || "");
  if (s.includes("手机") || s.includes("phone") || s.includes("Phone")) return "📱";
  if (s.includes("电脑") || s.includes("PC") || s.includes("pc") || s.includes("笔记本")) return "💻";
  if (s.includes("平板") || s.includes("pad")) return "📲";
  return "📟";
}

function deviceState(dev) {
  if (!dev.online) return ["离线", "off"];
  if ((dev.idle_seconds || 0) > IDLE_THRESHOLD) return ["离开键盘", "away"];
  return ["正在用", "on"];
}

function renderSummary(users) {
  let on = 0, away = 0, off = 0;
  for (const u of users) {
    for (const dev of Object.values(u.devices || {})) {
      const [name] = deviceState(dev);
      if (name === "离线") off++;
      else if (name === "离开键盘") away++;
      else on++;
    }
  }
  summary.classList.remove("hidden");
  summary.innerHTML = ["on", "away", "off"].map((k, i) => {
    const conf = [
      ["在线", on, "on"],
      ["离开键盘", away, "away"],
      ["离线", off, "off"],
    ][i];
    return `<div class="stat ${conf[2]}"><b>${conf[1]}</b><span>${conf[0]}</span></div>`;
  }).join("");
}

function render(data) {
  const users = data.users || [];
  if (!users.length) {
    summary.classList.add("hidden");
    cards.innerHTML =
      '<div class="empty">还没有设备上报：在聊天里发 <code>/我的ID</code> 拿到会话 ID，填到采集脚本的 user 字段，然后跑采集脚本。</div>';
    subtitle.textContent = "暂无数据";
    return;
  }
  const label = data.label || "我";
  subtitle.textContent = `${label} 的设备 · 每 5 秒自动刷新`;
  renderSummary(users);
  cards.innerHTML = users
    .map((u) => {
      const devs = Object.entries(u.devices)
        .map(([label2, dev]) => {
          const [stateName, cls] = deviceState(dev);
          const idle = dev.idle_seconds || 0;
          const idlePct = Math.min(100, Math.round((idle / IDLE_THRESHOLD) * 100));
          const win = esc(dev.window) || "（无标题）";
          const note = dev.note ? `<div class="note">📌 ${esc(dev.note)}</div>` : "";
          const idleBarCls = cls === "on" ? "" : cls;
          return `<div class="dev">
            <div class="dev-row">
              <span class="dev-icon">${deviceIcon(label2)}</span>
              <span class="dev-name">${esc(label2)}</span>
              <span class="pill ${cls}">${stateName}</span>
            </div>
            <div class="win">${win}</div>
            <div class="bar"><i class="${idleBarCls}" style="width:${idlePct}%"></i></div>
            <div class="sub">空闲 ${Math.round(idle / 60)} 分钟 · ${Math.round(dev.report_age ?? 0)} 秒前上报</div>
            ${note}
          </div>`;
        })
        .join("");
      const mins = fmtMins(u.last_chat);
      const chat = mins === null ? "还没聊过" : `${mins} 分钟前`;
      const nudge = fmtAgo(u.last_nudge);
      const recentWindows = (u.activity || [])
        .map((a) => a.window)
        .filter(Boolean);
      const uniq = [...new Set(recentWindows)].slice(0, 6);
      const chips = uniq.length
        ? `<div class="chips">${uniq.map((w) => `<span class="chip">${esc(w)}</span>`).join("")}</div>`
        : "";
      const recentChat = (u.recent_chat || [])
        .slice(-4)
        .map((c) => `<div class="chat-line"><span class="who">用户</span>${esc(c.text)}</div>`)
        .join("");
      const chatBlock = recentChat ? `<div class="recent">${recentChat}</div>` : "";
      return `<div class="card">
        <div class="card-head">
          <h3>${esc(label)}</h3>
          <span class="chat-sub">距上次聊天：${chat}</span>
        </div>
        ${devs}
        ${chips}
        ${chatBlock}
        <div class="sub">上次主动消息：${nudge}</div>
      </div>`;
    })
    .join("");
}

function tickClock() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  clock.textContent = `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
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

tickClock();
setInterval(tickClock, 1000);

await bridge.ready();
await load();
setInterval(load, 5000);

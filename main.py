"""状态感知·主动消息 —— AstrBot 插件。

场景：AstrBot 跑在 NAS 的 Docker 里，人在电脑前或拿着手机。
插件在 NAS 上开一个带令牌保护的小 HTTP 服务；电脑上跑一个纯标准库的采集脚本，
每隔几十秒上报「人在不在、正在用什么软件、空闲了多久」；手机可以用自动化工具打卡，
或者干脆靠聊天本身算作活跃。于是 AI 知道你此刻在干什么——
你半天没理它，它也知道你是刚放下键盘，还是人根本不在。

流程：
1. 在聊天里发 ``/我的ID``，拿到你的会话 ID，填到插件 WebUI 配置的 ``user_id``；
2. 电脑运行 ``agent/windows_agent.py``（或 Linux 脚本），配置里只需填
   ``url`` + ``token``，定时 POST 状态（不用带 user，插件按 user_id 归属）；
3. 用户发消息后，``on_llm_request`` 钩子把「用户状态」作为本轮附加内容注入，
   AI 就能自然地说「你还在写代码啊」，而不是干巴巴地回一句「你好」；
4. AI（Agent 模式）还可以主动调用 ``get_user_status`` 工具查询最新状态；
5. （可选）主动消息：长时间没人理、设备显示人在线时，把「真实设备状态 +
   最近聊天」交给 AI 现编一句——你说「去睡觉了」但电脑还开着，它会点出这个
   反差；设备真离线就闭嘴不打扰（不再拿旧上下文瞎猜）。

零额外依赖：只用 Python 标准库。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

try:  # 新版 AstrBot：每轮变化的上下文走这里，不破坏提示词缓存
    from astrbot.core.agent.message import TextPart
except ImportError:  # 老版本没有这个模块
    TextPart = None  # type: ignore

try:  # 插件视图 API（WebUI「扩展功能」页面用；老版本没有则看板不可用，其余功能不受影响）
    from astrbot.api.web import json_response
except ImportError:  # noqa: BLE001
    json_response = None  # type: ignore

try:  # AstrBot 数据目录（v4.30.0+ 新路径；老版本走旧路径）
    from astrbot.api.util import get_astrbot_data_path
except ImportError:  # noqa: BLE001
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path  # type: ignore

PLUGIN_NAME = "astrbot_plugin_status_aware"
PLUGIN_VERSION = "1.5.0"

DEFAULT_PORT = 6118
MAX_ACTIVITY = 60  # 每人保留的活动记录条数
MAX_CHAT = 24  # 每人保留的最近聊天条数（供主动消息结合上下文）
INTENT_WINDOW = 1800.0  # 最近多少秒内的聊天算「刚说过」


# --------------------------------------------------------------------------- #
# 状态存储（线程安全，HTTP 线程与事件循环共用）
# --------------------------------------------------------------------------- #
class StatusStore:
    """设备状态 + 聊天活跃度 + 最近聊天的存储，JSON 落盘。

    结构：user(会话ID) -> {"last_chat", "last_nudge", "devices": {label: {...}},
    "activity": [...], "recent_chat": [{"ts", "text"}, ...]}
    采集脚本上报时直接带上 user，不再需要 /绑定设备。
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.RLock()
        self._users: dict[str, dict] = {}
        self._load()

    # ---------------- 持久化 ----------------
    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("users"), dict):
                self._users = data["users"]
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[status-aware] 状态文件读取失败，用空数据启动：{exc!r}")

    def save(self) -> None:
        with self._lock:
            snapshot = {"users": self._users}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[status-aware] 状态保存失败：{exc!r}")

    # ---------------- 上报 ----------------
    def report(self, device: str, user: str, *, idle_seconds: float, window: str = "",
               process: str = "", note: str = "") -> tuple[bool, str]:
        device = (device or "").strip()
        user = (user or "").strip()
        if not device or not user:
            return False, "缺少 device 或 user（会话 ID）字段"
        try:
            idle = max(0.0, float(idle_seconds))
        except (TypeError, ValueError):
            idle = 0.0
        now = time.time()
        with self._lock:
            user_rec = self._users.setdefault(user, self._blank_user())
            dev = user_rec.setdefault("devices", {}).setdefault(device, {})
            old_window = dev.get("window", "")
            new_window = (window or "").strip()[:120]
            # 连续使用追踪：窗口变了就重置起点；息屏/离线不记连续使用
            if new_window != old_window:
                dev["continuous_since"] = now
            if new_window == "息屏" or idle >= 999999:
                dev["continuous_since"] = 0
                # 记录息屏开始时间（用于睡醒检测）
                if not dev.get("screen_off_since"):
                    dev["screen_off_since"] = now
            else:
                # 从息屏恢复亮屏：检查息屏了多久
                off_since = float(dev.get("screen_off_since") or 0)
                if off_since and (now - off_since) >= 0:
                    dev["wake_up_pending"] = True
                dev["screen_off_since"] = 0
            dev.update({
                "last_report": now,
                "idle_seconds": int(idle),
                "window": new_window,
                "process": (process or "").strip()[:80],
                "note": (note or "").strip()[:120],
            })
            activity = user_rec.setdefault("activity", [])
            activity.append({
                "ts": now, "device": device,
                "window": dev["window"], "idle": int(idle),
            })
            del activity[:-MAX_ACTIVITY]
        self.save()
        return True, ""

    def peek(self, user: str) -> dict:
        """读某个会话的设备字典（只读视图，调用方不要改）。"""

        with self._lock:
            data = self._users.get(user)
            if not isinstance(data, dict):
                return {}
            devices = data.get("devices") or {}
            return {label: dict(dev) if isinstance(dev, dict) else {}
                    for label, dev in devices.items()}

    # ---------------- 聊天活跃度 ----------------
    def touch_chat(self, umo: str) -> None:
        umo = (umo or "").strip()
        if not umo:
            return
        with self._lock:
            user = self._users.setdefault(umo, self._blank_user())
            user["last_chat"] = time.time()
            user["nudge_count"] = 0  # 用户回复了，重置本轮主动消息计数
        self.save()

    def record_chat(self, umo: str, text: str) -> None:
        """记一条最近聊天（供主动消息结合上下文；只留最近 MAX_CHAT 条）。"""

        umo = (umo or "").strip()
        text = (text or "").strip()
        if not umo or not text:
            return
        with self._lock:
            user = self._users.setdefault(umo, self._blank_user())
            chat = user.setdefault("recent_chat", [])
            chat.append({"ts": time.time(), "text": text[:80]})
            del chat[:-MAX_CHAT]
        self.save()

    def recent_chat(self, umo: str, limit: int = 4) -> list[dict]:
        """最近几条用户发言（只读视图）。"""

        with self._lock:
            data = self._users.get(umo)
            if not isinstance(data, dict):
                return []
            return list((data.get("recent_chat") or [])[-limit:])

    # 意图关键词：用户明确说过「要睡觉/要出门」时，主动消息要顺着说，
    # 而不是拿着旧上下文瞎猜。
    SLEEP_WORDS = ("睡觉", "睡了", "晚安", "去睡", "休息了", "睡了呀", "睡了觉")
    AWAY_WORDS = ("下线", "出门", "出去了", "走了", "先走", "离开", "不在了", "溜了")

    def detect_intent(self, umo: str) -> str | None:
        """从最近 INTENT_WINDOW 秒内的聊天里识别「要去睡觉/出门」这类意图。

        返回 "sleep" / "away" / None。识别不到就当没有，尊重用户明确说过的安排。
        """

        with self._lock:
            data = self._users.get(umo)
            if not isinstance(data, dict):
                return None
            chat = list((data.get("recent_chat") or []))
        cutoff = time.time() - INTENT_WINDOW
        recent = [c for c in chat if float(c.get("ts") or 0) >= cutoff]
        for c in reversed(recent):  # 越新的消息越有发言权
            text = c.get("text") or ""
            if any(w in text for w in self.SLEEP_WORDS):
                return "sleep"
            if any(w in text for w in self.AWAY_WORDS):
                return "away"
        return None

    def mark_nudge(self, umo: str) -> None:
        with self._lock:
            user = self._users.setdefault(umo, self._blank_user())
            user["last_nudge"] = time.time()
            user["nudge_count"] = int(user.get("nudge_count") or 0) + 1
        self.save()

    def mark_break(self, umo: str) -> None:
        with self._lock:
            user = self._users.setdefault(umo, self._blank_user())
            user["last_break"] = time.time()
        self.save()

    # ---------------- 查询 ----------------
    def _blank_user(self) -> dict:
        return {"last_chat": None, "last_nudge": None, "last_break": None,
                "nudge_count": 0,
                "devices": {}, "activity": [], "recent_chat": []}

    def snapshot(self, umo: str | None = None) -> dict:
        """供 /状态 指令与 HTTP API 使用。"""
        now = time.time()
        with self._lock:
            if umo is not None:
                users = {umo: self._users.get(umo)}
            else:
                users = dict(self._users)
            umos = [(u, data) for u, data in users.items() if isinstance(data, dict)]
        out = {}
        for u, data in umos:
            devices = {}
            for label, dev in (data.get("devices") or {}).items():
                if not isinstance(dev, dict):
                    continue
                age = now - float(dev.get("last_report") or 0)
                continuous_since = float(dev.get("continuous_since") or 0)
                # 设备离线（超过 3 分钟没上报）就不再显示连续使用计时
                continuous_min = int((now - continuous_since) / 60) if continuous_since and age < 180 else 0
                devices[label] = {
                    "online": 0 <= age <= 1e9,
                    "report_age": round(age, 1),
                    "idle_seconds": dev.get("idle_seconds"),
                    "window": dev.get("window", ""),
                    "process": dev.get("process", ""),
                    "note": dev.get("note", ""),
                    "continuous_minutes": continuous_min,
                }
            out[u] = {
                "devices": devices,
                "last_chat": data.get("last_chat"),
                "last_nudge": data.get("last_nudge"),
                "last_break": data.get("last_break"),
                "activity": list((data.get("activity") or [])[-12:]),
                "recent_chat": list((data.get("recent_chat") or [])[-6:]),
            }
        return out

    def silence_minutes(self, umo: str) -> float | None:
        with self._lock:
            data = self._users.get(umo)
            if not isinstance(data, dict):
                return None
            ts = data.get("last_chat")
        if ts is None:
            return None
        return max(0.0, (time.time() - float(ts)) / 60.0)

    # ---------------- 状态文本 ----------------
    def render_status_text(self, umo: str, cfg_get) -> str:
        """给 /状态 指令看的人话版状态（顶部带上会话 ID，方便抄给采集脚本）。"""

        now = time.time()
        online_window = float(cfg_get("online_window_seconds", 90) or 90)
        idle_threshold = float(cfg_get("idle_threshold_seconds", 300) or 300)
        with self._lock:
            data = self._users.get(umo)
            devices = (data or {}).get("devices") or {}
        lines = [f"你的会话 ID：{umo}（插件配置 user_id / 采集脚本 user 填这个）"]
        for label, dev in devices.items():
            last_report = float(dev.get("last_report") or 0)
            age = now - last_report
            idle = float(dev.get("idle_seconds") or 0)
            window = dev.get("window") or "（无窗口标题）"
            if last_report == 0:
                state = "还没上报"
            elif age > online_window:
                state = f"离线（最后上报 {int(age)} 秒前）"
            elif idle >= idle_threshold:
                state = f"在电脑前，但 {int(idle // 60)} 分钟没操作了"
            else:
                state = f"在线，正在用「{window}」"
            lines.append(f"· {label}：{state}")
        chat = self.silence_minutes(umo)
        chat_line = (
            f"距上次和你聊天：{int(chat)} 分钟" if chat is not None else "还没和你聊过天"
        )
        head = "还没有设备上报：先跑电脑采集脚本（user 字段填上面的会话 ID）" if not lines else "设备状态："
        return "\n".join([lines[0], head, *lines[1:], chat_line])

    def activity_digest(self, umo: str, limit: int = 6) -> str:
        """最近在干什么（按窗口去重，取最近几条）。"""
        with self._lock:
            data = self._users.get(umo)
            items = list((data or {}).get("activity") or [])
        seen: list[str] = []
        for item in reversed(items):
            window = (item.get("window") or "").strip()
            if window and window not in seen:
                seen.append(window)
            if len(seen) >= limit:
                break
        if not seen:
            return ""
        return "最近在用：" + "、".join(f"「{w}」" for w in seen)


# --------------------------------------------------------------------------- #
# HTTP 服务（只负责接收采集脚本的上报；看板页面在 AstrBot WebUI 的扩展功能里）
# --------------------------------------------------------------------------- #
class _Bridge:
    """HTTP 线程与插件之间的窄接口。"""

    def __init__(self, store: StatusStore, config_get, logger_=None) -> None:
        self.store = store
        self.config_get = config_get
        self.logger = logger_ or logger

    def token(self) -> str:
        return str(self.config_get("token") or "").strip()

    def default_user(self) -> str:
        """插件配置里 user_id：脚本上报没带 user 时用它兜底归属。"""

        return str(self.config_get("user_id") or "").strip()

    def http_ok(self, device: str, payload: dict, status: int = 200) -> tuple[int, dict]:
        ok, err = self.store.report(
            device,
            str(payload.get("user") or ""),
            idle_seconds=payload.get("idle_seconds") or 0,
            window=payload.get("window") or "",
            process=payload.get("process") or "",
            note=payload.get("note") or "",
        )
        if not ok:
            return 400, {"ok": False, "error": err}
        return status, {"ok": True, "device": device,
                       "server_now": time.time()}


class _Handler(BaseHTTPRequestHandler):
    bridge: _Bridge | None = None  # 由插件启动时注入

    # 安静模式：不刷屏
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass

    def _check_token(self, parsed) -> bool:
        token = (self.bridge.token() if self.bridge else "") or ""
        if not token:
            return False  # 未配置令牌：一律拒绝，不给「空令牌=放行」留后门
        query = parse_qs(parsed.query)
        given = (self.headers.get("X-Status-Token")
                 or self.headers.get("Authorization", "").removeprefix("Bearer ")
                 or query.get("token", [""])[0])
        return secrets.compare_digest(given, token)

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: dict) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if not self._check_token(parsed):
            self._json(401, {"ok": False, "error": "令牌不对"})
            return
        if parsed.path == "/api/status":
            query = parse_qs(parsed.query)
            user = query.get("user", [""])[0]
            if not user.strip():
                self._json(400, {"ok": False, "error": "缺少 user 参数（会话 ID）"})
                return
            self._json(200, {"ok": True,
                             **(self.bridge.store.snapshot(user) or {})})
            return
        self._json(404, {"ok": False, "error": "接口不存在"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path not in ("/report", "/api/report"):
            self._json(404, {"ok": False, "error": "接口不存在"})
            return
        if not self._check_token(parsed):
            logger.info(
                f"[status-aware] 上报令牌不对（来自 {self.client_address[0]}）——"
                "采集脚本的 token 与插件配置不一致"
            )
            self._json(401, {"ok": False, "error": "令牌不对"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                raise ValueError("body 不是 JSON 对象")
        except Exception as exc:  # noqa: BLE001
            self._json(400, {"ok": False, "error": f"请求体解析失败：{exc}"})
            return
        device = str(payload.get("device") or "")
        if not device.strip():
            self._json(400, {"ok": False, "error": "缺少 device 字段"})
            return
        user = str(payload.get("user") or "").strip()
        if not user:
            user = self.bridge.default_user()  # 脚本没带 user，用插件配置兜底
        if not user:
            self._json(400, {"ok": False,
                             "error": "缺少 user：脚本没带，插件配置也没配 user_id"})
            return
        payload["user"] = user
        try:
            status, data = self.bridge.http_ok(device, payload)
        except Exception as exc:  # noqa: BLE001
            self.bridge.logger.warning(f"[status-aware] 上报处理异常：{exc!r}")
            self._json(500, {"ok": False, "error": "服务器内部错误"})
            return
        self._json(status, data)


def start_http_server(bridge: _Bridge, host: str, port: int):
    """在后台线程起 HTTP 服务；端口被占时返回 None。"""

    _Handler.bridge = bridge
    try:
        server = ThreadingHTTPServer((host, port), _Handler)
    except OSError as exc:
        logger.warning(f"[status-aware] HTTP 服务启动失败（{host}:{port}）：{exc}")
        return None
    thread = threading.Thread(target=server.serve_forever, name="status-http", daemon=True)
    thread.start()
    return server


# --------------------------------------------------------------------------- #
# 插件主体
# --------------------------------------------------------------------------- #
@register(PLUGIN_NAME, "AlsoLing", "AI 知道你此刻在用什么电脑/手机、在忙什么；主动消息结合真实设备状态+上下文", PLUGIN_VERSION)
class StatusAwarePlugin(Star):
    def __init__(self, context: Context, config=None) -> None:
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self._loop: asyncio.AbstractEventLoop | None = None
        with contextlib.suppress(RuntimeError):
            self._loop = asyncio.get_running_loop()

        self.store = StatusStore(
            Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME / "status.json"
        )

        # 令牌：用户自己在 WebUI 插件配置里填写（密码风格），插件不生成。
        # 没填就拒绝所有上报，避免「空令牌=放行」的后门。
        token = str(self.config.get("token") or "").strip()
        if not token:
            logger.warning(
                "[status-aware] 未配置 token：采集脚本的上报会被拒绝。"
                "请在 WebUI → 插件 → 状态感知 → 配置里填写 token"
                "（一串随机字符即可，采集脚本的 X-Status-Token 头要用它）。"
            )
        self._token = token

        bridge = _Bridge(
            self.store,
            lambda key, default=None: self.config.get(key, default),
            logger,
        )
        host = str(self.config.get("http_host") or "0.0.0.0").strip() or "0.0.0.0"
        try:
            port = int(self.config.get("http_port") or DEFAULT_PORT)
        except (TypeError, ValueError):
            port = DEFAULT_PORT
        self._server = start_http_server(bridge, host, port)
        self._http_port = port if self._server else None
        if self._server:
            logger.info(
                f"[status-aware] v{PLUGIN_VERSION} 状态感知·主动消息 已加载：状态服务 "
                f"http://0.0.0.0:{port} · get_user_status 工具已注册 · "
                f"user_id {'已配置' if str(self.config.get('user_id') or '').strip() else '未配置（将按消息会话归属）'}"
                f" · 主动消息 {'开（AI 结合设备状态+上下文生成）' if bool(self.config.get('proactive_enabled')) else '关'}"
            )
        else:
            logger.warning(
                f"[status-aware] 状态服务没起来，采集脚本暂时连不上；"
                "可在插件配置里换一个 http_port"
            )

        self._proactive_task: asyncio.Task | None = None
        self._break_task: asyncio.Task | None = None
        self._wake_up_task: asyncio.Task | None = None
        self._send_warned = False
        self._register_view_apis()
        self._warn_if_proactive_conflict()
        self._ensure_proactive_task()
        self._ensure_break_task()
        self._ensure_wake_up_task()

    # ------------------------------------------------------------------ 主动冒泡
    # 常见的「按沉默时间主动发消息」插件；同时开启会重复打扰，默认让位。
    KNOWN_PROACTIVE_PLUGINS = (
        "astrbot_plugin_proactive_chat",
        "astrbot_plugin_proactive_reply",
        "astrbot_plugin_angel_heart",
        "astrbot_plugin_private_companion",
    )

    def _installed_plugin_names(self) -> set[str]:
        """尽力探测当前进程已加载的插件名（各版本接口不同，失败就返回空集）。"""

        names: set[str] = set()
        pm = getattr(self.context, "plugin_manager", None)
        if pm is not None:
            plugins = getattr(pm, "plugins", None)
            if isinstance(plugins, dict):
                names.update(str(k) for k in plugins.keys())
            elif isinstance(plugins, (list, tuple)):
                names.update(str(getattr(p, "name", "") or "") for p in plugins)
        for owner in (self.context, pm):
            if owner is None:
                continue
            for getter_name in ("get_plugin", "get_plugin_instance"):
                getter = getattr(owner, getter_name, None)
                if not callable(getter):
                    continue
                for cand in self.KNOWN_PROACTIVE_PLUGINS:
                    try:
                        if getter(cand) is not None:
                            names.add(cand)
                    except Exception:  # noqa: BLE001
                        continue
        return names

    def _warn_if_proactive_conflict(self) -> None:
        """检测到别的主动消息插件时提示：本插件冒泡默认关闭，避免重复打扰。"""

        if bool(self._cfg("proactive_enabled", False)):
            return  # 用户手动开过了，尊重选择
        found = [n for n in self.KNOWN_PROACTIVE_PLUGINS
                 if n in self._installed_plugin_names()]
        if not found:
            return
        logger.info(
            "[status-aware] 检测到主动消息插件：" + "、".join(found)
            + "。本插件的主动冒泡保持关闭（避免与它们重复打扰）；"
            "如果想改用「设备显示在线才冒」这个更精准的模式，"
            "可在插件配置里手动打开 proactive_enabled（与已有插件建议二选一）。"
        )

    # ------------------------------------------------------------------ 扩展功能页面
    def _register_view_apis(self) -> None:
        """注册 WebUI「扩展功能 → 状态看板」用的接口（登录鉴权，不走令牌）。"""

        if json_response is None:
            return
        try:
            base = f"/{PLUGIN_NAME}"
            self.context.register_web_api(
                f"{base}/status", self._api_status, ["GET"], "状态看板数据"
            )
        except Exception as exc:  # noqa: BLE001 - 老版本没有 register_web_api
            logger.warning(f"[status-aware] 看板接口注册失败（不影响其他功能）：{exc!r}")

    async def _api_status(self):
        """返回所有已上报设备的状态快照（含看板显示名，替代会话 ID）。"""

        users = []
        for umo, data in self.store.snapshot().items():
            if data.get("devices"):
                users.append({"umo": umo, **data})
        return json_response({
            "ok": True,
            "label": str(self._cfg("dashboard_name") or "我"),
            "users": users,
        })

    # ------------------------------------------------------------------ 配置
    def _cfg(self, key: str, default=None):
        try:
            return self.config.get(key, default)
        except Exception:  # noqa: BLE001
            return default

    def _online_window(self) -> float:
        return float(self._cfg("online_window_seconds", 90) or 90)

    def _idle_threshold(self) -> float:
        return float(self._cfg("idle_threshold_seconds", 300) or 300)

    def _quiet_hours(self) -> tuple[bool, tuple[int, int]] | None:
        """解析免打扰时段；返回 (是否当前在免打扰内, (start, end))，格式无效返回 None。"""
        if not bool(self._cfg("quiet_hours_enabled", True)):
            return None
        raw = str(self._cfg("quiet_hours", "") or "").strip()
        m = re.match(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$", raw)
        if not m:
            return None
        h1, m1, h2, m2 = (int(x) for x in m.groups())
        start, end = h1 * 60 + m1, h2 * 60 + m2
        if start == end:
            return None
        now = time.localtime().tm_hour * 60 + time.localtime().tm_min
        if start < end:
            in_quiet = start <= now < end
        else:  # 跨午夜，如 23:00-08:00
            in_quiet = now >= start or now < end
        return in_quiet, (start, end)

    # ------------------------------------------------------------------ LLM 上下文注入
    def _target_user(self, event_umo: str) -> str:
        """状态归属：优先用插件配置里 user_id 指定的会话，否则用当前消息的会话。"""

        configured = str(self._cfg("user_id") or "").strip()
        return configured or event_umo

    @filter.on_llm_request()
    async def inject_status(self, event: AstrMessageEvent, req) -> None:
        """把「用户此刻在干什么」作为本轮附加内容注入，不动 system_prompt。"""

        logger.info("[status-aware] inject_status 钩子已触发")
        try:
            mode = str(self._cfg("inject_mode", "always") or "always")
            umo = (event.unified_msg_origin or "").strip()
            if not umo:
                logger.info("[status-aware] umo 为空，跳过")
                return
            user = self._target_user(umo)
            if mode == "off":
                logger.info(f"[status-aware] inject_mode=off，跳过注入（{user}）")
                return
            note = self._build_note(user)
            if note is None:
                logger.info(
                    f"[status-aware] 注入跳过：{user} 还没有设备数据"
                    "（采集脚本没在报？检查脚本 url/token 与插件端口 6118）"
                )
                return
            if mode == "after_silence":
                minutes = self.store.silence_minutes(user)
                threshold = float(self._cfg("silence_threshold_minutes", 15) or 15)
                # 没聊过 = 从装插件起就没理过它，属于「长时间没理」，照样注入。
                if minutes is not None and minutes < threshold:
                    logger.debug(f"[status-aware] {user} 距上次聊天 {int(minutes)} 分钟，未到阈值，跳过")
                    return
            parts = getattr(req, "extra_user_content_parts", None)
            if isinstance(parts, list):
                parts.append(_text_part(note))
                logger.info(
                    f"[status-aware] 已注入状态给 {user}"
                    f"（{len(self.store.peek(user))} 台设备，mode={mode}）"
                )
                return
            # 极老版本没有这个字段：退回 system_prompt（会破坏缓存，仅兜底）
            req.system_prompt = f"{getattr(req, 'system_prompt', '') or ''}\n{note}"  # type: ignore[attr-defined]
            logger.info(
                f"[status-aware] 已注入状态给 {user}（走 system_prompt 兜底，mode={mode}）"
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[status-aware] inject_status 异常：{exc!r}")

    def _build_note(self, umo: str) -> str | None:
        """拼一条简洁的状态说明；没有任何设备数据就返回 None，不打扰模型。"""

        now = time.time()
        online_window = self._online_window()
        idle_threshold = self._idle_threshold()
        devices = self.store.peek(umo)
        if not devices:
            return None
        lines = ["【用户状态｜来自状态感知插件：可自然地结合状态回应，别生硬复述数据；"
                 "需要最新状态时可主动调用 get_user_status 工具】"]
        for label, dev in devices.items():
            if not isinstance(dev, dict):
                continue
            last_report = float(dev.get("last_report") or 0)
            age = now - last_report
            idle = float(dev.get("idle_seconds") or 0)
            window = (dev.get("window") or "").strip()
            note_txt = (dev.get("note") or "").strip()
            if last_report == 0:
                lines.append(f"- {label}：还没上报（跑一下采集脚本就好）")
            elif age > online_window:
                lines.append(f"- {label}：离线（最后上报 {int(age)} 秒前）")
            elif idle >= idle_threshold:
                detail = f"，{int(idle // 60)} 分钟没操作" if idle >= 60 else ""
                lines.append(f"- {label}：在设备前但暂时没操作{detail}")
            else:
                detail = f"，正在用「{window}」" if window else ""
                if note_txt:
                    detail += f"（{note_txt}）"
                lines.append(f"- {label}：在线{detail}")
        minutes = self.store.silence_minutes(umo)
        if minutes is not None:
            lines.append(f"- 距上次和你聊天：{int(minutes)} 分钟")
        return "\n".join(lines)

    # ------------------------------------------------------------------ 聊天活跃度
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def track_chat(self, event: AstrMessageEvent):
        """记录「用户什么时候理过 AI、最近说了什么」。不回复、不拦截后续流程。"""

        text = (event.message_str or "").strip()
        if not text:
            return
        umo = (event.unified_msg_origin or "").strip()
        if umo:
            self.store.touch_chat(umo)
            self.store.record_chat(umo, text)

    # ------------------------------------------------------------------ AI 可主动调用的工具
    @filter.llm_tool(name="get_user_status")
    async def get_user_status(self, event: AstrMessageEvent):
        """查询用户此刻的设备状态：正在用什么软件、空闲了多久、距上次聊天多久。

        无需参数。返回插件配置里 user_id（没配则当前会话）对应的设备状态。
        用户超过一段时间没说话、你想知道TA此刻在干什么时调用它。
        """
        user = self._target_user((event.unified_msg_origin or "").strip())
        body = self.store.render_status_text(user, self._cfg)
        digest = self.store.activity_digest(user)
        if digest:
            body += "\n" + digest
        yield event.plain_result(body or "还没有设备上报。")

    # ------------------------------------------------------------------ 指令
    @filter.command("状态", alias={"status", "我的状态"})
    async def cmd_status(self, event: AstrMessageEvent):
        """查看自己的设备状态与最近活动。"""

        umo = (event.unified_msg_origin or "").strip()
        user = self._target_user(umo)
        body = self.store.render_status_text(user, self._cfg)
        digest = self.store.activity_digest(user)
        if digest:
            body += "\n" + digest
        yield event.plain_result(body or "还没有设备上报。")

    @filter.command("我的ID", alias={"我的会话ID", "id"})
    async def cmd_my_id(self, event: AstrMessageEvent):
        """查看当前会话 ID——填到插件 WebUI 配置的 user_id 字段。"""

        umo = (event.unified_msg_origin or "").strip()
        yield event.plain_result(
            f"你的会话 ID：\n{umo}\n\n"
            "把它填到插件 WebUI → 状态感知 → 配置里的 user_id 字段，"
            "采集脚本 agent_config.json 的 user 字段填一样的值。"
        )

    # ------------------------------------------------------------------ 主动冒泡
    def _ensure_proactive_task(self) -> None:
        if self._proactive_task is not None or self._loop is None:
            return
        if not bool(self._cfg("proactive_enabled", True)):
            return
        self._proactive_task = self._loop.create_task(self._proactive_loop())

    async def _proactive_loop(self) -> None:
        """每隔一段时间看一眼：谁很久没理 AI、但设备显示人在线 → 发条主动消息。"""

        try:
            while True:
                await asyncio.sleep(float(self._cfg("proactive_interval", 60) or 60))
                await self._maybe_nudge_all()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[status-aware] 主动消息循环退出：{exc!r}")

    async def _maybe_nudge_all(self) -> None:
        quiet = self._quiet_hours()
        if quiet and quiet[0]:
            return
        after = float(self._cfg("proactive_after_minutes", 60) or 60) * 60
        cooldown = float(self._cfg("proactive_cooldown_minutes", 120) or 120) * 60
        online_window = self._online_window()
        idle_threshold = self._idle_threshold()
        now = time.time()
        configured = str(self._cfg("user_id") or "").strip()
        users = [configured] if configured else list(self.store.snapshot().keys())
        for umo in users:
            try:
                await self._maybe_nudge(umo, now, after, cooldown, online_window, idle_threshold)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[status-aware] 冒泡检查失败（{umo}）：{exc!r}")

    async def _maybe_nudge(self, umo: str, now: float, after: float,
                           cooldown: float, online_window: float, idle_threshold: float) -> None:
        data = self.store.snapshot(umo).get(umo) or {}
        last_chat = data.get("last_chat")
        if not last_chat:
            return
        silence = now - float(last_chat)
        if silence < after:
            return
        # 频率控制：本轮沉默期间最多发 proactive_max_times 次，用户回复后重置
        max_times = int(self._cfg("proactive_max_times", 3) or 3)
        nudge_count = int(data.get("nudge_count") or 0)
        if nudge_count >= max_times:
            return  # 本轮已达上限，等用户回复后再开新一轮
        devices = data.get("devices") or {}
        active = []
        for label, dev in devices.items():
            idle = float(dev.get("idle_seconds") or 0)
            if dev.get("online") and idle < idle_threshold:
                active.append((label, dev))
        if not active:
            return  # 人不在，不打扰
        last_nudge = data.get("last_nudge")
        if last_nudge and (now - float(last_nudge)) < cooldown:
            return
        # 用户刚说过「去睡觉/要出门」：设备状态会说话——真离线就闭嘴不打扰；
        # 还在线就把这个反差交给 AI 自然地点出来，而不是拿旧上下文瞎猜。
        intent = self.store.detect_intent(umo)
        minutes = int(silence // 60)
        text = await self._compose_nudge(
            umo, minutes, active, intent,
            self._brief_status(active, devices),
            self._recent_context(umo),
        )
        self.store.mark_nudge(umo)
        try:
            await self.context.send_message(umo, MessageChain().message(text))
            logger.info(f"[status-aware] 主动消息 → {umo}：{text}")
        except Exception as exc:  # noqa: BLE001
            if not self._send_warned:
                self._send_warned = True
                logger.warning(
                    "[status-aware] 主动消息发送失败（平台可能不支持主动消息），"
                    f"冒泡功能已停用：{exc!r}"
                )

    # ------------------------------------------------------------------ 主动消息生成
    def _brief_status(self, active: list, devices: dict) -> str:
        """当前真实设备状态的人话摘要（在线的 + 离线的都提一句）。"""

        lines = []
        for label, dev in devices.items():
            idle = float(dev.get("idle_seconds") or 0)
            window = (dev.get("window") or "").strip()
            note = (dev.get("note") or "").strip()
            if not dev.get("online"):
                lines.append(f"- {label}：离线（没在报状态了）")
            elif idle >= 300:
                lines.append(f"- {label}：开着但 {int(idle // 60)} 分钟没操作")
            else:
                detail = f"，正在用「{window}」" if window else ""
                if note:
                    detail += f"（{note}）"
                lines.append(f"- {label}：在线{detail}")
        return "\n".join(lines) or "（没有设备数据）"

    def _recent_context(self, umo: str, limit: int = 4) -> str:
        """最近几轮用户说过的话（主动消息要结合上下文，而不是凭空猜）。"""

        lines = []
        for item in self.store.recent_chat(umo, limit):
            text = (item.get("text") or "").strip()
            if text:
                lines.append(f"- 用户：{text}")
        return "\n".join(lines) or "（最近没聊过什么）"

    async def _compose_nudge(self, umo: str, minutes: int, active: list,
                            intent: str | None, status_brief: str,
                            context_brief: str) -> str:
        """生成主动消息：优先让 AI 拿「真实设备状态 + 最近聊天」现编一句；
        LLM 不可用/失败/用户关掉时，退回固定模板。"""

        if not bool(self._cfg("proactive_use_llm", True)):
            return self._template_nudge(minutes, active, intent)
        llm_generate = getattr(self.context, "llm_generate", None)
        if not callable(llm_generate):
            return self._template_nudge(minutes, active, intent)
        try:
            provider_id = await self.context.get_current_chat_provider_id(umo=umo)
        except Exception:  # noqa: BLE001
            provider_id = None
        if not provider_id:
            return self._template_nudge(minutes, active, intent)
        custom_prompt = str(self._cfg("proactive_prompt") or "").strip()
        if custom_prompt:
            prompt = (
                custom_prompt + "\n\n"
                f"【设备状态】\n{status_brief}\n\n"
                f"【最近聊天】\n{context_brief}\n\n"
                f"【距上次聊天】{minutes} 分钟\n\n"
                "直接输出消息正文："
            )
        else:
            prompt = (
                "你是聊天机器人的「主动消息」生成器。用户很久没和你说话了，"
                "但设备状态数据显示TA可能还在。生成一句主动消息，要求：\n"
                "· 1-2 句，口语自然，像朋友随口说一句；\n"
                "· 结合【设备状态】和【最近聊天】，不要凭空猜用户在干什么；\n"
                "· 不要罗列数据、不要括号报数字；\n"
                "· 如果用户刚说要去睡觉/出门、但设备还开着，自然地点出这个反差；\n"
                "· 语气轻松、不催促。\n\n"
                f"【设备状态】\n{status_brief}\n\n"
                f"【最近聊天】\n{context_brief}\n\n"
                f"【距上次聊天】{minutes} 分钟\n\n"
                "直接输出消息正文："
            )
        try:
            resp = await llm_generate(chat_provider_id=provider_id, prompt=prompt)
            text = ((getattr(resp, "completion_text", None) or "") or "").strip()
            if text:
                logger.info(f"[status-aware] 主动消息由 AI 生成（{umo}）")
                return text
            logger.debug(f"[status-aware] AI 生成主动消息返回空（{umo}），用模板兜底")
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[status-aware] AI 生成主动消息失败（{umo}）：{exc!r}，用模板兜底")
        return self._template_nudge(minutes, active, intent)

    def _template_nudge(self, minutes: int, active: list, intent: str | None) -> str:
        """固定模板兜底（不开 AI 或生成失败时用）。"""

        label, dev = max(active, key=lambda kv: -float(kv[1].get("idle_seconds") or 0))
        window = (dev.get("window") or "").strip()
        if intent == "sleep":
            return "你说要去睡觉，但我看你电脑还开着——是睡不着，还是在赶最后一波？"
        if intent == "away":
            return "你说要出门，但我看你电脑还亮着——忘拿东西了吗？"
        detail = f"，我看你正在用「{window}」" if window else ""
        return f"（{minutes} 分钟没听到你消息了{detail}）在忙什么呀？回我一句呗～"

    # ------------------------------------------------------------------ 休息提醒
    def _ensure_break_task(self) -> None:
        if self._break_task is not None or self._loop is None:
            return
        if not bool(self._cfg("break_reminder_enabled", False)):
            return
        self._break_task = self._loop.create_task(self._break_loop())

    async def _break_loop(self) -> None:
        """每隔一段时间检查：谁连续盯着同一个 App 太久了 → 提醒休息。"""

        try:
            while True:
                await asyncio.sleep(float(self._cfg("break_interval", 120) or 120))
                await self._maybe_break_all()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[status-aware] 休息提醒循环退出：{exc!r}")

    async def _maybe_break_all(self) -> None:
        quiet = self._quiet_hours()
        if quiet and quiet[0]:
            return
        threshold = float(self._cfg("break_threshold_minutes", 30) or 30) * 60
        cooldown = float(self._cfg("break_cooldown_minutes", 120) or 120) * 60
        now = time.time()
        configured = str(self._cfg("user_id") or "").strip()
        users = [configured] if configured else list(self.store.snapshot().keys())
        for umo in users:
            try:
                await self._maybe_break(umo, now, threshold, cooldown)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[status-aware] 休息提醒检查失败（{umo}）：{exc!r}")

    async def _maybe_break(self, umo: str, now: float, threshold: float, cooldown: float) -> None:
        data = self.store.snapshot(umo).get(umo) or {}
        last_break = data.get("last_break")
        if last_break and (now - float(last_break)) < cooldown:
            return  # 冷却中，不重复提醒
        devices = data.get("devices") or {}
        for label, dev in devices.items():
            continuous = float(dev.get("continuous_minutes") or 0) * 60
            if continuous < threshold:
                continue
            # 找到了——连续使用超阈值
            window = (dev.get("window") or "").strip()
            minutes = int(continuous / 60)
            text = await self._compose_break(umo, label, window, minutes)
            self.store.mark_break(umo)
            try:
                await self.context.send_message(umo, MessageChain().message(text))
                logger.info(f"[status-aware] 休息提醒 → {umo}：{text}")
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[status-aware] 休息提醒发送失败（{umo}）：{exc!r}")
            return  # 一次只提醒一个设备

    async def _compose_break(self, umo: str, label: str, window: str, minutes: int) -> str:
        """生成休息提醒：优先 AI 结合状态生成，退回模板。"""

        if not bool(self._cfg("break_use_llm", True)):
            return self._template_break(label, window, minutes)
        llm_generate = getattr(self.context, "llm_generate", None)
        if not callable(llm_generate):
            return self._template_break(label, window, minutes)
        try:
            provider_id = await self.context.get_current_chat_provider_id(umo=umo)
        except Exception:  # noqa: BLE001
            provider_id = None
        if not provider_id:
            return self._template_break(label, window, minutes)
        prompt = (
            "你是聊天机器人的「休息提醒」生成器。设备状态显示用户连续盯着"
            f"「{label}」上的「{window}」已经 {minutes} 分钟了。生成一句简短的休息提醒，要求：\n"
            "· 1-2 句，口语自然，像朋友随口说一句；\n"
            "· 温和提醒，不说教、不唠叨；\n"
            "· 可以结合「连续使用时长」自然地说出来；\n"
            "· 不要罗列数据。\n\n"
            "直接输出消息正文："
        )
        try:
            resp = await llm_generate(chat_provider_id=provider_id, prompt=prompt)
            text = ((getattr(resp, "completion_text", None) or "") or "").strip()
            if text:
                return text
        except Exception:  # noqa: BLE001
            pass
        return self._template_break(label, window, minutes)

    def _template_break(self, label: str, window: str, minutes: int) -> str:
        """固定模板兜底。"""

        win = f"「{window}」" if window else "同一个 App"
        return f"在{label}上{win}已经连续 {minutes} 分钟了，起来活动活动吧～"

    # ------------------------------------------------------------------ 睡醒打招呼
    def _ensure_wake_up_task(self) -> None:
        if self._wake_up_task is not None or self._loop is None:
            return
        if not bool(self._cfg("wake_up_enabled", True)):
            return
        self._wake_up_task = self._loop.create_task(self._wake_up_loop())

    async def _wake_up_loop(self) -> None:
        """每隔一段时间检查：谁刚睡醒（息屏很久后亮屏）→ 发条早安。"""

        try:
            while True:
                await asyncio.sleep(float(self._cfg("wake_up_interval", 30) or 30))
                await self._maybe_wake_up_all()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[status-aware] 睡醒检测循环退出：{exc!r}")

    async def _maybe_wake_up_all(self) -> None:
        threshold = float(self._cfg("wake_up_threshold_hours", 4) or 4) * 3600
        cooldown = float(self._cfg("wake_up_cooldown_minutes", 30) or 30) * 60
        now = time.time()
        configured = str(self._cfg("user_id") or "").strip()
        users = [configured] if configured else list(self.store.snapshot().keys())
        for umo in users:
            try:
                await self._maybe_wake_up(umo, now, threshold, cooldown)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[status-aware] 睡醒检测失败（{umo}）：{exc!r}")

    async def _maybe_wake_up(self, umo: str, now: float, threshold: float, cooldown: float) -> None:
        data = self.store.snapshot(umo).get(umo) or {}
        devices = data.get("devices") or {}
        for label, dev in devices.items():
            if not dev.get("wake_up_pending"):
                continue
            # 确认息屏确实超过阈值（防止短暂灭屏误判）
            off_since = float(dev.get("screen_off_since") or 0)
            if off_since and (now - off_since) < threshold:
                continue
            window = (dev.get("window") or "").strip()
            text = await self._compose_wake_up(umo, label, window)
            # 清除标记
            with self.store._lock:
                dev_rec = self.store._users.get(umo, {}).get("devices", {}).get(label)
                if dev_rec:
                    dev_rec["wake_up_pending"] = False
                    dev_rec["last_wake_up"] = now
            self.store.save()
            try:
                await self.context.send_message(umo, MessageChain().message(text))
                logger.info(f"[status-aware] 睡醒打招呼 → {umo}：{text}")
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[status-aware] 睡醒打招呼发送失败（{umo}）：{exc!r}")
            return  # 一次只打一个设备

    async def _compose_wake_up(self, umo: str, label: str, window: str) -> str:
        """生成睡醒打招呼：优先 AI 结合状态生成，退回模板。"""

        if not bool(self._cfg("wake_up_use_llm", True)):
            return self._template_wake_up(label, window)
        llm_generate = getattr(self.context, "llm_generate", None)
        if not callable(llm_generate):
            return self._template_wake_up(label, window)
        try:
            provider_id = await self.context.get_current_chat_provider_id(umo=umo)
        except Exception:  # noqa: BLE001
            provider_id = None
        if not provider_id:
            return self._template_wake_up(label, window)
        recent = self.store.recent_chat(umo, 3)
        context_brief = "\n".join(f"- {c['text']}" for c in recent) or "（最近没聊过天）"
        prompt = (
            "你是聊天机器人的「早安/睡醒打招呼」生成器。用户刚睡醒打开手机/电脑。"
            f"设备状态显示TA在{label}上，正在用「{window}」。生成一句早安/打招呼消息，要求：\n"
            "· 1-2 句，口语自然，像朋友随口说一句；\n"
            "· 轻松愉快，不说教；\n"
            "· 可以结合最近聊过的话题自然地说；\n"
            "· 不要罗列数据。\n\n"
            f"【最近聊天】\n{context_brief}\n\n"
            "直接输出消息正文："
        )
        try:
            resp = await llm_generate(chat_provider_id=provider_id, prompt=prompt)
            text = ((getattr(resp, "completion_text", None) or "") or "").strip()
            if text:
                return text
        except Exception:  # noqa: BLE001
            pass
        return self._template_wake_up(label, window)

    def _template_wake_up(self, label: str, window: str) -> str:
        """固定模板兜底。"""

        win = f"，正在用「{window}」" if window else ""
        return f"早安～刚看到{label}亮屏了{win}，昨晚睡得好吗？"

    # ------------------------------------------------------------------ 生命周期
    async def terminate(self) -> None:
        """卸载/重载时收尾。"""

        if self._proactive_task is not None:
            self._proactive_task.cancel()
            self._proactive_task = None
        if self._break_task is not None:
            self._break_task.cancel()
            self._break_task = None
        if self._wake_up_task is not None:
            self._wake_up_task.cancel()
            self._wake_up_task = None
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:  # noqa: BLE001
                pass
            self._server = None
        self.store.save()


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _text_part(text: str):
    """构造本轮附加内容；优先用 TextPart，老版本退回 dict。"""

    if TextPart is not None:
        try:
            return TextPart(text=text)
        except Exception:  # noqa: BLE001
            pass
    return {"type": "text", "text": text}

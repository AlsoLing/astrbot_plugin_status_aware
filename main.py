"""状态感知 —— AstrBot 插件。

场景：AstrBot 跑在 NAS 的 Docker 里，人在电脑前或拿着手机。
插件在 NAS 上开一个带令牌保护的小 HTTP 服务；电脑上跑一个纯标准库的采集脚本，
每隔几十秒上报「人在不在、正在用什么软件、空闲了多久」；手机可以用自动化工具打卡，
或者干脆靠聊天本身算作活跃。于是 AI 知道你此刻在干什么——
你半天没理它，它也知道你是刚放下键盘，还是人根本不在。

流程：
1. 在聊天里发 ``/绑定设备 电脑``，把设备名绑到当前会话；
2. 电脑运行 ``agent/windows_agent.py``（或 Linux 脚本），定时 POST 状态；
3. 用户发消息后，``on_llm_request`` 钩子把「用户状态」作为本轮附加内容注入，
   AI 就能自然地说「你还在写代码啊」，而不是干巴巴地回一句「你好」；
4. （可选）长时间没人理、设备显示人在线时，机器人主动冒一句话。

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

PLUGIN_NAME = "astrbot_plugin_status_aware"
PLUGIN_VERSION = "1.0.0"

DEFAULT_PORT = 6118
MAX_ACTIVITY = 60  # 每人保留的活动记录条数


# --------------------------------------------------------------------------- #
# 状态存储（线程安全，HTTP 线程与事件循环共用）
# --------------------------------------------------------------------------- #
class StatusStore:
    """设备状态 + 绑定关系 + 聊天活跃度的存储，JSON 落盘。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.RLock()
        # device_label -> umo（/绑定设备 写入）
        self._bindings: dict[str, str] = {}
        # umo -> {"last_chat": float|None, "last_nudge": float|None,
        #         "devices": {label: {...}}, "activity": [...]}
        self._users: dict[str, dict] = {}
        self._load()

    # ---------------- 持久化 ----------------
    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                bindings = data.get("bindings")
                users = data.get("users")
                if isinstance(bindings, dict):
                    self._bindings = {str(k): str(v) for k, v in bindings.items()}
                if isinstance(users, dict):
                    self._users = users
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[status-aware] 状态文件读取失败，用空数据启动：{exc!r}")

    def save(self) -> None:
        with self._lock:
            snapshot = {"bindings": self._bindings, "users": self._users}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[status-aware] 状态保存失败：{exc!r}")

    # ---------------- 绑定 ----------------
    def bind(self, device: str, umo: str) -> bool:
        device = (device or "").strip()
        umo = (umo or "").strip()
        if not device or not umo:
            return False
        with self._lock:
            existed = self._bindings.get(device)
            self._bindings[device] = umo
            user = self._users.setdefault(umo, self._blank_user())
            user.setdefault("devices", {}).setdefault(device, {})
        if existed != umo:
            self.save()
        return existed != umo

    def unbind(self, device: str) -> bool:
        device = (device or "").strip()
        with self._lock:
            umo = self._bindings.pop(device, None)
            if umo:
                user = self._users.get(umo)
                if isinstance(user, dict):
                    user.get("devices", {}).pop(device, None)
        if umo:
            self.save()
        return umo is not None

    def umo_of(self, device: str) -> str | None:
        with self._lock:
            return self._bindings.get((device or "").strip())

    def peek(self, umo: str) -> dict:
        """读某个会话的设备字典（只读视图，调用方不要改）。"""

        with self._lock:
            data = self._users.get(umo)
            if not isinstance(data, dict):
                return {}
            devices = data.get("devices") or {}
            return {label: dict(dev) if isinstance(dev, dict) else {}
                    for label, dev in devices.items()}

    def devices_of(self, umo: str) -> list[str]:
        with self._lock:
            user = self._users.get(umo)
            if not isinstance(user, dict):
                return []
            return list(user.get("devices", {}).keys())

    # ---------------- 上报 ----------------
    def report(self, device: str, *, idle_seconds: float, window: str = "",
               process: str = "", note: str = "") -> tuple[bool, str]:
        device = (device or "").strip()
        umo = self.umo_of(device)
        if not umo:
            return False, "设备未绑定：请先在聊天里发 /绑定设备 " + (device or "设备名")
        try:
            idle = max(0.0, float(idle_seconds))
        except (TypeError, ValueError):
            idle = 0.0
        now = time.time()
        with self._lock:
            user = self._users.setdefault(umo, self._blank_user())
            dev = user.setdefault("devices", {}).setdefault(device, {})
            dev.update({
                "last_report": now,
                "idle_seconds": int(idle),
                "window": (window or "").strip()[:120],
                "process": (process or "").strip()[:80],
                "note": (note or "").strip()[:120],
            })
            activity = user.setdefault("activity", [])
            activity.append({
                "ts": now, "device": device,
                "window": dev["window"], "idle": int(idle),
            })
            del activity[:-MAX_ACTIVITY]
        self.save()
        return True, ""

    # ---------------- 聊天活跃度 ----------------
    def touch_chat(self, umo: str) -> None:
        umo = (umo or "").strip()
        if not umo:
            return
        with self._lock:
            user = self._users.setdefault(umo, self._blank_user())
            user["last_chat"] = time.time()
        self.save()

    def mark_nudge(self, umo: str) -> None:
        with self._lock:
            user = self._users.setdefault(umo, self._blank_user())
            user["last_nudge"] = time.time()
        self.save()

    # ---------------- 查询 ----------------
    def _blank_user(self) -> dict:
        return {"last_chat": None, "last_nudge": None,
                "devices": {}, "activity": []}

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
                devices[label] = {
                    "online": 0 <= age <= 1e9,
                    "report_age": round(age, 1),
                    "idle_seconds": dev.get("idle_seconds"),
                    "window": dev.get("window", ""),
                    "process": dev.get("process", ""),
                    "note": dev.get("note", ""),
                }
            out[u] = {
                "devices": devices,
                "last_chat": data.get("last_chat"),
                "last_nudge": data.get("last_nudge"),
                "activity": list((data.get("activity") or [])[-12:]),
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
        """给 /状态 指令看的人话版状态。"""
        now = time.time()
        online_window = float(cfg_get("online_window_seconds", 90) or 90)
        idle_threshold = float(cfg_get("idle_threshold_seconds", 300) or 300)
        with self._lock:
            data = self._users.get(umo)
            devices = (data or {}).get("devices") or {}
        lines = []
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
        head = "暂无设备上报，先跑一下电脑上的采集脚本吧" if not lines else "你的设备状态："
        return "\n".join([head, *lines, chat_line])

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

    def http_ok(self, device: str, payload: dict, status: int = 200) -> tuple[int, dict]:
        ok, err = self.store.report(
            device,
            idle_seconds=payload.get("idle_seconds") or 0,
            window=payload.get("window") or "",
            process=payload.get("process") or "",
            note=payload.get("note") or "",
        )
        if not ok:
            return 404, {"ok": False, "error": err}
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
            return True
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
            device = query.get("device", [""])[0]
            umo = query.get("user", [""])[0]
            if device:
                found = self.bridge.store.umo_of(device)
                if not found:
                    self._json(404, {"ok": False, "error": "设备未绑定"})
                    return
                umo = found
            self._json(200, {"ok": True,
                             **(self.bridge.store.snapshot(umo) or {})})
            return
        self._json(404, {"ok": False, "error": "接口不存在"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path not in ("/report", "/api/report"):
            self._json(404, {"ok": False, "error": "接口不存在"})
            return
        if not self._check_token(parsed):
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
@register(PLUGIN_NAME, "AlsoLing", "AI 知道你此刻在用什么电脑/手机、在忙什么", PLUGIN_VERSION)
class StatusAwarePlugin(Star):
    def __init__(self, context: Context, config=None) -> None:
        super().__init__(context)
        self.config = config if isinstance(config, dict) else {}
        self._loop: asyncio.AbstractEventLoop | None = None
        with contextlib.suppress(RuntimeError):
            self._loop = asyncio.get_running_loop()

        self.store = StatusStore(Path(__file__).resolve().parent / "data" / "status.json")

        # 令牌：没配就现场生成一个并写进 data/token.txt，方便采集脚本读取
        token = str(self.config.get("token") or "").strip()
        if not token:
            token = secrets.token_urlsafe(12)
            try:
                token_file = Path(__file__).resolve().parent / "data" / "token.txt"
                token_file.parent.mkdir(parents=True, exist_ok=True)
                token_file.write_text(token, encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[status-aware] 令牌文件写入失败：{exc}")
            try:
                self.config["token"] = token  # type: ignore[index]
            except Exception:  # noqa: BLE001 - 某些老版本配置对象只读
                pass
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
                f"[status-aware] 状态服务已启动：http://0.0.0.0:{port}（令牌 {_mask(token)}）"
            )
        else:
            logger.warning(
                f"[status-aware] 状态服务没起来，采集脚本暂时连不上；"
                "可在插件配置里换一个 http_port"
            )

        self._proactive_task: asyncio.Task | None = None
        self._send_warned = False
        self._register_view_apis()
        self._warn_if_proactive_conflict()
        self._ensure_proactive_task()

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
        """返回所有已绑定设备的状态快照。"""

        users = []
        for umo, data in self.store.snapshot().items():
            if data.get("devices"):
                users.append({"umo": umo, **data})
        return json_response({"ok": True, "users": users})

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
    @filter.on_llm_request()
    async def inject_status(self, event: AstrMessageEvent, req) -> None:
        """把「用户此刻在干什么」作为本轮附加内容注入，不动 system_prompt。"""

        mode = str(self._cfg("inject_mode", "after_silence") or "after_silence")
        if mode == "off":
            return
        umo = (event.unified_msg_origin or "").strip()
        if not umo:
            return
        note = self._build_note(umo)
        if note is None:
            return
        if mode == "after_silence":
            minutes = self.store.silence_minutes(umo)
            threshold = float(self._cfg("silence_threshold_minutes", 15) or 15)
            if minutes is None or minutes < threshold:
                return
        try:
            parts = getattr(req, "extra_user_content_parts", None)
            if isinstance(parts, list):
                parts.append(_text_part(note))
                return
            # 极老版本没有这个字段：退回 system_prompt（会破坏缓存，仅兜底）
            req.system_prompt = f"{getattr(req, 'system_prompt', '') or ''}\n{note}"  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[status-aware] 注入状态失败：{exc!r}")

    def _build_note(self, umo: str) -> str | None:
        """拼一条简洁的状态说明；没有任何设备数据就返回 None，不打扰模型。"""

        now = time.time()
        online_window = self._online_window()
        idle_threshold = self._idle_threshold()
        devices = self.store.peek(umo)
        if not devices:
            return None
        lines = ["【用户状态｜来自状态感知插件：可自然地结合状态回应，别生硬复述数据】"]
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
        """记录「用户什么时候理过 AI」。不回复、不拦截后续流程。"""

        text = (event.message_str or "").strip()
        if not text:
            return
        umo = (event.unified_msg_origin or "").strip()
        if umo:
            self.store.touch_chat(umo)

    # ------------------------------------------------------------------ 指令
    @filter.command("状态", alias={"status", "我的状态"})
    async def cmd_status(self, event: AstrMessageEvent):
        """查看自己的设备状态与最近活动。"""

        umo = (event.unified_msg_origin or "").strip()
        body = self.store.render_status_text(umo, self._cfg)
        digest = self.store.activity_digest(umo)
        if digest:
            body += "\n" + digest
        yield event.plain_result(body or "还没有绑定设备。")

    @filter.command("绑定设备")
    async def cmd_bind(self, event: AstrMessageEvent, device: str):
        """把设备名绑到当前会话：/绑定设备 电脑"""

        device = (device or "").strip()
        if not device:
            yield event.plain_result("用法：/绑定设备 电脑（设备名可以随意，比如 电脑、手机、工位机）")
            return
        umo = (event.unified_msg_origin or "").strip()
        is_new = self.store.bind(device, umo)
        yield event.plain_result(
            f"已绑定「{device}」→ 当前会话。" if is_new else f"「{device}」之前就绑在这个会话了。"
        )

    @filter.command("解绑设备")
    async def cmd_unbind(self, event: AstrMessageEvent, device: str):
        """解除绑定：/解绑设备 电脑"""

        device = (device or "").strip()
        if not device:
            yield event.plain_result("用法：/解绑设备 电脑")
            return
        if self.store.unbind(device):
            yield event.plain_result(f"已解绑「{device}」。")
        else:
            yield event.plain_result(f"「{device}」没有绑定记录。")

    @filter.command("设备列表", alias={"设备"})
    async def cmd_devices(self, event: AstrMessageEvent):
        """查看当前会话绑定了哪些设备。"""

        umo = (event.unified_msg_origin or "").strip()
        labels = []
        with self.store._lock:  # noqa: SLF001
            for label, bound in self.store._bindings.items():
                if bound == umo:
                    labels.append(label)
        if not labels:
            yield event.plain_result("这个会话还没绑定设备：/绑定设备 电脑")
            return
        now = time.time()
        lines = []
        for label in labels:
            dev = self.store.peek(umo).get(label) or {}
            age = now - float(dev.get("last_report") or 0)
            state = "离线" if age > self._online_window() else "在线"
            lines.append(f"· {label}：{state}"
                         + (f"，正在用「{dev.get('window')}」" if dev.get("window") else ""))
        yield event.plain_result("绑定设备：\n" + "\n".join(lines))

    # ------------------------------------------------------------------ 主动冒泡
    def _ensure_proactive_task(self) -> None:
        if self._proactive_task is not None or self._loop is None:
            return
        if not bool(self._cfg("proactive_enabled", True)):
            return
        self._proactive_task = self._loop.create_task(self._proactive_loop())

    async def _proactive_loop(self) -> None:
        """每隔一段时间看一眼：谁很久没理 AI、但设备显示人在线 → 冒一句。"""

        try:
            while True:
                await asyncio.sleep(float(self._cfg("proactive_interval", 60) or 60))
                await self._maybe_nudge_all()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[status-aware] 主动冒泡循环退出：{exc!r}")

    async def _maybe_nudge_all(self) -> None:
        quiet = self._quiet_hours()
        if quiet and quiet[0]:
            return
        after = float(self._cfg("proactive_after_minutes", 60) or 60) * 60
        cooldown = float(self._cfg("proactive_cooldown_minutes", 120) or 120) * 60
        online_window = self._online_window()
        idle_threshold = self._idle_threshold()
        now = time.time()
        for umo in list(self.store.snapshot().keys()):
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
        label, dev = max(active, key=lambda kv: -float(kv[1].get("idle_seconds") or 0))
        window = (dev.get("window") or "").strip()
        minutes = int(silence // 60)
        detail = f"，我看你正在用「{window}」" if window else ""
        text = (
            f"（{minutes} 分钟没听到你消息了{detail}）在忙什么呀？回我一句呗～"
        )
        self.store.mark_nudge(umo)
        try:
            await self.context.send_message(umo, MessageChain().message(text))
            logger.info(f"[status-aware] 主动冒泡 → {umo}：{text}")
        except Exception as exc:  # noqa: BLE001
            if not self._send_warned:
                self._send_warned = True
                logger.warning(
                    "[status-aware] 主动消息发送失败（平台可能不支持主动消息），"
                    f"冒泡功能已停用：{exc!r}"
                )

    # ------------------------------------------------------------------ 生命周期
    async def terminate(self) -> None:
        """卸载/重载时收尾。"""

        if self._proactive_task is not None:
            self._proactive_task.cancel()
            self._proactive_task = None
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


def _mask(token: str) -> str:
    return token[:4] + "…" + token[-2:] if len(token) > 8 else "（已生成）"

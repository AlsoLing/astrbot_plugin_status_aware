"""状态感知 · Windows 采集端。

跑在你自己电脑上，每隔 N 秒向 AstrBot 的状态服务上报一次：
  - 系统空闲秒数（多久没动键鼠，GetLastInputInfo）
  - 当前前台窗口标题（正在用哪个软件）
  - 前台窗口所属进程名（可选帮助）

用法：
  python windows_agent.py --url http://192.168.1.10:6118/report \
      --token <令牌> --device 电脑 --interval 30

也可以不传参数：先在同目录放一个 agent_config.json
  {"url": "http://192.168.1.10:6118/report", "token": "...", "device": "电脑", "interval": 30}
再双击 run_windows.bat 即可（pythonw 后台静默运行）。

测试：加 --once 只报一次就退出，方便确认链路通不通。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from ctypes import wintypes

HERE = os.path.dirname(os.path.abspath(__file__))

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


def idle_seconds() -> float:
    """距离上一次键鼠操作过了多少秒。"""

    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        return 0.0
    tick = kernel32.GetTickCount() - lii.dwTime
    return max(0.0, tick / 1000.0)


def active_window() -> tuple[str, str]:
    """返回 (窗口标题, 进程名)；锁屏/无前台窗口时标题为空。"""

    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return "", ""
    try:
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
    except Exception:  # noqa: BLE001
        title = ""
    proc_name = ""
    try:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        handle = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED
        if handle:
            name_buf = ctypes.create_unicode_buffer(260)
            size = wintypes.DWORD(260)
            if kernel32.QueryFullProcessImageNameW(handle, 0, name_buf, ctypes.byref(size)):
                proc_name = os.path.basename(name_buf.value)
            kernel32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        proc_name = ""
    return title, proc_name


def load_config_file() -> dict:
    path = os.path.join(HERE, "agent_config.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001
        print(f"[agent] 读取 agent_config.json 失败：{exc}")
        return {}


def parse_args() -> argparse.Namespace:
    defaults = load_config_file()
    parser = argparse.ArgumentParser(description="状态感知 · Windows 采集端")
    parser.add_argument("--url", default=defaults.get("url", ""),
                        help="上报地址，例如 http://192.168.1.10:6118/report")
    parser.add_argument("--token", default=defaults.get("token", ""),
                        help="访问令牌（插件 WebUI 配置里的 token）")
    parser.add_argument("--user", default=defaults.get("user", ""),
                        help="你的会话 ID（在聊天里发 /我的ID 获取）")
    parser.add_argument("--device", default=defaults.get("device", "电脑"),
                        help="设备名，比如 电脑、手机、工位机")
    parser.add_argument("--interval", type=float,
                        default=float(defaults.get("interval", 30)),
                        help="上报间隔（秒），默认 30")
    parser.add_argument("--once", action="store_true", help="只上报一次就退出（测试用）")
    return parser.parse_args()


def post(url: str, token: str, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    if token:
        req.add_header("X-Status-Token", token)
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 - 局域网地址
        resp.read()


def main() -> int:
    args = parse_args()
    url = (args.url or "").strip().rstrip("/")
    if not url:
        print("[agent] 缺少上报地址：用 --url 指定，或在 agent_config.json 里写 url")
        return 1
    if re.match(r"^(https?://)?0\.0\.0\.0([:/]|$)", url):
        print("[agent] url 不能写 0.0.0.0——那是服务端的监听地址，不是可连接的地址。")
        print("[agent] 请改成 NAS 的局域网 IP，例如 http://192.168.1.10:6118/report")
        return 1
    token = (args.token or "").strip()
    if not (args.user or "").strip():
        print("[agent] 提示：agent_config.json 没填 user，将不带 user 上报（插件用配置的 user_id 兜底归属）。")
    interval = max(5.0, float(args.interval))
    print(f"[agent] 上报 {url} · 设备「{args.device}」· 间隔 {interval:g}s"
          + ("（令牌缺失，上报会被拒绝）" if not token else ""))

    failures = 0
    while True:
        try:
            title, proc = active_window()
            payload = {
                "device": args.device,
                "idle_seconds": int(idle_seconds()),
                "window": title,
                "process": proc,
            }
            if (args.user or "").strip():
                payload["user"] = args.user.strip()
            post(url, token, payload)
            failures = 0
            print(f"[agent] {time.strftime('%H:%M:%S')} ok · {payload['idle_seconds']}s idle"
                  + (f" · {title[:40]}" if title else " · （无前台窗口，可能锁屏）"))
        except urllib.error.HTTPError as exc:
            failures += 1
            print(f"[agent] 上报被拒绝 HTTP {exc.code}：{exc.read().decode('utf-8', 'ignore')[:200]}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"[agent] 上报失败（{failures} 连）：{exc!r}")
        if args.once:
            break
        time.sleep(interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())

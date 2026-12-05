"""状态感知 · Linux 采集端（X11）。

依赖系统里两个小工具（多数桌面发行版自带或一条命令可装）：
  xprintidle   —— 系统空闲毫秒数
  xdotool      —— 取当前前台窗口标题

    sudo apt install xprintidle xdotool     # Debian/Ubuntu
    sudo dnf install xprintidle xdotool    # Fedora

Wayland 会话下 xdotool 拿不到前台窗口，脚本会退化为只报空闲时间（窗口为空），
AI 至少能知道「人在不在」。

用法与 Windows 版相同：
  python linux_agent.py --url http://192.168.1.10:6118/report --token <令牌> --device 电脑
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def load_config_file() -> dict:
    path = os.path.join(HERE, "agent_config.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def sh(cmd: str) -> str:
    try:
        out = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=3)
        return (out.stdout or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def collect() -> dict:
    idle_ms = sh("xprintidle")
    window = sh("xdotool getactivewindow getwindowname 2>/dev/null") if sh("command -v xdotool") else ""
    try:
        idle = int(float(idle_ms or 0))
    except ValueError:
        idle = 0
    return {"idle_seconds": int(idle // 1000), "window": window}


def post(url: str, token: str, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    if token:
        req.add_header("X-Status-Token", token)
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 - 局域网地址
        resp.read()


def main() -> int:
    defaults = load_config_file()
    parser = argparse.ArgumentParser(description="状态感知 · Linux 采集端")
    parser.add_argument("--url", default=defaults.get("url", ""))
    parser.add_argument("--token", default=defaults.get("token", ""))
    parser.add_argument("--user", default=defaults.get("user", ""))
    parser.add_argument("--device", default=defaults.get("device", "电脑"))
    parser.add_argument("--interval", type=float, default=float(defaults.get("interval", 30)))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()

    url = (args.url or "").strip().rstrip("/")
    if not url:
        print("[agent] 缺少上报地址：--url 或 agent_config.json 里的 url")
        return 1
    interval = max(5.0, float(args.interval))
    print(f"[agent] 上报 {url} · 设备「{args.device}」· 间隔 {interval:g}s")

    failures = 0
    while True:
        try:
            payload = {"device": args.device, **collect()}
            if (args.user or "").strip():
                payload["user"] = args.user.strip()
            post(url, (args.token or "").strip(), payload)
            failures = 0
            print(f"[agent] {time.strftime('%H:%M:%S')} ok · {payload['idle_seconds']}s idle"
                  + (f" · {payload['window'][:40]}" if payload["window"] else ""))
        except urllib.error.HTTPError as exc:
            failures += 1
            print(f"[agent] 上报被拒绝 HTTP {exc.code}")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"[agent] 上报失败（{failures} 连）：{exc!r}")
        if args.once:
            break
        time.sleep(interval)
    return 0


if __name__ == "__main__":
    sys.exit(main())

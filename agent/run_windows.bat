@echo off
rem 状态感知 · Windows 采集端启动器（静默后台运行）
rem 首次使用：先在同目录放好 agent_config.json：
rem   {"url": "http://192.168.1.10:6130/report", "token": "这里填令牌", "device": "电脑", "interval": 30}
rem 想看到运行日志就把下面 pythonw 改成 python。
cd /d "%~dp0"
start "" pythonw windows_agent.py
exit /b 0

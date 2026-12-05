# 手机接入

## 推荐方式：安装 APK

仓库附带一个轻量 Android APK（`phone_agent/app/build/outputs/apk/debug/app-debug.apk`），
安装后填好上报地址和令牌即可。功能：

- 前台应用检测（UsageStatsManager + ActivityManager 兜底）
- 媒体播放监控（Spotify/B站/QQ音乐等 20+ 播放器通知）
- 设备状态（电量、充电、网络类型、屏幕亮灭）
- 后台保活（前台 Service + 电池优化白名单 + 开机自启）

首次使用授权三项：使用情况访问、通知访问、电池优化白名单。

多设备时，每台手机在 APK 里把「设备名」改成不同的（如「手机A」「手机B」）。

## 备选方式：自动化工具（无 APK 环境）

如果不想装 APK，Android 可以用自动化工具上报：

- **MacroDroid**（免费）：App 切换 + 亮屏时 HTTP 上报前台应用
- **Tasker**（付费）：定时心跳 + AutoInput 读前台应用
- **Termux + Shizuku**（零付费）：脚本循环上报，最像电脑端 agent

上报接口：`POST http://NAS的IP:6118/report`，请求头 `X-Status-Token: <令牌>`，
JSON body：`{"device": "手机", "idle_seconds": 0, "window": "前台App名", "process": "包名"}`。

iOS 只能用快捷指令自动化做「打开 App 时」的事件上报，没有后台定时能力。

## 注意事项

- 上报间隔别超过 60 秒，否则插件默认 90 秒的在线判定会标记离线
  （或把插件 `online_window_seconds` 调大到 300）
- 手机拿不到「多久没碰屏幕」的精确值，上报 `idle_seconds=0`
  （AI 对手机的判断是「亮屏 = 在线」，锁屏 = 离线）

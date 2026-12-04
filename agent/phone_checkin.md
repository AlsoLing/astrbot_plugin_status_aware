# 手机接入

手机没有方便的常驻脚本环境，但有两个层次的接法，按需求选：

## 方式一：自动化工具打卡（推荐，能报「人在用手机」）

手机装一个自动化工具（Android：Tasker / MacroDroid；iOS：快捷指令），
在「点亮屏幕 / 解锁」时发一次心跳上报，让插件知道你刚拿起手机。

以 Android Tasker 为例，新建一个 Task「状态打卡」：

- **Action 1：HTTP Get**（或 Net → HTTP Request）
  - Server: `POST`，URL 填 `http://192.168.1.10:6130/report`
  - Headers：`Content-Type: application/json`；`X-Status-Token: <令牌>`
  - Body：
    ```json
    {"device": "手机", "idle_seconds": 0, "window": "手机亮屏", "process": ""}
    ```
- **Profile 触发器**：State → Display → Screen On（或 Variable `%SCREEN` 为 `on`）

MacroDroid 同理：触发器选「屏幕开启」，动作选「HTTP 请求」。

iOS 快捷指令没有后台定时能力，只能做「打开快捷指令时打卡」或手动点一下；
更省事的做法是下面的方式二。

> 注意：手机和 NAS 要能互通（同一 WiFi，或 NAS 有可达的地址）。
> 令牌就是插件 WebUI 里配的 token，或插件目录 `data/token.txt` 里的内容。

## 方式二：不算「实时状态」，但聊天就是活跃

手机上的 QQ / Telegram / 微信等聊天本身就是活动——插件会记录每条消息的
时间戳（`last_chat`）。所以即使手机不打卡：
- AI 也知道你「多久没理它」（`after_silence` 注入和主动冒泡都依赖这个）；
- 你在手机上打字时发消息，AI 会按正常对话处理。

也就是说：**手机打卡提供「你在用手机」，聊天记录提供「你在跟它说话」**，
两者组合起来，AI 对你手机端的感知已经够用了。

## 设备名

上报里的 `device` 字段要和聊天里 `/绑定设备 手机` 用的名字一致（随意命名）。

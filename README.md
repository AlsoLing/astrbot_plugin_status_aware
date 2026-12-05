# 状态感知·主动消息

AstrBot 跑在 NAS 的 Docker 里，人在电脑前或拿着手机——这个插件让 AI **知道你此刻在干什么**：

- 电脑上跑一个采集脚本，上报「正在用什么软件、空闲了多久」；
- 手机上装一个轻量 APK，前台应用、媒体播放、电量、网络全上报；
- 你发消息时，AI 的上下文里会带上「你正在用 VS Code、47 分钟没理我了」，
  于是它能自然地说「你还在写代码啊」，而不是干巴巴回一句「你好」；
- 主动消息：长时间没人理、设备显示人在线时，把**真实设备状态 + 最近聊天**
  一起交给 AI 生成一句话——你说「去睡觉了」但电脑还开着，它会点出这个反差；
  设备真离线就闭嘴不打扰；
- 休息提醒：连续盯着同一个 App 太久，AI 温和地提醒你起来活动一下。

## 一、安装插件

**方式 A：GitHub 拉库**

```bash
git clone https://github.com/AlsoLing/astrbot_plugin_status_aware.git
# 放进 AstrBot 的插件目录：
#   Docker 部署：/AstrBot/data/plugins/astrbot_plugin_status_aware/
```

**方式 B：WebUI 安装**

AstrBot WebUI → 插件 → 右上角 `➕` → 从 Git 安装，填仓库地址
`https://github.com/AlsoLing/astrbot_plugin_status_aware.git`。

装好后刷新、重载插件；启动日志会打印状态服务端口。

## 二、NAS / Docker 侧（一次性）

状态服务跑在 AstrBot 容器里，端口要映射出来：

```yaml
# docker-compose.yml（AstrBot 服务）
ports:
  - "6185:6185"   # AstrBot WebUI（你已有的）
  - "6118:6118"   # 状态感知 · 状态服务 ← 加这一行
```

令牌：**自己在 WebUI → 插件 → 状态感知·主动消息 → 配置里填 `token`**（一串随机字符，
像密码一样，插件不自动生成）。采集脚本的 `X-Status-Token` 头要填一样的。
留空时所有上报都会被拒绝。

## 三、电脑侧

双击 `agent\run_windows.bat` 即可——自动检测 Python，有就跑 Python 版，
没有就退到 PowerShell 版（Windows 自带）。日志写在 `agent\agent.log`。

配置 `agent\agent_config.json`（可复制 `agent_config.example.json` 改名）：

```json
{
  "url": "http://192.168.1.10:6118/report",
  "token": "这里填插件配置里的 token",
  "device": "电脑",
  "interval": 30
}
```

> `user` 字段可不填——插件配置里填了 `user_id` 后，上报自动归属。

**开机自启**：把 `run_windows.bat` 的快捷方式放进 `Win+R → shell:startup` 打开的文件夹。

### Linux

```bash
sudo apt install xprintidle xdotool
python3 agent/linux_agent.py --url http://192.168.1.10:6118/report --token <令牌> --device 电脑
```

## 四、手机侧

安装 `app-debug.apk`（在 `phone_agent/app/build/outputs/apk/debug/`），
打开后填上报地址和令牌，点「开始采集」。

首次使用需授权三项：
- **使用情况访问** → 读取前台应用名
- **通知访问** → 检测媒体播放（Spotify/B站/QQ音乐等）
- **电池优化白名单** → 后台保活

多设备时，每台手机在 APK 里把「设备名」改成不同的（如「手机A」「手机B」）。

## 五、配置会话 ID

在你想让 AI 感知的那个会话（通常是私聊）里发 `/我的ID`，机器人回复你的
**会话 ID**（格式如 `ATRI:FriendMessage:12345678`）。

把它填到 **WebUI → 插件 → 状态感知·主动消息 → 配置 → `user_id`**——之后状态注入、
主动消息、AI 的 `get_user_status` 工具都以这个会话为准。

查看状态随时发 `/状态`。

## 六、AI 什么时候知道你在干什么

| 场景 | 效果 |
| --- | --- |
| 你发消息（默认 `inject_mode=always`） | **每轮**都带上设备状态，AI 自然接住「你还在写代码啊」 |
| **AI 想知道你此刻在干什么（Agent 模式）** | **主动调用 `get_user_status` 工具**，拿到正在用的软件、空闲多久等最新状态 |
| 超过 `proactive_after_minutes` 没理它，但设备显示你在线 | 主动消息：把**真实设备状态 + 最近聊天**交给 AI 生成一句话——你说「去睡觉了」但电脑还开着，它会点出反差；设备真离线就不发（有冷却 + 免打扰时段） |
| 连续盯着同一个 App 超过 `break_threshold_minutes` | 休息提醒：AI 结合「连续使用时长 + 正在用的 App」生成一句温和的休息提醒 |

注入走 `extra_user_content_parts`（每轮附加内容），**不动 system_prompt**，
不会破坏模型服务商的提示词缓存。

### 和别的主动消息插件的关系

主动消息和休息提醒**默认关闭**，避免和 proactive_chat 这类插件打架：
- 启动时自动探测进程里已知的主动消息插件，检测到就保持关闭并记录日志；
- 手动打开 `proactive_enabled` / `break_reminder_enabled` 才会启用；
- 两者**建议二选一**：本插件的特点是「设备显示你在线才发」+「发之前结合
  真实状态与最近聊天生成」——纯沉默计时的插件在你离开电脑时也会发、且只会拿
  旧上下文瞎猜，本插件不会，更精准。

状态注入（核心功能）和主动消息/休息提醒（可选功能）完全解耦，关了也不影响 AI
知道你干什么。

## 七、看板

AstrBot WebUI → **扩展功能 → 状态看板**（插件卡片进入），每 5 秒自动刷新：
在线/离开/离线汇总、每个设备一张独立卡片（图标 + 状态标签 + 正在用的软件 +
空闲进度条 + 连续使用时长）。

卡片顶部显示的是**看板显示名**（插件配置 `dashboard_name`，默认「我」），
**不显示会话 ID**，避免暴露账号信息。

## 八、隐私与安全

- 所有数据只落在插件 `data/` 目录（`status.json`），不上传任何第三方；
- HTTP 接口必须带令牌（`X-Status-Token` 头或 `?token=`），局域网内其他人
  无法伪造你的状态；
- 采集脚本只读系统「空闲时间 + 窗口标题」这两个元数据，**不看内容**，
  不截屏、不记录键鼠动作；
- 想彻底停用：在插件配置里把 `inject_mode` 设为 `off`、`proactive_enabled`
  和 `break_reminder_enabled` 设为 `false`，或直接停用插件。

## 九、常见问题

- **上报被拒绝 401**：令牌不对。脚本/APK 的 `token` 与插件 WebUI 配置里的
  `token` 不一致（令牌自己填，两边要一样）。
- **看板有数据但 AI 看不见状态**，按顺序查：
  1. **inject_mode**：默认 `always`（每轮都注入）。如果改成了 `after_silence`，
     就要距上次聊天超过 `silence_threshold_minutes`（15 分钟）才注入——
     天天连续聊天的话 AI 拿不到状态是正常设计；
  2. **user_id**：插件配置里填了 `user_id`，采集脚本就不用填 user；
     两边都空的话数据没有归属，注入和工具都查不到。
- **插件更新了但 AI 还是老样子**：插件装进目录后，还要在 WebUI → 插件列表里
  **手动启用**该插件（禁用状态下不加载任何功能）；更新后确认开关还是开的。
- **AI 的工具列表里没有 `get_user_status`**（插件 1.1.0+ 才有），按顺序查：
  1. **看 AstrBot 启动日志**有没有这行：`[status-aware] v1.1.x 已加载：状态服务
     http://0.0.0.0:6118 · get_user_status 工具已注册 · user_id 已配置/未配置`。
     **有**这行 = 插件已加载，工具没出现是 AstrBot 版本/模式问题；**没有** =
     插件没更新或 ATRI 连的不是这个实例；
  2. 确认 AstrBot 助手设置里是 **Agent 智能体模式**（纯聊天模式不暴露工具）。
- **电脑连不上 NAS:6118**：Docker 端口没映射（见第二步），或 NAS 防火墙拦了。
- **AI 说「你在线」但人其实走了**：把 `idle_threshold_seconds` 调小一些
  （默认 300 秒），脚本上报的是真实空闲时间，离开键鼠就会涨上去。
- **电脑端 url 能不能写 0.0.0.0**：不能。`0.0.0.0` 是服务端的**监听**地址
  （插件配置里的 `http_host` 才用它）；采集脚本要写**能连到 NAS 的地址**——
  局域网 IP（如 `http://192.168.1.10:6118/report`）或域名。

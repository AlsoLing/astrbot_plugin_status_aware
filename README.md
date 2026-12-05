# 状态感知·主动消息 · astrbot_plugin_status_aware

AstrBot 跑在 NAS 的 Docker 里，人在电脑前或拿着手机——这个插件让 AI **知道你此刻在干什么**：

- 电脑上跑一个几行命令的采集脚本，上报「正在用什么软件、空闲了多久」；
- 手机靠聊天活跃 + 可选的自动化打卡；
- 你发消息时，AI 的上下文里会带上「你正在用 VS Code、47 分钟没理我了」，
  于是它能自然地说「你还在写代码啊」，而不是干巴巴回一句「你好」；
- 主动消息：长时间没人理、设备显示人在线时，把**真实设备状态 + 最近聊天**
  一起交给 AI 生成一句话——你说「去睡觉了」但电脑还开着，它会点出这个反差；
  设备真离线就闭嘴不打扰。**不再拿旧上下文瞎猜你在干什么。**

```
NAS (AstrBot Docker)                        你的设备
┌───────────────────────────┐             ┌──────────────────┐
│ 状态感知·主动消息插件      │  ← HTTP ── │ Windows/Linux    │
│  · 状态存储 / 会话归属       │  上报(令牌) │ 采集脚本          │
│  · on_llm_request 注入     │            └──────────────────┘
│  · 主动消息：状态+上下文     │  ← 聊天 ──→ QQ / Telegram 等
│  · WebUI「扩展功能」看板页面  │            手机：自动化打卡
└─────────────────────────────┘           └──────────────────┘
```

## 一、安装插件

两种方式任选：

**方式 A：GitHub 拉库**（推荐，方便后续 `git pull` 更新）

```bash
git clone https://github.com/AlsoLing/astrbot_plugin_status_aware.git
# 把克隆下来的整个文件夹放进 AstrBot 的插件目录：
#   Docker 部署：/AstrBot/data/plugins/astrbot_plugin_status_aware/
#   宿主机上：映射到该路径的目录
```

**方式 B：WebUI 安装**

AstrBot WebUI → 插件 → 右上角 `➕` → 从 Git 安装，填仓库地址
`https://github.com/AlsoLing/astrbot_plugin_status_aware.git`。

装好后刷新、重载插件；启动日志会打印状态服务端口（如果没配 token 会打印警告，
所有上报都会被拒绝）。

## 二、NAS / Docker 侧（一次性）

状态服务跑在 AstrBot 容器里，端口要映射出来，否则电脑连不上：

```yaml
# docker-compose.yml（AstrBot 服务）
ports:
  - "6185:6185"   # AstrBot WebUI（你已有的）
  - "6118:6118"   # 状态感知 · 状态服务 ← 加这一行
```

令牌：**自己在 WebUI → 插件 → 状态感知·主动消息 → 配置里填 `token`**（一串随机字符，
像密码一样，插件不自动生成）。采集脚本的 `X-Status-Token` 头要填一样的。
留空时所有上报都会被拒绝。

## 三、电脑侧（核心）

### Windows（两种运行方式，任选）

**方式一：零依赖（推荐，不用装任何东西）**

双击 `agent\run_windows.bat` 即可——它会自动检测：
有 Python 就跑 Python 版，没有就退到 PowerShell 版（Windows 自带）。
日志写在 `agent\agent.log`。

**方式二：装 Python**

从 [python.org](https://www.python.org/downloads/) 安装（勾选
**Add python.exe to PATH**），然后同样双击 `agent\run_windows.bat`。

### 配置（两种方式通用）

在 `agent\` 目录放 `agent_config.json`（可复制 `agent_config.example.json` 改名）：

```json
{
  "url": "http://192.168.1.10:6118/report",
  "token": "这里填插件配置里的 token",
  "device": "电脑",
  "interval": 30
}
```

> `user` 字段可不填——插件配置里填了 `user_id` 后，上报自动归属，
> 电脑端少写一项。

**先测一次**（确认链路通，PowerShell 版单次测试）：

```powershell
cd agent
powershell -NoProfile -ExecutionPolicy Bypass -File windows_agent.ps1 -Once
# 看 agent.log 出现「ok · xx s idle · 窗口标题」就通了
```

想**实时看着它跑**（可见窗口、输出直接打屏）：双击 `agent\test_windows.bat`
（测试版，区别于后台常驻的 `run_windows.bat`）。缺配置时脚本会自动生成
`agent_config.json` 模板并提示你填写。

采集内容：系统空闲秒数（多久没动键鼠）、前台窗口标题（正在用什么软件）、进程名。
锁屏/离开时空闲时间会一直涨，AI 就知道你「在设备前但暂时没操作」。

**开机自启**（任选其一）：
- 把 `run_windows.bat` 的快捷方式放进 `Win+R → shell:startup` 打开的文件夹；
- 或任务计划程序 → 创建基本任务 → 触发器「登录时」→ 操作启动
  `powershell.exe` + 参数 `-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden
  -File "agent路径\windows_agent.ps1"`。

### Linux

```bash
sudo apt install xprintidle xdotool   # 或 dnf install
python3 agent/linux_agent.py --url http://192.168.1.10:6118/report --token <令牌> --user <会话ID> --device 电脑
```

Wayland 会话下窗口标题拿不到（只报空闲时间），其余功能不受影响。

## 四、配置会话 ID（在聊天里拿，在插件设置里填）

在你想让 AI 感知的那个会话（通常是私聊）里发 `/我的ID`，机器人回复你的
**会话 ID**（格式如 `ATRI:FriendMessage:12345678`：平台:消息类型:会话ID）。

把它填到 **WebUI → 插件 → 状态感知·主动消息 → 配置 → `user_id`**——之后状态注入、
主动冒泡、AI 的 `get_user_status` 工具都以这个会话为准。
**采集脚本不用再填 user**：上报没带 user 时，插件自动按 user_id 归属。

查看状态随时发 `/状态`（顶部也会显示会话 ID，方便复制）。

## 五、手机侧

见 [agent/phone_checkin.md](agent/phone_checkin.md)——Android 三条路线任选：
**MacroDroid**（免费，App 切换 + 亮屏时上报前台应用）、**Tasker**（最强，
定时心跳 + 前台应用）、**Termux + Shizuku**（零付费，脚本循环上报，最像电脑端
agent）。iOS 只能用快捷指令自动化做「打开 App 时」的事件上报。聊天的活跃记录
插件本来就自动记着，两条腿走路。

## 六、AI 什么时候知道你在干什么

| 场景 | 效果 |
| --- | --- |
| 你发消息（默认 `inject_mode=always`） | **每轮**都带上设备状态，AI 自然接住「你还在写代码啊」 |
| **AI 想知道你此刻在干什么（Agent 模式）** | **主动调用 `get_user_status` 工具**，拿到正在用的软件、空闲多久等最新状态，不用等 |
| 超过 `proactive_after_minutes` 没理它，但设备显示你在线 | 主动消息：把**真实设备状态 + 最近聊天**交给 AI 生成一句话——你说「去睡觉了」但电脑还开着，它会点出反差；设备真离线就不发（有冷却 + 免打扰时段） |
| 设备超过 `online_window_seconds` 没上报 | 视为离线/离开，AI 不会误以为你在电脑前 |

注入走 `extra_user_content_parts`（每轮附加内容），**不动 system_prompt**，
不会破坏模型服务商的提示词缓存。嫌每轮注入吵的话，把 `inject_mode` 改成
`after_silence`（超过 `silence_threshold_minutes` 没聊天才注入）。

### 和别的主动消息插件的关系

主动消息**默认关闭**，就是为了不和 proactive_chat 这类插件打架：
- 启动时自动探测进程里已知的主动消息插件（proactive_chat / angel_heart 等），
  检测到就把本插件的主动消息保持关闭，并在日志里说明；
- 手动打开 `proactive_enabled` 才会启用（尊重你的显式选择）；
- 两者**建议二选一**：本插件主动消息的特点是「设备显示你在线才发」+「发之前结合
  真实状态与最近聊天生成」——纯沉默计时的插件在你离开电脑时也会发、且只会拿
  旧上下文瞎猜，本插件不会，更精准；也可以两个都留，把另一个的触发间隔调长错峰。

状态注入（核心功能）和主动消息（可选功能）完全解耦，主动消息关了也不影响 AI 知道你
在干什么。

## 七、看板

不用单独开页面——AstrBot WebUI → **扩展功能 → 状态看板**（插件卡片进入），
页面在插件里自带（`views/status/`），数据走 WebUI 登录鉴权的插件 API，
每 5 秒自动刷新：在线/离开/离线汇总、各设备正在用的软件、空闲进度条、
最近在用的软件标签、最近几轮你说过的话。

卡片顶部显示的是**看板显示名**（插件配置 `dashboard_name`，默认「我」），
**不显示会话 ID**，避免暴露账号信息。想改成自己的名字（比如「阿零」），在插件
配置里把 `dashboard_name` 改成任意文字即可。

> 老版本 AstrBot 没有插件视图时，看板入口不会出现，其余功能不受影响。

## 八、隐私与安全

- 所有数据只落在插件 `data/` 目录（`status.json`），不上传任何第三方；
- HTTP 接口必须带令牌（`X-Status-Token` 头或 `?token=`），局域网内其他人
  无法伪造你的状态；
- 采集脚本只读系统「空闲时间 + 窗口标题」这两个元数据，**不看内容**，
  不截屏、不记录键鼠动作；
- 想彻底停用：在插件配置里把 `inject_mode` 设为 `off`、`proactive_enabled`
  设为 `false`，或直接停用插件。

## 九、常见问题

- **上报被拒绝 401**：令牌不对。脚本 `agent_config.json` 的 `token` 与插件
  WebUI 配置里的 `token` 不一致（令牌自己填，两边要一样）。
- **上报被拒绝 400「缺少 user」**：脚本没带 user、插件配置也没填 `user_id`。
  去插件 WebUI 配置里填 `user_id`（或脚本配置里加 user）。
- **插件启动日志提示「未配置 token」**：去 WebUI → 插件 → 状态感知·主动消息 → 配置
  里填一个 token（一串随机字符即可），保存重载。
- **看板有数据但 AI 看不见状态**，按顺序查：
  1. **inject_mode**：默认 `always`（每轮都注入）。如果改成了 `after_silence`，
     就要距上次聊天超过 `silence_threshold_minutes`（15 分钟）才注入——
     天天连续聊天的话 AI 拿不到状态是正常设计；
  2. **user_id**：插件配置里填了 `user_id`（如 `ATRI:FriendMessage:12345678`），
     采集脚本就不用填 user；两边都空的话数据没有归属，注入和工具都查不到。
- **插件更新了但 AI 还是老样子**：插件装进目录后，还要在 WebUI → 插件列表里
  **手动启用**该插件（禁用状态下不加载任何功能）；更新后确认开关还是开的。
- **AI 的工具列表里没有 `get_user_status`**（插件 1.1.0+ 才有），按顺序查：
  1. **看 AstrBot 启动日志**有没有这行：`[status-aware] v1.1.x 已加载：状态服务
     http://0.0.0.0:6118 · get_user_status 工具已注册 · user_id 已配置/未配置`。
     **有**这行 = 插件已加载，工具没出现是 AstrBot 版本/模式问题；**没有** =
     插件没更新或 ATRI 连的不是这个实例——`docker ps` 数一下有几个 AstrBot
     容器，确认 ATRI 平台连的是装插件的那个；
  2. 插件没更新的话：WebUI 插件页重新加载，或 `git pull` 后重启 AstrBot；
  3. 确认 AstrBot 助手设置里是 **Agent 智能体模式**（纯聊天模式不暴露工具）。
- **电脑连不上 NAS:6118**：Docker 端口没映射（见第二步），或 NAS 防火墙拦了。
- **Docker 里探测的 IP 不对**：那是容器 IP，状态服务实际监听在 `0.0.0.0`，
  用 NAS 的局域网 IP 访问即可；采集脚本里 `--url` 也填 NAS 的 IP。
- **AI 说「你在线」但人其实走了**：把 `idle_threshold_seconds` 调小一些
  （默认 300 秒），脚本上报的是真实空闲时间，离开键鼠就会涨上去。
- **电脑端 url 能不能写 0.0.0.0**：不能。`0.0.0.0` 是服务端的**监听**地址
  （插件配置里的 `http_host` 才用它，表示监听所有网卡）；采集脚本要写**能连到
  NAS 的地址**——局域网 IP（如 `http://192.168.1.10:6118/report`）或域名。
  脚本检测到写 0.0.0.0 会直接拦下来提示。

## 十、GitHub 仓库结构（发布市场用）

仓库根目录**就是插件目录**（市场安装校验要求根目录直接包含 `metadata.yaml`），
电脑采集脚本等附属文件都放在里面，不需要拆仓库：

```
astrbot_plugin_status_aware/        ← GitHub 仓库根 = 插件目录
├─ main.py                         # 插件主体
├─ metadata.yaml                   # 元数据（author/name/version 与市场记录一致）
├─ logo.png                        # 插件图标（AstrBot 自动读取）
├─ _conf_schema.json               # WebUI 配置项
├─ views/status/                   # WebUI「扩展功能」看板页面
├─ agent/                          # 电脑采集脚本（Windows：Python/PowerShell 双版本；Linux）+ 手机接入说明
├─ README.md
└─ .gitignore                      # 排除 data/（令牌+状态数据）、agent_config.json（令牌）
```

**提交到插件市场**：代码推送到 GitHub 后，前往
[AstrBot 插件发布页面](https://cloud.astrbot.app/publish)（需注册 Cloud 账号），
填写仓库地址即可；市场记录里的 `author/name/version` 必须与 `metadata.yaml`
一致。压缩包需小于 16MB（当前含 logo 约 0.6MB，远低于限制）。

**注意**：`data/`（状态数据）和 `agent/agent_config.json`（含你的 token 和
会话 ID）已在 `.gitignore` 里，不要提交。

### 版本号策略

遵循语义化版本：小更新（修 bug、小功能、调默认值）递增 `1.0.x`
（1.0.1 → 1.0.2 → …），有用户可见的大功能才升 `1.1.0`，破坏性变更才升 `2.0.0`。
每次发版同步更新 `metadata.yaml` 的 `version` 和这里的说明。

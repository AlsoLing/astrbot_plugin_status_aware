# 状态感知 · astrbot_plugin_status_aware

AstrBot 跑在 NAS 的 Docker 里，人在电脑前或拿着手机——这个插件让 AI **知道你此刻在干什么**：

- 电脑上跑一个几行命令的采集脚本，上报「正在用什么软件、空闲了多久」；
- 手机靠聊天活跃 + 可选的自动化打卡；
- 你发消息时，AI 的上下文里会带上「你正在用 VS Code、47 分钟没理我了」，
  于是它能自然地说「你还在写代码啊」，而不是干巴巴回一句「你好」；
- 长时间没人理、设备显示人在线时，它会主动冒一句「在忙什么呀？回我一句呗～」。

```
NAS (AstrBot Docker)                        你的设备
┌───────────────────────────┐             ┌──────────────────┐
│ 状态感知插件                 │  ← HTTP ── │ Windows/Linux    │
│  · 状态存储 / 设备绑定       │  上报(令牌) │ 采集脚本          │
│  · on_llm_request 注入     │            └──────────────────┘
│  · 长时间没理 → 主动冒泡     │  ← 聊天 ──→ QQ / Telegram 等
│  · WebUI「扩展功能」看板页面  │            手机：自动化打卡
└───────────────────────────┘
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

装好后刷新、重载插件；启动日志里会打印状态服务端口和令牌，例如：
`[status-aware] 状态服务已启动：http://0.0.0.0:6130（令牌 aB3x…9k）`。

## 二、NAS / Docker 侧（一次性）

状态服务跑在 AstrBot 容器里，端口要映射出来，否则电脑连不上：

```yaml
# docker-compose.yml（AstrBot 服务）
ports:
  - "6185:6185"   # AstrBot WebUI（你已有的）
  - "6130:6130"   # 状态感知 · 状态服务 ← 加这一行
```

令牌：插件配置里 `token` 留空会自动生成并写到容器内
`/AstrBot/data/plugins/astrbot_plugin_status_aware/data/token.txt`。
把它取出来给电脑脚本用：

```bash
docker exec -it <astrbot容器名> cat /AstrBot/data/plugins/astrbot_plugin_status_aware/data/token.txt
```

也可以在 WebUI 的插件配置里直接手填一个自己记得住的令牌。

## 三、电脑侧（核心）

### Windows

```powershell
# 1) 确认链路通（插件日志里拿端口和令牌；--once 只报一次就退出）
python agent\windows_agent.py --url http://192.168.1.10:6130/report --token <令牌> --once

# 2) 长期运行：同目录放 agent_config.json
#    {"url": "http://192.168.1.10:6130/report", "token": "<令牌>", "device": "电脑", "interval": 30}
#    然后双击 agent\run_windows.bat（pythonw 静默后台）
```

采集内容：系统空闲秒数（多久没动键鼠）、前台窗口标题（正在用什么软件）、进程名。
锁屏/离开时空闲时间会一直涨，AI 就知道你「在设备前但暂时没操作」。

**开机自启**（任选其一）：
- 把 `run_windows.bat` 的快捷方式放进 `Win+R → shell:startup` 打开的文件夹；
- 或任务计划程序 → 创建基本任务 → 触发器「登录时」→ 操作启动 `pythonw.exe` +
  参数 `agent\windows_agent.py`（工作目录设为 agent 文件夹）。

### Linux

```bash
sudo apt install xprintidle xdotool   # 或 dnf install
python3 agent/linux_agent.py --url http://192.168.1.10:6130/report --token <令牌> --device 电脑
```

Wayland 会话下窗口标题拿不到（只报空闲时间），其余功能不受影响。

## 四、绑定设备（在聊天里做）

在你想让 AI 感知的那个会话（通常是私聊）里发：

```
/绑定设备 电脑
```

之后电脑脚本上报的「电脑」就绑到这个会话了。手机同理 `/绑定设备 手机`。
查看：`/状态`、`/设备列表`；解绑：`/解绑设备 电脑`。

## 五、手机侧

见 [agent/phone_checkin.md](agent/phone_checkin.md)——用 Tasker/MacroDroid
在亮屏时打卡，或者干脆靠聊天活跃（插件自动记录每条消息时间戳）。

## 六、AI 什么时候知道你在干什么

| 场景 | 效果 |
| --- | --- |
| 你发消息（距上次聊天超过 `silence_threshold_minutes`） | 上下文注入设备状态，AI 自然接住「你还在写代码啊」 |
| 日常连续聊天（没超过阈值） | 不注入，避免打扰和浪费 token |
| 超过 `proactive_after_minutes` 没理它，但设备显示你在线 | 主动冒泡「在忙什么呀？回我一句呗～」（有冷却 + 免打扰时段） |
| 设备超过 `online_window_seconds` 没上报 | 视为离线/离开，AI 不会误以为你在电脑前 |

注入走 `extra_user_content_parts`（每轮附加内容），**不动 system_prompt**，
不会破坏模型服务商的提示词缓存。

## 七、看板

不用单独开页面——AstrBot WebUI → **扩展功能 → 状态看板**（插件卡片进入），
页面在插件里自带（`views/status/`），数据走 WebUI 登录鉴权的插件 API，
每 5 秒自动刷新：各设备在线状态、正在用的软件、距上次聊天多久。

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

- **上报被拒绝 401**：令牌不对。检查脚本 `--token` / `agent_config.json` 与
  插件配置（或 `data/token.txt`）一致。
- **上报被拒绝 404**：设备没绑定。聊天里先发 `/绑定设备 电脑`。
- **电脑连不上 NAS:6130**：Docker 端口没映射（见第二步），或 NAS 防火墙拦了。
- **Docker 里探测的 IP 不对**：那是容器 IP，状态服务实际监听在 `0.0.0.0`，
  用 NAS 的局域网 IP 访问即可；采集脚本里 `--url` 也填 NAS 的 IP。
- **AI 说「你在线」但人其实走了**：把 `idle_threshold_seconds` 调小一些
  （默认 300 秒），脚本上报的是真实空闲时间，离开键鼠就会涨上去。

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
├─ agent/                          # 电脑采集脚本（Windows/Linux）+ 手机接入说明
├─ README.md
└─ .gitignore                      # 排除 data/（令牌+状态数据）、agent_config.json（令牌）
```

**提交到插件市场**：代码推送到 GitHub 后，前往
[AstrBot 插件发布页面](https://cloud.astrbot.app/publish)（需注册 Cloud 账号），
填写仓库地址即可；市场记录里的 `author/name/version` 必须与 `metadata.yaml`
一致。压缩包需小于 16MB（当前含 logo 约 0.6MB，远低于限制）。

**注意**：`data/`（含自动生成的令牌和状态数据）和 `agent/agent_config.json`
（含你的令牌）已在 `.gitignore` 里，不要提交。

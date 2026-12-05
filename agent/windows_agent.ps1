# 状态感知 · Windows 采集端（PowerShell 版 · 零依赖）
#
# 不需要安装 Python，Windows 自带的 PowerShell 即可运行。
# 采集内容：系统空闲秒数（多久没动键鼠）、前台窗口标题、进程名。
# 配置：与本脚本同目录的 agent_config.json
#   {"url": "http://192.168.1.10:6118/report", "token": "令牌", "device": "电脑", "interval": 30}
# 日志：同目录 agent.log
#
# 运行：双击 run_windows.bat（推荐），或
#   powershell -NoProfile -ExecutionPolicy Bypass -File windows_agent.ps1
# 单次测试：
#   powershell -NoProfile -ExecutionPolicy Bypass -File windows_agent.ps1 -Once

param([switch]$Once)

$ErrorActionPreference = "Continue"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$logFile = Join-Path $here "agent.log"

function Write-Log([string]$msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $logFile -Value $line -Encoding UTF8
    Write-Host $line   # 控制台同步可见（测试窗口里能看到）
}

# ---------------- P/Invoke：读系统空闲时间和前台窗口 ----------------
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class StatusAgent {
    [DllImport("user32.dll")]
    public static extern bool GetLastInputInfo(ref LASTINPUTINFO plii);
    [DllImport("user32.dll")]
    public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")]
    public static extern int GetWindowTextLength(IntPtr hWnd);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    public static extern int GetWindowText(IntPtr hWnd, StringBuilder text, int count);
    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("kernel32.dll")]
    public static extern IntPtr OpenProcess(uint dwDesiredAccess, bool bInheritHandle, uint dwProcessId);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
    public static extern bool QueryFullProcessImageName(IntPtr hProcess, uint dwFlags, StringBuilder lpImageName, ref uint lpdwSize);
    [DllImport("kernel32.dll")]
    public static extern bool CloseHandle(IntPtr hObject);
    [DllImport("kernel32.dll")]
    public static extern ulong GetTickCount64();

    [StructLayout(LayoutKind.Sequential)]
    public struct LASTINPUTINFO {
        public uint cbSize;
        public uint dwTime;
    }
}
"@

function Get-IdleSeconds {
    $lii = New-Object "StatusAgent+LASTINPUTINFO"
    $lii.cbSize = [System.Runtime.InteropServices.Marshal]::SizeOf($lii)
    if (-not [StatusAgent]::GetLastInputInfo([ref]$lii)) { return 0 }
    $now = [StatusAgent]::GetTickCount64()
    return [math]::Max(0, [double]($now - $lii.dwTime) / 1000.0)
}

function Get-ActiveWindow {
    $h = [StatusAgent]::GetForegroundWindow()
    if ($h -eq [IntPtr]::Zero) { return @{ Window = ""; Process = "" } }
    $len = [StatusAgent]::GetWindowTextLength($h)
    $sb = New-Object System.Text.StringBuilder ($len + 1)
    [void][StatusAgent]::GetWindowText($h, $sb, $len + 1)
    $title = $sb.ToString()

    $proc = ""
    $procId = 0
    [void][StatusAgent]::GetWindowThreadProcessId($h, [ref]$procId)
    $ph = [StatusAgent]::OpenProcess(0x1000, $false, $procId)
    if ($ph -ne [IntPtr]::Zero) {
        $nb = New-Object System.Text.StringBuilder 260
        $size = 260
        if ([StatusAgent]::QueryFullProcessImageName($ph, 0, $nb, [ref]$size)) {
            $proc = Split-Path $nb.ToString() -Leaf
        }
        [void][StatusAgent]::CloseHandle($ph)
    }
    return @{ Window = $title; Process = $proc }
}

# ---------------- 配置与上报 ----------------
$cfgPath = Join-Path $here "agent_config.json"
if (-not (Test-Path $cfgPath)) {
    # 还没有配置：自动从示例复制一份，提示用户填写
    $example = Join-Path $here "agent_config.example.json"
    if (Test-Path $example) {
        Copy-Item $example $cfgPath
        Write-Host "已生成配置文件 agent_config.json（模板）。"
        Write-Host "请用记事本打开它，把 url 改成你的 NAS 地址、token 改成令牌，保存后重新运行。"
        Write-Log "启动失败：已生成配置模板 agent_config.json，请填写后重新运行"
        exit 1
    }
    Write-Host "缺少 agent_config.json：请参考 README 创建（url / token / device / interval）。"
    Write-Log "启动失败：缺少 agent_config.json"
    exit 1
}
try {
    $cfg = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $url = ([string]$cfg.url).TrimEnd("/")
    $token = ([string]$cfg.token).Trim()
    $user = ([string]$cfg.user).Trim()
    $device = if ([string]$cfg.device) { [string]$cfg.device } else { "电脑" }
    $interval = if ($cfg.interval) { [double]$cfg.interval } else { 30 }
} catch {
    Write-Host "agent_config.json 解析失败：$($_.Exception.Message)"
    Write-Log "启动失败：agent_config.json 解析失败 $($_.Exception.Message)"
    exit 1
}
if (-not $url) {
    Write-Host "agent_config.json 里缺少 url"
    Write-Log "启动失败：agent_config.json 里缺少 url"
    exit 1
}
# user 可选：没填就不带上报，插件会用配置里的 user_id 兜底归属
if ($url -match "^(https?://)?0\.0\.0\.0([:/]|$)") {
    Write-Host "url 不能写 0.0.0.0——那是服务端的监听地址，不是可连接的地址。"
    Write-Host "请改成 NAS 的局域网 IP，例如 http://192.168.1.10:6118/report"
    Write-Log "启动失败：url 写了 0.0.0.0"
    exit 1
}
if ($token -notmatch "[A-Za-z0-9]" -or $token -match "填|这里") {
    Write-Host "token 还没填：请打开 agent_config.json，把 token 改成插件令牌（插件 WebUI 配置里）。"
    Write-Log "启动失败：token 未填写"
    exit 1
}
$interval = [math]::Max(5, $interval)

$userNote = if ($user) { " · user $user" } else { "" }
Write-Log "启动：上报 $url$userNote · 设备「$device」· 间隔 ${interval}s"

$failures = 0
while ($true) {
    try {
        $info = Get-ActiveWindow
        $payload = [ordered]@{
            device = $device
            idle_seconds = [int](Get-IdleSeconds)
            window = $info.Window
            process = $info.Process
        }
        if ($user) { $payload["user"] = $user }
        $body = $payload | ConvertTo-Json -Compress
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($body)
        Invoke-RestMethod -Uri $url -Method Post -ContentType "application/json; charset=utf-8" `
            -Headers @{ "X-Status-Token" = $token } -Body $bytes | Out-Null
        $failures = 0
        Write-Log ("ok · {0}s idle · {1}" -f $payload.idle_seconds, $info.Window)
    } catch {
        $failures++
        $msg = $_.Exception.Message
        if ($msg -match "401") {
            $msg += "（令牌不对：检查 agent_config.json 的 token 与插件配置一致）"
        }
        Write-Log ("上报失败（第 {0} 次）：{1}" -f $failures, $msg)
    }
    if ($Once) { break }
    Start-Sleep -Seconds $interval
}

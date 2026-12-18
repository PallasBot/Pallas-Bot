[CmdletBinding()]
param(
    [string]$Superusers = $env:PALLAS_SUPERUSERS,
    [ValidateRange(1, 65535)]
    [int]$Port = 8088,
    [string]$BindHost = "127.0.0.1",
    [switch]$NoStart,
    [switch]$AutoUpdate,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

function Stop-WithError([string]$Message) {
    [Console]::Error.WriteLine("错误：$Message")
    exit 1
}

if ($Help) {
    @"
用法：powershell -ExecutionPolicy Bypass -File .\quickstart.ps1 [选项]

在当前目录生成 Docker Compose 部署配置并启动 Pallas-Bot。

选项：
  -Superusers QQ[,QQ...]  超级用户 QQ 号（多个用逗号分隔；不传则交互询问）
  -Port PORT             宿主机控制台端口，默认 8088
  -BindHost ADDR         宿主机监听地址，默认 127.0.0.1（仅本机）
  -NoStart               只生成配置，不拉取或启动容器
  -AutoUpdate            部署完成后安装每天 04:00 的 Windows 计划任务
  -Help                  显示本帮助
"@
    exit 0
}

if ((Test-Path .\bot.py -PathType Leaf) -and (Test-Path .\pyproject.toml -PathType Leaf) -and (Test-Path .\packages -PathType Container)) {
    Stop-WithError "请在空的部署目录运行本脚本，不要在 Pallas-Bot 源码仓库根目录运行"
}
if ($NoStart -and $AutoUpdate) {
    Stop-WithError "-AutoUpdate 不能与 -NoStart 同时使用"
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Stop-WithError "未找到 docker，请先安装 Docker Desktop 或 Docker Engine"
}
try {
    & docker compose version | Out-Null
} catch {
}
if ($LASTEXITCODE -ne 0) {
    Stop-WithError "需要 Docker Compose v2（docker compose version 无法运行）"
}

$composeFile = "docker-compose.yml"
$configDir = Join-Path "pallas-bot" "config"
$composeEnv = Join-Path $configDir "compose.env"
$pallasToml = Join-Path $configDir "pallas.toml"

if ((Test-Path $pallasToml -PathType Container) -or (Test-Path $composeEnv -PathType Container)) {
    Stop-WithError "检测到配置路径是目录而非文件，请先移除错误目录：$configDir"
}
if ((Test-Path $pallasToml -PathType Leaf) -or (Test-Path $composeEnv -PathType Leaf)) {
    Stop-WithError "检测到已有配置（$configDir），为避免覆盖数据库密码与超管，请勿重复初始化；升级请在原目录执行 .\update.ps1（或 docker compose --env-file ./pallas-bot/config/compose.env pull 与 up -d）"
}

if ([string]::IsNullOrWhiteSpace($Superusers)) {
    if ([Console]::IsInputRedirected) {
        Stop-WithError "非交互环境请通过 -Superusers 指定超级用户 QQ 号，例如 -Superusers 123456789"
    }
    do {
        $Superusers = Read-Host "请输入你的 QQ 号（超级用户，多个用逗号分隔）"
        $Superusers = ($Superusers -replace "\s", "")
        if ($Superusers -notmatch "^\d{5,12}(,\d{5,12})*$") {
            Write-Host "QQ 号格式不正确，请输入 5-12 位数字，多个用英文逗号分隔。" -ForegroundColor Yellow
        }
    } while ($Superusers -notmatch "^\d{5,12}(,\d{5,12})*$")
}
$Superusers = ($Superusers -replace "\s", "")
if ($Superusers -notmatch "^\d{5,12}(,\d{5,12})*$") {
    Stop-WithError "超级用户 QQ 号格式不正确，应为 5-12 位数字，多个用英文逗号分隔"
}
if ([string]::IsNullOrWhiteSpace($BindHost) -or $BindHost -notmatch "^[0-9A-Za-z._-]+$") {
    Stop-WithError "监听地址格式不正确：$BindHost"
}
if (-not $NoStart) {
    try {
        & docker info *> $null
    } catch {
    }
    if ($LASTEXITCODE -ne 0) {
        Stop-WithError "Docker 未启动或当前用户无权访问 Docker daemon"
    }
}

$bytes = New-Object byte[] 16
try {
    [System.Security.Cryptography.RandomNumberGenerator]::Fill($bytes)
} catch {
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }
}
$dbPassword = ($bytes | ForEach-Object { $_.ToString("x2") }) -join ""
if ($dbPassword.Length -lt 32) {
    Stop-WithError "生成数据库密码失败"
}

$botDir = "pallas-bot"
$dirs = @(
    $configDir,
    (Join-Path $botDir "data"),
    (Join-Path (Join-Path $botDir "resource") "voices"),
    (Join-Path (Join-Path $botDir "local") "plugins"),
    (Join-Path "postgres" "data")
)
foreach ($dir in $dirs) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent (Split-Path -Parent $scriptDir)
$base = if ($env:PALLAS_DOCKER_RAW_BASE) { $env:PALLAS_DOCKER_RAW_BASE } else { "https://raw.githubusercontent.com/PallasBot/Pallas-Bot/main" }
$useLocalRepo = (Test-Path (Join-Path $repoRoot "docker-compose.yml") -PathType Leaf) -and (Test-Path (Join-Path $repoRoot "deploy/docker/quickstart.ps1") -PathType Leaf)
$tmpCompose = "$composeFile.tmp.$PID"
try {
    if ($useLocalRepo) {
        Copy-Item (Join-Path $repoRoot "docker-compose.yml") $tmpCompose -Force
    } else {
        try {
            Invoke-WebRequest -UseBasicParsing -Uri "$base/docker-compose.yml" -OutFile $tmpCompose
        } catch {
            Stop-WithError "下载 docker-compose.yml 失败，请检查网络或镜像源"
        }
    }
    Move-Item -Force $tmpCompose $composeFile
} finally {
    if (Test-Path $tmpCompose) {
        Remove-Item -Force $tmpCompose -ErrorAction SilentlyContinue
    }
}

$updateScript = "update.ps1"
$tmpUpdate = "$updateScript.tmp.$PID"
try {
    if ($useLocalRepo) {
        Copy-Item (Join-Path $repoRoot "deploy/docker/update.ps1") $tmpUpdate -Force
    } else {
        try {
            Invoke-WebRequest -UseBasicParsing -Uri "$base/deploy/docker/update.ps1" -OutFile $tmpUpdate
        } catch {
            Stop-WithError "下载 update.ps1 失败，请检查网络或镜像源"
        }
    }
    Move-Item -Force $tmpUpdate $updateScript
} finally {
    if (Test-Path $tmpUpdate) {
        Remove-Item -Force $tmpUpdate -ErrorAction SilentlyContinue
    }
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$composeEnvText = @"
# 由 deploy/docker/quickstart.ps1 生成；包含数据库密码，请勿分享或提交到 Git。
PG_USER=pallas
PG_PASSWORD=$dbPassword
PG_DB=PallasBot
BOT_BIND_HOST=$BindHost
BOT_PORT=$Port
"@
[System.IO.File]::WriteAllText((Join-Path (Get-Location).Path $composeEnv), $composeEnvText + "`n", $utf8NoBom)

$superuserToml = ($Superusers -replace ",", '", "')
$pallasTomlText = @"
# 由 deploy/docker/quickstart.ps1 生成；数据库连接由 compose.env 注入。
[bootstrap]
host = "0.0.0.0"
port = 8088
superusers = ["$superuserToml"]
db_backend = "postgresql"
"@
[System.IO.File]::WriteAllText((Join-Path (Get-Location).Path $pallasToml), $pallasTomlText + "`n", $utf8NoBom)
if ($env:OS -ne "Windows_NT" -and (Get-Command chmod -ErrorAction SilentlyContinue)) {
    & chmod 600 $composeEnv $pallasToml | Out-Null
}

$composeEnvArg = "./pallas-bot/config/compose.env"
try {
    & docker compose --env-file $composeEnvArg config --quiet
} catch {
}
if ($LASTEXITCODE -ne 0) {
    Stop-WithError "生成的 Compose 配置校验失败，请检查 Docker 版本与目录内容"
}

if ($NoStart) {
    @"
已生成部署配置：
  编排文件：./$composeFile
  Bot 配置：./pallas-bot/config/pallas.toml
  编排环境：./pallas-bot/config/compose.env
  更新脚本：./$updateScript

启动命令：
  docker compose --env-file ./pallas-bot/config/compose.env up -d
"@
    exit 0
}

Write-Host "正在拉取镜像并启动服务，首次可能需要几分钟..."
$upSucceeded = $false
try {
    & docker compose --env-file $composeEnvArg up -d
    $upSucceeded = ($LASTEXITCODE -eq 0)
} catch {
    $upSucceeded = $false
}
if (-not $upSucceeded) {
    try {
        & docker compose --env-file $composeEnvArg logs --tail=60 pallasbot 2>&1 | Out-Host
    } catch {
    }
    Stop-WithError "docker compose up 失败，请根据上方日志排查"
}

Write-Host "等待 Bot 通过健康检查..."
$waitSeconds = 420
$deadline = (Get-Date).AddSeconds($waitSeconds)
$status = ""
while ((Get-Date) -lt $deadline) {
    $status = ""
    try {
        $status = (& docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' pallasbot 2>$null)
        if ($LASTEXITCODE -ne 0) {
            $status = ""
        } elseif ($status -is [array]) {
            $status = ($status -join "").Trim()
        }
    } catch {
        $status = ""
    }
    if ($status -eq "healthy") {
        break
    }
    if ($status -in @("unhealthy", "exited", "dead")) {
        try {
            & docker compose --env-file $composeEnvArg logs --tail=80 pallasbot 2>&1 | Out-Host
        } catch {
        }
        Stop-WithError "Bot 启动失败（容器状态：$status）"
    }
    Start-Sleep -Seconds 2
}
if ($status -ne "healthy") {
    try {
        & docker compose --env-file $composeEnvArg logs --tail=80 pallasbot 2>&1 | Out-Host
    } catch {
    }
    Stop-WithError "等待 Bot 健康检查超时（${waitSeconds}s），容器状态：$status"
}

$consoleKey = ""
try {
    $keyOutput = & docker compose --env-file $composeEnvArg exec -T pallasbot sh -c "cat /app/data/pallas_console/default_login_password.txt 2>/dev/null || true" 2>$null
    if ($LASTEXITCODE -eq 0 -and $keyOutput) {
        $consoleKey = ($keyOutput -join "").Trim()
    }
} catch {
    $consoleKey = ""
}

Write-Host ""
Write-Host "部署完成。"
Write-Host "控制台地址：http://127.0.0.1:$Port/pallas/"
if ($consoleKey) {
    Write-Host "首次登录密钥：$consoleKey"
    Write-Host "登录后请立即在「偏好 → 控制台访问」修改控制台密钥。"
} else {
    Write-Host "未找到默认密钥（可能已修改），请使用你设置的控制台密钥登录。"
}
if ($AutoUpdate) {
    $psExe = (Get-Process -Id $PID).Path
    $updatePath = Join-Path (Get-Location).Path $updateScript
    $autoCode = 1
    try {
        if ($env:OS -eq "Windows_NT") {
            & $psExe -NoProfile -ExecutionPolicy Bypass -File $updatePath -InstallAuto
        } else {
            & $psExe -NoProfile -File $updatePath -InstallAuto
        }
        $autoCode = $LASTEXITCODE
    } catch {
        $autoCode = 1
    }
    if ($autoCode -eq 0) {
        Write-Host "自动更新任务已安装。"
    } else {
        Write-Host "警告：自动更新任务安装失败，可稍后执行 .\update.ps1 -InstallAuto 重试。"
    }
}
@"

下一步：
  1. 打开控制台完成首次设置，并修改初始密钥。
  2. 在协议端配置 OneBot V11 反向 WebSocket：ws://127.0.0.1:$Port/onebot/v11/ws（另一台主机请填本机内网 IP；跨主机连接需将 BOT_BIND_HOST 设为 0.0.0.0 并限制防火墙来源）。
  3. 详细说明：https://PallasBot.github.io/Pallas-Bot-Docs/maintainer/deploy/docker

常用命令：
  .\update.ps1
  .\update.ps1 -InstallAuto
  docker compose --env-file ./pallas-bot/config/compose.env ps
  docker compose --env-file ./pallas-bot/config/compose.env logs -f pallasbot
"@

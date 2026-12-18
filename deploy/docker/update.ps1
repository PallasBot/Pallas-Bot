[CmdletBinding()]
param(
    [switch]$Once,
    [switch]$InstallAuto,
    [switch]$UninstallAuto,
    [string]$Time = "04:00",
    [string]$DeployDir = "",
    [switch]$Help
)

$ErrorActionPreference = "Stop"

function Stop-WithError([string]$Message) {
    [Console]::Error.WriteLine("错误：$Message")
    exit 1
}

if ($Help) {
    @"
用法：powershell -ExecutionPolicy Bypass -File .\update.ps1 [选项]

在当前部署目录执行持久更新，或安装每天自动更新的 Windows 计划任务。

选项：
  -Once                   执行一次更新（默认）
  -InstallAuto            安装当前用户的每日计划任务，默认每天 04:00
  -UninstallAuto          移除计划任务
  -Time HH:MM             配合 -InstallAuto 指定每天更新时间，默认 04:00
  -DeployDir PATH         指定部署目录（计划任务使用；手动运行可省略）
  -Help                   显示本帮助
"@
    exit 0
}

if (($Once -and $InstallAuto) -or ($Once -and $UninstallAuto) -or ($InstallAuto -and $UninstallAuto)) {
    Stop-WithError "一次只能执行一个操作"
}

$taskName = "PallasBotDockerUpdate"
if ($DeployDir) {
    if (-not (Test-Path -LiteralPath $DeployDir -PathType Container)) {
        Stop-WithError "部署目录不存在：$DeployDir"
    }
    Set-Location -LiteralPath $DeployDir
}
$deployDirPath = (Get-Location).Path
$composeFile = Join-Path $deployDirPath "docker-compose.yml"
$composeEnv = Join-Path $deployDirPath "pallas-bot/config/compose.env"
$pallasToml = Join-Path $deployDirPath "pallas-bot/config/pallas.toml"

function Assert-DeployFiles {
    if (-not (Test-Path -LiteralPath $composeFile -PathType Leaf)) {
        Stop-WithError "当前目录缺少 docker-compose.yml，请在部署目录（与 pallas-bot/ 同级）运行"
    }
    if (-not (Test-Path -LiteralPath $composeEnv -PathType Leaf)) {
        Stop-WithError "当前目录缺少 pallas-bot/config/compose.env，请在部署目录运行"
    }
    if (-not (Test-Path -LiteralPath $pallasToml -PathType Leaf)) {
        Stop-WithError "当前目录缺少 pallas-bot/config/pallas.toml，请在部署目录运行"
    }
}

if ($UninstallAuto) {
    if (-not (Get-Command schtasks.exe -ErrorAction SilentlyContinue)) {
        Stop-WithError "未找到 schtasks.exe；自动更新计划任务仅支持 Windows"
    }
    try {
        & schtasks.exe /Delete /TN $taskName /F | Out-Null
        $deleteCode = $LASTEXITCODE
    } catch {
        $deleteCode = 1
    }
    if ($deleteCode -ne 0) {
        Write-Host "未找到可移除的 Pallas-Bot 自动更新计划任务。"
        exit 0
    }
    Write-Host "已移除 Pallas-Bot 自动更新计划任务。"
    exit 0
}

if ($InstallAuto) {
    Assert-DeployFiles
    if ($Time -notmatch "^([01][0-9]|2[0-3]):[0-5][0-9]$") {
        Stop-WithError "时间格式应为 HH:MM（例如 04:30）"
    }
    if (-not (Get-Command schtasks.exe -ErrorAction SilentlyContinue)) {
        Stop-WithError "未找到 schtasks.exe；自动更新计划任务仅支持 Windows"
    }
    $scriptPath = (Resolve-Path -LiteralPath $PSCommandPath).Path
    $taskCommand = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$scriptPath`" -DeployDir `"$deployDirPath`" -Once"
    try {
        & schtasks.exe /Create /TN $taskName /TR $taskCommand /SC DAILY /ST $Time /F | Out-Null
        $createCode = $LASTEXITCODE
    } catch {
        $createCode = 1
    }
    if ($createCode -ne 0) {
        Stop-WithError "创建 Windows 计划任务失败，请检查当前用户权限或手动在任务计划程序中配置"
    }
    Write-Host "已安装每天 $Time 的自动更新计划任务（当前用户）。"
    Write-Host "注意：任务运行时需已登录当前用户且 Docker Desktop 已启动。"
    Write-Host "移除任务：.\update.ps1 -UninstallAuto"
    exit 0
}

Assert-DeployFiles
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
try {
    & docker info *> $null
} catch {
}
if ($LASTEXITCODE -ne 0) {
    Stop-WithError "Docker 未启动或当前用户无权访问 Docker daemon"
}

$composeEnvArg = "./pallas-bot/config/compose.env"
$lockPath = Join-Path $deployDirPath ".pallas-update.lock"
$lockStream = $null
try {
    $lockStream = [System.IO.File]::Open(
        $lockPath,
        [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::ReadWrite,
        [System.IO.FileShare]::None
    )
} catch {
    Stop-WithError "已有更新任务在运行，请稍后重试"
}

try {
    try {
        & docker compose --env-file $composeEnvArg config --quiet
    } catch {
    }
    if ($LASTEXITCODE -ne 0) {
        Stop-WithError "Compose 配置校验失败，请检查 pallas-bot/config/compose.env 与 pallas.toml"
    }

    Write-Host "正在拉取 pallasbot 镜像..."
    $pullSucceeded = $false
    try {
        & docker compose --env-file $composeEnvArg pull pallasbot
        $pullSucceeded = ($LASTEXITCODE -eq 0)
    } catch {
        $pullSucceeded = $false
    }
    if (-not $pullSucceeded) {
        Stop-WithError "拉取 pallasbot 镜像失败"
    }

    Write-Host "正在应用镜像并重建受影响的服务..."
    $upSucceeded = $false
    try {
        & docker compose --env-file $composeEnvArg up -d
        $upSucceeded = ($LASTEXITCODE -eq 0)
    } catch {
        $upSucceeded = $false
    }
    if (-not $upSucceeded) {
        try {
            & docker compose --env-file $composeEnvArg logs --tail=80 pallasbot 2>&1 | Out-Host
        } catch {
        }
        Stop-WithError "docker compose up -d 失败，请根据上方日志排查"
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

    $botPort = "8088"
    try {
        foreach ($line in [System.IO.File]::ReadAllLines($composeEnv)) {
            if ($line -match "^\s*BOT_PORT=([^\r\n#]+)") {
                $value = $Matches[1].Trim().Trim('"').Trim("'")
                if ($value) {
                    $botPort = $value
                }
            }
        }
    } catch {
    }
    Write-Host "更新完成。"
    Write-Host "控制台地址：http://127.0.0.1:$botPort/pallas/"
} finally {
    if ($lockStream) {
        $lockStream.Dispose()
    }
    Remove-Item -LiteralPath $lockPath -Force -ErrorAction SilentlyContinue
}

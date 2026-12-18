# 可选部署模板

默认部署为**单进程**（`uv run pallas`），**消息审查默认开启**（WebUI「通用配置 → 消息审查」配置即可）。

| 模板 | uv 依赖 | 应用配置 | 说明 |
| --- | --- | --- | --- |
| `default` | `uv sync` | — | 单进程 |
| [Docker 快速开始](docker/quickstart.sh) | 镜像预装 | [Docker 部署](../docs/maintainer/deploy/docker.md#快速开始) | 首次部署脚本：生成配置、随机密码并启动 Compose；同时放置 [update.sh](docker/update.sh) / [update.ps1](docker/update.ps1) 用于持久与自动更新（Windows 用 quickstart.ps1） |
| [媒体 Compose](../docker-compose.media.yml) | 镜像预装 | [部署说明](../docs/maintainer/deploy/docker.md#媒体全栈nvidia-gpu可选独立模板) | Linux amd64 NVIDIA GPU，独立 Bot 与媒体 worker |

## 快速开始

```bash
# 单进程
uv sync
cp config/pallas.example.toml config/pallas.toml   # 若尚未创建
uv run pallas
```

## 目录

- [`default/`](default/README.md) — 默认单进程说明

详细步骤见 [`docs/Deployment.md`](docs/Deployment.md#可选部署模板)。

- [媒体专用 Redis 生命周期基础（开发中，未接入安装器）](media-redis-lifecycle.md)

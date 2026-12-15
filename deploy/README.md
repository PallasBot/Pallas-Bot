# 可选部署模板

默认部署为**单进程**（`uv run pallas`），**消息审查默认开启**（WebUI「通用配置 → 消息审查」配置即可）。

| 模板 | uv 依赖 | 应用配置 | 说明 |
| --- | --- | --- | --- |
| `default` | `uv sync` | — | 单进程 |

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

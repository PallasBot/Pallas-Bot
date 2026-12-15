# 默认部署（单进程）

```bash
uv sync
cp config/pallas.example.toml config/pallas.toml
uv run pallas
```

Bot 以统一运行时接入配置的账号。消息审查 4.0 默认开启，可用 `PALLAS_MESSAGE_SCRUB_ENABLED=false` 关闭。

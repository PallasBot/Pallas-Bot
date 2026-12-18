# 认证与健康检查

基址：`/pallas/api`（下文路径均相对此前缀）。

## 公开 / 半公开

| 方法 | 路径 | 鉴权 | 说明 |
| --- | --- | --- | --- |
| GET | `/health` | 无 | Bot 与控制台版本、NoneBot 版本 |
| POST | `/auth/login` | 无 | Body `{"password": "..."}` → 设置会话 Cookie |
| GET | `/auth/setup-status` | 无 | 返回是否仍处于默认密钥 / 首次引导阶段 |

## 需 token / 会话

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/system` | CPU/内存/磁盘、运行时长等（短 TTL 缓存） |
| GET | `/bots` | 已连接 Bot 实例列表（self_id、适配器、在线状态） |

### `/health` 响应要点

```json
{
  "ok": true,
  "nonebot2": "2.x.x",
  "pallas_bot": "x.y.z",
  "console": { "version": "...", "build": "..." }
}
```

### `/system` 响应

`data` 为系统资源快照；首页资源轮询约 30s，服务端有约 0.8s 读缓存。

Docker 时 `runtime.docker` 含 `image_version`、`runtime_version`、`os`、`architecture`、`started_at`（Bot 进程 Unix 秒），CPU 核数和百分比（`cpu_used_cores`、`cpu_limit_cores`、`cpu_percent`、`cpu_unlimited`），内存字节和百分比（`memory_used`、`memory_limit`、`memory_percent`、`memory_unlimited`）。CPU 首次采样和未知指标为 null；仅明确 max 时标记不限额。未支持 cgroup v2 时不回退宿主机值。源码部署为 null，旧后端可能缺失此字段；原字段仍兼容旧控制台。

### `/auth/setup-status` 响应要点

```json
{
  "ok": true,
  "data": {
    "auth_configured": true,
    "setup_completed": false,
    "default_password_active": true,
    "requires_setup": true
  }
}
```

含义：

- `default_password_active=true`：仍在使用自动生成的默认密钥
- `requires_setup=true`：前端应引导用户先改密，再继续其他配置

## 前端对应

- `fetchSystem()` → `/system`
- `http.get("/health")`（健康探测）
- 登录：`POST /auth/login`（SPA 登录页 `GET /pallas/login`）

实现：`api.py`（health）、`auth_security_api.py` + `system_home_api.py`（system、bots、auth）、`public.py`（SPA 入口）；由 `extended_api.register_extended_api` 编排。

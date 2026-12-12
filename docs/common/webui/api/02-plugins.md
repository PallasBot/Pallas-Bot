# 插件与插件配置

## 插件列表与治理

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/plugins` | | 已加载插件 metadata 列表 |
| GET | `/plugins/help-menu-visibility` | | 帮助图隐藏/忽略集合 |
| PUT | `/plugins/help-menu-visibility` | 是 | 更新帮助可见性 |
| GET | `/plugins/global-disable` | | 全局禁用插件名集合 |
| PUT | `/plugins/global-disable` | 是 | 批量禁用/启用（保护核心插件） |
| GET | `/plugins/capabilities` | | 插件能力聚合（命令权限/CD、LLM tools、storage keys、`reload_policy`、`activation_policy`） |
| GET | `/plugins/group-fleet-whitelist` | | 群舰队白名单插件 |
| PUT | `/plugins/group-fleet-whitelist` | 是 | 更新舰队白名单 |

## 单插件配置（WebUI 插件页）

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/plugins/{plugin_name}/config` | | 字段 schema + 当前值（无 config 时 `fields: []`） |
| PUT | `/plugins/{plugin_name}/config` | 是 | Body `{"values": {"KEY": "value", ...}}` |
| POST | `/plugins/{plugin_name}/config-check` | 是 | 连通性检测（当前主要为 `draw` 网关） |

### GET config `data` 结构（要点）

```json
{
  "plugin": "sing",
  "module": "src.plugins.sing.config",
  "fields": [
    {
      "key": "SING_ENABLE",
      "value": "true",
      "default": "true",
      "type": "bool",
      "title": "...",
      "description": "..."
    }
  ]
}
```

PUT 成功后：

- 写入 `data/pallas_config/webui.json` 的 `env`（键为大写）
- Form 与 Raw TOML 均返回原有 `data` 字段，并追加 `data.application`
- `application.saved: true` 仅表示本次请求的所有配置均已落盘；`runtime_status` 为 `applied` / `restart_required` / `reload_failed` / `unknown`
- 无重载 hook、或 hook 正常返回但缺少运行态读回证据时为 `unknown`；不能仅凭调用过 reload 标为 `applied`。只有配置元数据明确要求时才报告 `restart_required`
- 重载异常发生在落盘后仍返回 `saved: true` + `reload_failed`，不会把已保存误报成未保存

校验失败返回 400。`pb_core` 分段配置只返回固定安全文案，不回显输入值或校验异常正文。

### pb_core 不支持 Raw TOML

`GET /plugins/pb_core/config/raw` 与 `PUT /plugins/pb_core/config/raw` 均返回 HTTP 501，不会返回空 TOML 或尝试保存。响应只包含固定错误码与说明，不包含配置字段、配置值或异常正文：

```json
{
  "ok": false,
  "error": "pb_core 暂不支持 Raw TOML 配置，请使用表单配置。",
  "detail": {
    "code": "PLUGIN_CONFIG_RAW_UNSUPPORTED",
    "message": "pb_core 暂不支持 Raw TOML 配置，请使用表单配置。"
  }
}
```

其他支持 Raw TOML 的插件行为不变。

### pb_core 分段保存失败

`pb_core` 一次 PUT 可能依次保存多个配置段。某段失败时，接口保持非 2xx（500），并通过控制台统一错误外壳返回安全的固定内容：

```json
{
  "ok": false,
  "error": "部分配置已保存；其余配置状态未确认。请保留草稿并检查服务日志。",
  "detail": {
    "code": "PLUGIN_CONFIG_PARTIAL_SAVE",
    "save_state": "partial",
    "write_state": "partial",
    "saved_sections": ["command_start"],
    "failed_section": "mail",
    "message": "部分配置已保存；其余配置状态未确认。请保留草稿并检查服务日志。"
  }
}
```

`saved_sections` 只列已正常完成的段；`failed_section` 为失败段名，无法定位时为 `unknown`。`save_state` 为 `partial` 或 `unknown`，`code` 统一为 `PLUGIN_CONFIG_PARTIAL_SAVE`。`write_state` 表示写入状态：`partial`、`written` 或 `unknown`。错误响应不含配置值或异常正文，不会提供 `data.application.saved: true`。客户端应按失败处理并保留当前草稿。

普通插件配置若落盘成功、但保存后的响应构造失败，也返回同一非 2xx 安全结构：`save_state: "unknown"`、`write_state: "written"`、`saved_sections: ["plugin_config"]`。客户端可据 `write_state` 提示配置已写入，但运行状态/响应未知；刷新并核对配置后再决定是否重试。旧客户端仍通过非 2xx 识别失败。

## 前端对应

- `fetchPlugins`、`fetchPluginConfig`、`putPluginConfig`
- `fetchPluginCapabilities`（插件页「能力总览」与卡片预览）
- `fetchHelpMenuVisibility`、`putHelpMenuVisibility`
- `fetchGlobalPluginDisable`、`putGlobalPluginDisable`
- `fetchGroupFleetWhitelist`、`putGroupFleetWhitelist`

实现：`plugins_console_api.py`；配置读写 `pallas/console/webui/plugin_api.py`。

插件作者接入： [WebUI 插件配置](../README.md)。

### 单插件治理

现行说明以开发文档与当前接口行为为准：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/plugins/{plugin_name}/governance` | 单插件：指令表、capabilities、运行状态摘要（含 `activation_policy`） |
| PUT | `/plugins/{plugin_name}/governance` | 本插件 perm/CD 覆盖 + 全实例禁用 + 帮助可见（P1） |

### `activation_policy`

| 值 | 含义 |
| --- | --- |
| `hot-reloadable` | 目标形态可直接热加载；首版商店可优先尝试运行时加载 |
| `workers-restart` | 分片优先 `workers-only` 重启；单进程则整进程优雅重启 |
| `full-restart` | 需全栈重启（如 hub 路由 / 协议端 / 跨角色副作用） |

安装 / 更新官方插件时，返回体还会带：

| 字段 | 含义 |
| --- | --- |
| `activation_action` | `none` / `hot-reload` / `workers-restart` / `full-restart` |
| `restart_scheduled` | 是否已安排后台优雅重启 |

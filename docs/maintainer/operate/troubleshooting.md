# 排障

按实际症状定位；每次排查都先完成以下三项，再查看对应进程日志或 WebUI 状态：

1. 确认部署方式：源码、Docker 或混合目录；当前 Bot 使用统一运行时。
2. 确认配置来源：`config/pallas.toml` 是否被 `data/pallas_config/webui.json` 的同名键覆盖。
3. 确认协议端连接的是当前 Bot 监听地址，且目标账号在线。

运行时问题通常属于配置未生效、协议端连接错误、WebUI 资源异常或扩展未加载。

## 按症状选择入口

```mermaid
flowchart TD
  Start[故障] --> Kind{现象}
  Kind -->|配置未生效| Config[配置来源]
  Kind -->|账号连接异常| Proto[协议端]
  Kind -->|页面旧或数据异常| WebUI[WebUI资源/聚合]
  Kind -->|商店已装无功能| Ext[扩展加载]
  Kind -->|未归类| Order[按排障顺序]
```

## 首三项检查

完成前三项后：

4. 查看对应日志。
5. 核对 WebUI 聚合状态与插件状态。

## 1. 部署形态

| 问题 | 记录项 |
| --- | --- |
| 进程模型 | 统一 Bot 进程，可选 embed / work 辅进程 |
| 部署方式 | 源码、`docker compose`、混合目录 |
| 故障层 | core、官方插件、协议端、WebUI |

部署形态未确认前，后续日志与端口判断无效。

## 2. 配置来源

合并优先级（低 → 高）：

1. `config/pallas.toml`
2. 遗留 `.env`
3. `data/pallas_config/webui.json`（WebUI 落盘覆盖同名键）

| 现象 | 原因 |
| --- | --- |
| 修改 `pallas.toml` 不生效 | 同名键被 `webui.json` 覆盖 |

## 3. Bot 进程与连接

- Bot 是否成功启动，主日志是否持续报错
- 协议端是否连接当前 Bot 监听地址
- 目标账号是否出现在控制台在线列表
- 扩展是否已在当前 Bot 进程加载

## 按实际症状查日志

### WebUI 页面旧或与源码不一致

- `data/pb_webui/public-react/` 是否为当前版本产物
- 浏览器缓存
- 修改的是否为 Pallas-Bot-WebUI 源码仓（与运行产物不同）

### QQ 在线但群不回复，或协议端连不上

- 协议端实例 `ws_url`
- Bot 监听地址与端口
- 当前进程日志是否记录 WebSocket 建连与事件进入

### 扩展已装无反应

- 是否已重启
- 是否安装到当前运行环境
- `local/plugins/` 同名覆盖
- 插件安装位置是否对应当前运行环境

### 媒体 / RWKV 任务无回执

- 媒体 / RWKV callback 是否到达 Bot 监听地址
- callback 地址、鉴权与反向代理是否正确
- 见 [LLM 与 AI](llm-and-ai.md)

### 命令权限或 cooldown 异常

- 代码默认值
- WebUI 命令权限覆盖
- 插件是否在当前 Bot 进程加载，控制台治理状态是否与安装元数据一致

## 关键路径

| 类型 | 路径 |
| --- | --- |
| 配置 | `config/pallas.toml`、`data/pallas_config/webui.json` |
| Bot 业务日志 | 当前 Bot 进程 stdout / `data/bot/nonebot_*.log`（详见 [日志](logs.md)） |
| 辅进程日志 | `data/pallas_embed/logs/embed.log`、`data/pallas_work/logs/work.log` |
| WebUI 资源 | `data/pb_webui/public-react/`（默认 React） |

## 症状速查

| 现象 | 第一判断 |
| --- | --- |
| 页面未更新 | 资源同步或浏览器缓存 |
| 页面可开、数据错 | API 契约或 Bot 进程状态 |
| QQ 在线无回复 | 协议端连接、Bot 日志、插件是否启用 |
| 商店已安装无功能 | 未重启或加载路径冲突 |
| 单 Bot 或单群异常 | 检查该账号连接与对应消息日志 |

## 无效操作

- 将 WebUI 源码仓与主仓运行产物视为同一目录
- 仅凭「命令匹配」判定执行成功
- 页面缺数据即假定前端 bug（先核对 API 响应与 Bot 状态）

## 专题文档

| 主题 | 文档 |
| --- | --- |
| 协议端与账号 | [协议端](/maintainer/install/protocol) |
| WebUI 资源 | [WebUI](/maintainer/install/webui) |
| 环境问题 | [FAQ](/FAQ) |
| AI / LLM 对话 | [LLM 与 AI](llm-and-ai.md) |
| 日志落盘与导出 | [日志](logs.md) |


## 求助时提供什么

先删去密钥、令牌、完整配置、真实 IP、QQ 号和群消息。下面是可复制的模板与一行脱敏示例：

```text
Pallas-Bot 版本：
部署方式（Docker / Release / 源码）：
故障时间和时区：
做了什么，预期和实际结果：
脱敏日志示例：[时间] PostgreSQL 连接失败，目标=[已隐藏]
```

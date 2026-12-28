# 配置参考

按配置项查找来源、覆盖顺序、热生效与重启边界。生产检查清单见 [配置要点](/maintainer/reference/config-production)；合并与读取 API 见 [配置存储](/developer/architecture/config-storage)。

## 三类来源

| 来源 | 路径 | 内容 |
| --- | --- | --- |
| 主配置 | `config/pallas.toml` | 监听、端口、数据库、基础环境、角色与部署前提 |
| WebUI 落盘 | `data/pallas_config/webui.json` | 插件页、通用段、命令权限、策略与治理项 |
| 遗留 `.env` | 根目录 `.env` / `.env.{ENVIRONMENT}` | 仅兼容旧项或第三方插件；不再作为主入口 |

最终运行值以 WebUI 覆盖优先级最高。

## 主要配置入口

| 配置类型 | 位置 | 何时改 |
| --- | --- | --- |
| 主运行配置 | `config/pallas.toml` | 监听地址、端口、数据库、superusers、基础环境 |
| 运行中通用配置 | `data/pallas_config/webui.json` | WebUI 保存的插件与通用配置 |
| 遗留兼容环境变量 | `.env` | 仅兼容或第三方插件相关 |

## 覆盖顺序

低 → 高：

1. `pallas.toml`
2. `.env` / `.env.{ENVIRONMENT}`
3. `webui.json`

| 现象 | 原因 |
| --- | --- |
| `pallas.toml` 改对了但不生效 | 同名键已被 `webui.json` 覆盖 |
| WebUI 保存过同名项 | 最终值优先看 `webui.json` |

## 通常需重启

- 端口变更
- 数据库连接变更
- 主进程启动链相关环境变更
- 官方插件安装、卸载、升级

## 通常可直接生效

- 插件开关类配置
- 通用配置段
- 命令权限
- 冷却、频率、策略型配置
- 已接入热重载的插件页配置

::: warning 注意：生效条件
能否立即生效还取决于：

- 插件是否接入 `install_hot_reload_config`
- 配置是否只影响运行态
:::

## 排障顺序

1. 改的是 `pallas.toml`、WebUI，还是遗留 `.env`
2. 该键是否被 `webui.json` 覆盖
3. 启动配置还是运行态配置
4. 应热生效还是需重启
5. 当前 Bot 进程是否已读到新值

## 常见误判

### 改了 `pallas.toml`，行为没变

- 同名键已被 WebUI 覆盖
- 启动层配置未重启进程

### WebUI 保存成功，行为没变

- 插件未接热重载
- 该配置本来需重启
- 当前 Bot 进程未完成热重载或需要重启

### `.env` 改了与预期不符

- 该键不应再以 `.env` 为主入口
- 或已被更高优先级的 WebUI 落盘覆盖

## Docker 挂载与迁移

| 宿主机 | 容器内 |
| --- | --- |
| `pallas-bot/config/pallas.toml` | `/app/config/pallas.toml` |
| `pallas-bot/data/` | `/app/data/` |

从旧 `.env` 一次性迁移：

```bash
uv run python tools/migrate_env_to_pallas.py
```

## LLM 工具与联网搜索（WebUI AI 配置 → 对话策略）

日常在 **AI 配置 → 对话策略 → 工具 / 联网搜索** 修改；落盘为 `webui.json` 对应环境键。

| 键 | 说明 |
| --- | --- |
| `LLM_TOOLS_ENABLED` | 允许调用工具 |
| `LLM_TOOLS_SELECTIVE` | 按意图筛选工具 |
| `WEB_SEARCH_PROVIDER` | 主用搜索服务：`keenable`（默认）/ `deepseek` / `tavily` / `tinyfish` / `anysearch` / `firecrawl` / `exa` / `bocha` / `jina` / `brave` / `stepsearch` / `searchapi` |
| `WEB_SEARCH_STRATEGY` | 多源策略：`error_switch`（失败切换备用，默认）/ `empty_switch`（失败或无结果时切换）/ `primary_only`（仅主用）/ `round_robin`（在主用和已选备用间轮询，失败时回退） |
| `JINA_API_KEY` / `BRAVE_API_KEY` / `STEPSEARCH_API_KEY` | Jina、Brave Search 和阶跃网页搜索专用密钥，选择为主用或加入备用后使用 |
| `SEARCHAPI_API_KEY` | 可选 SearchApi 搜索密钥（`GET https://www.searchapi.io/api/v1/search`，返回 Google 网页搜索结果），选择为主用或加入备用后使用；不指定地区与语言时按美国、英文返回 |
| `ANYSEARCH_API_KEY` / `FIRECRAWL_API_KEY` / `EXA_API_KEY` / `BOCHA_API_KEY` | 对应服务的独立搜索密钥；还需选择为主用或加入备用顺序 |
| `ANYSEARCH_ANONYMOUS` / `FIRECRAWL_ANONYMOUS` | 允许未填密钥时按 IP 匿名请求，默认关闭；密钥失效不会切换匿名，服务商可能限制代理网络 |
| `WEB_SEARCH_FALLBACK_ORDER` | 备用顺序 JSON 数组，默认 `["deepseek", "tavily", "tinyfish"]` |
| `KEENABLE_API_KEY` | 可选 Keenable 搜索服务 Bearer 密钥（请求 `https://api.keenable.ai/v1/search`） |
| `DEEPSEEK_SEARCH_API_KEY` | 可选 DeepSeek 独立 Search API Bearer 密钥（固定请求 `https://api.deepseek.com/v1/tools/search`）；不读取模型用途的 `DEEPSEEK_API_KEY` |
| `WEB_SEARCH_API_URL` | 可选兼容搜索服务 POST 地址（Tavily 为 `https://api.tavily.com/search`） |
| `TAVILY_API_KEY` | 兼容搜索服务 Bearer 密钥（与 `WEB_SEARCH_API_URL` 配对） |
| `TINYFISH_API_KEY` | 可选 TinyFish 搜索密钥（`GET https://api.search.tinyfish.ai`，以 `X-API-Key` 发送，附带固定 `X-TF-Client-Name: Pallas-Bot`）；不指定地区与语言时按美国、英文返回 |

搜索词会发送给配置的第三方服务，请避免包含个人或敏感内容。DeepSeek Search API query 限 1–128 个 Unicode 字符；更长时跳过 DeepSeek 并原样尝试后续后端，不会截断；没有后备时返回 `web_search_failed`。其 API 每 1,000 次成功且有结果的请求当前收费 5 元，空结果不计费；搜索专用密钥与模型用途的 `DEEPSEEK_API_KEY` 及 `TAVILY_API_KEY` 均独立。默认按 Keenable、DeepSeek、兼容接口、TinyFish 的顺序尝试；TinyFish 搜索词超过 2000 字符时跳过。仅 `empty_switch` 在空结果时继续回退。使用 Keenable 前请阅读其[数据隐私说明](https://docs.keenable.ai/data-privacy)；其它服务请查看对应服务商隐私政策。操作说明见 [联网搜索](/guide/ai#联网搜索)。

## 相关阅读

| 目标 | 文档 |
| --- | --- |
| 生产检查清单 | [配置要点](/maintainer/reference/config-production) |
| 合并顺序与读取 API | [配置存储](/developer/architecture/config-storage) |
| 本机跑通 | [五分钟跑起来](/guide/quickstart) |
| 部署形态 | [运维入口](/maintainer/quickstart) |
| 运行中配置 | [WebUI 运维](/maintainer/operate/webui) |
| 保存后不生效 | [排障](/maintainer/operate/troubleshooting) |
| 站点定制与更新 | [升级](/maintainer/deploy/upgrade) |

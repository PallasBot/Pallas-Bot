# AI 扩展

想让 `@牛牛` 在群里陪你聊天？把聊天模型接上就行。这一页按控制台里的操作顺序，先让牛牛聊得起来，有需要再添唱歌和语音。牛牛自带的复读、喝酒和轮盘不用配这些，也能直接玩。

::: tip
**普通聊天**由 Bot 直接连模型提供方；只有唱歌、TTS 这些媒体能力，才需要额外装 Pallas-Bot-AI。
:::

## 能力对照

| 能力 | 群里命令（示例） | 依赖 |
| --- | --- | --- |
| LLM 聊天 | @ 牛；见 [@牛牛与复读](llm-and-repeater.md) | Bot 内核 + Provider（默认） |
| 翻唱 / 点歌 | `牛牛唱歌 …`、`牛牛点歌 …` | 媒体能力包 + AI Runtime + 插件 |
| 酒后对话 | 喝酒状态下的智能聊天 | 同 LLM 聊天 |
| 文生图 | `牛牛画画 …` | 画画插件网关（默认不经 AI Runtime） |

精确命令以 **牛牛帮助** 为准。

## 硬件要求

| 方案 | 说明 |
| --- | --- |
| 仅聊天（云端 API） | 配好 Provider 即可；**无需** AI Runtime |
| 仅聊天（本机 Ollama） | CPU 可跑但较慢；内存建议 ≥8GB；Bot 直连 Ollama |
| 唱歌 / TTS | 建议 **NVIDIA ≥6GB** 显存；需 AI Runtime（`pallas-bot-ai:latest`） |

---

## 主路径：先让 @ 能聊

### 1. 打开控制台

浏览器进入 `http://<主机>:8088/pallas/`，登录后切换到 **AI 工作区 → AI 配置 → 模型 → 模型与提供方**。下图使用模拟数据，不代表已连接真实模型服务。

![网页控制台 AI 配置：模型与提供方列表、模型配置和添加入口](/assets/webui-ai-config.png)

### 2. 配置模型与提供方

在 **AI 配置 → 模型 → 模型与提供方**：

1. 点击提供方列表的 **+** 添加云端服务商或本地 Ollama
2. 在 **连接与密钥** 填写 Base URL、密钥，在 **模型列表** 添加模型
3. 点击 **测试提供方** 并 **保存提供方**
4. 在 **任务编排** 按需要指定任务使用的模型

`LLM_RUNTIME` 已兼容为 Bot 内核运行时；聊天在 **模型与提供方** 测通即可，媒体服务状态另见下方媒体章节。

### 3. 打开对话总闸

打开 **AI 配置** 右上角的 **AI 服务** 开关。其它对话策略在 **AI 配置 → 对话策略**，遗留酒后与语音设置在 **AI 配置 → 高级**。对应环境变量：

| 键 | 说明 |
| --- | --- |
| **`LLM_CHAT_ENABLED`** | 智能对话总闸，默认关；打开后 @ / 接话走 Bot Provider |
| **`CHAT_ENABLE`** | 遗留酒后 RWKV，默认关；与上项独立，走 AI 仓 `/api/chat`（需 chat 资源包） |
| **`CHAT_TTS_ENABLE`** | 酒后对话出字后再跟语音（默认关；需 TTS 插件与媒体服务） |
| **`DRUNK_TTS_MIN_DRUNKENNESS`** | 附带语音的最低醉酒度，默认 `1` |
| **`DRUNK_TTS_MIN_CHARS`** | 酒后回文最短字数，默认 `6` |

二者（智能对话与 RWKV）都开时醉酒优先 LLM。醉酒度与语音阈值详见 [drink](../plugins/drink/README.md)、[tts](../plugins/tts/README.md)。

### 4. 验收

群里发：

```text
牛牛连通
```

或 `@牛牛` 试一句。失败时优先检查 **模型与提供方** 的连接与模型；聊天问题不要被媒体服务红灯误导。

---

## 聊得起来之后：AI 观测与对话策略

在侧栏切换 **AI 工作区**，按基础配置、学习与记忆、AI 观测分区使用。需限定账号或群聊的页面可在对应选择器中切换范围。

### AI 工作区分段

| 分段 | 做什么 |
| --- | --- |
| AI 配置 | 模型与提供方、对话、人格、会话、记忆、工具、知识库、表情、限额、高级配置 |
| 学习 | 表达样本、群黑话、回复画像与学习设置 |
| 记忆 | 群内长期记忆、人物与关系、知识图谱及维护 |
| 表情标注 | 图库识别及标注进度 |
| 运行概览 | 模型请求、Token、费用与成功率；页内可切换 AI 提醒及运行日志 |
| 用量统计 | Token、图片、检索与任务调用的用量分组 |
| 会话记录 | 查看对话、标注回复、试聊或清空上下文 |
| 回复诊断 | 检查回复依据、Prompt 组装及流水线 |

人物事实默认只在本群生效；跨群复用需用户同意。任务结果只投递到对应群。

工具清单、口语预览与覆盖在 **AI 配置 → 对话策略 → 工具**（观测里不再单独开一页）。

### 联网搜索

群里「搜一下…」「帮我搜…」会走工具 `web.search`。在 **AI 配置 → 工具 → 联网搜索** 配置；都留空时 Bot 会如实说搜不了。

在「联网搜索」里先选择**主用搜索服务**，再选择多源策略：

- **失败时切换备用**：主用请求失败或超时后，按「备用搜索顺序」依次尝试其它已配置服务（默认 Keenable → DeepSeek Search API → 兼容接口 → TinyFish）；
- **仅使用主用**：只请求主用服务，失败直接返回 `web_search_failed`。
- **失败或无结果时切换**：即使请求成功，若没有搜索结果也继续尝试备用服务。
- **自动轮询**：主用和已选备用轮流作为首选，失败后按顺序尝试下一家，空结果视为成功。不同请求会发送给不同服务商。

服务连续失败 3 次后暂停 60 秒。冷却结束后由下一次搜索检查恢复情况，手动测试成功也可提前恢复。仅主用模式不会绕过暂停或改用其它服务。健康统计按当前 Bot 进程内的服务请求计算，重启清零；手动测试更新最近状态，不计入成功率或平均耗时。刷新统计不会消耗搜索额度。

下方「服务配置」可分别配置和测试服务。测试仅向指定服务发送固定搜索词 `Python`，使用已保存的配置，可能消耗额度。默认空结果视为成功；选「失败或无结果时切换」后会将相同搜索词继续发送给备用服务，可能额外计费。若后续服务都失败，仍返回已有的空结果。

AnySearch、Firecrawl、Exa、博查需手动选为主用或加入备用顺序。AnySearch 和 Firecrawl 可分别开启匿名访问（默认关闭，按 IP 限额）；填入密钥后优先使用密钥，认证失败不会转为匿名请求。未配置的服务会被跳过。

| 字段 | 示例 |
| --- | --- |
| Keenable 搜索密钥（可选） | 在 Keenable 控制台复制 |
| DeepSeek Search API 密钥（可选） | DeepSeek API Key；固定请求官方独立 Search API |
| TinyFish 搜索密钥（可选） | 在 [TinyFish 控制台](https://agent.tinyfish.ai/api-keys) 创建 |
| AnySearch | `ANYSEARCH_API_KEY` 或开启 `ANYSEARCH_ANONYMOUS` |
| Firecrawl | `FIRECRAWL_API_KEY` 或开启 `FIRECRAWL_ANONYMOUS` |
| Exa | `EXA_API_KEY` |
| 博查 | `BOCHA_API_KEY` |
| Jina | `JINA_API_KEY` |
| Brave Search | `BRAVE_API_KEY` |
| 阶跃 StepSearch | `STEPSEARCH_API_KEY`，使用独立网页搜索接口 |
| SearchApi | `SEARCHAPI_API_KEY`，返回 Google 网页搜索结果 |

也可使用 [Tavily](https://app.tavily.com) 或其它兼容接口（`POST` + JSON `{"query":"…"}` + `Authorization: Bearer …`），填写接口地址与密钥：

| 字段 | 示例 |
| --- | --- |
| 兼容搜索接口地址（可选） | `https://api.tavily.com/search` |
| 兼容搜索接口密钥 | `tvly-…` |

DeepSeek 使用独立 Search API：`POST https://api.deepseek.com/v1/tools/search`，只发送搜索词，默认取 5 条且不抓取网页正文。官方要求 query 为 1–128 个 Unicode 字符；更长时会跳过 DeepSeek、原样尝试后续后端，不会截断搜索词；没有可用后备时返回 `web_search_failed`。当前官方价格为每 1,000 次成功且有结果的请求 5 元；空结果不计费。搜索专用密钥 `DEEPSEEK_SEARCH_API_KEY` 与模型用途的 `DEEPSEEK_API_KEY` 分开，后者不会启用搜索。不要把 DeepSeek 密钥填入 `TAVILY_API_KEY`。这与由 DeepSeek 模型服务端执行的[联网工具](https://api-docs.deepseek.com/zh-cn/guides/web_tools/)不同：服务端工具不另收搜索费，仅计模型 Token；当前 `web.search` 采用独立 Search API，不会自动启用模型服务端工具。详见 DeepSeek 的[搜索 API 文档](https://api-docs.deepseek.com/zh-cn/guides/search/)。

TinyFish 使用 TinySearch（TinyFish 面向 Agent 的网页搜索 API）：`GET https://api.search.tinyfish.ai?query=…`，以 `X-API-Key` 发送密钥，并附带固定请求头 `X-TF-Client-Name: Pallas-Bot`（只标识来源，不含用户数据）。不指定地区与语言，按 TinyFish 默认（美国、英文）返回；结果仍截取前 8 条。搜索词超过 2000 字符时跳过 TinyFish、原样尝试后续后端，不会截断。

SearchApi 使用 [Google 搜索接口](https://www.searchapi.io/docs/google)：`GET https://www.searchapi.io/api/v1/search?engine=google&q=…`，以 `Authorization: Bearer` 发送密钥；需手动选为主用或加入备用顺序。不指定地区与语言，按 SearchApi 默认（美国、英文）返回；只取一页，最多 8 条。部分结果是 Google 跳转链接（`https://www.google.com/goto?…`），链接原样保留，来源站点写在标题末尾；用 `web.fetch` 打开这类链接可能只得到 Google 的验证页，而不是原文。

并确认 **AI 配置 → 对话** 中允许对话调用工具。环境变量键为 `KEENABLE_API_KEY`、`DEEPSEEK_SEARCH_API_KEY`、`WEB_SEARCH_API_URL`、`TAVILY_API_KEY`、`TINYFISH_API_KEY`、`SEARCHAPI_API_KEY`；主用与回退顺序可用 `WEB_SEARCH_PROVIDER`、`WEB_SEARCH_STRATEGY`、`WEB_SEARCH_FALLBACK_ORDER` 调整。搜索词会发送给对应服务，可能包含消息中的内容；不要搜索个人信息或其它敏感内容。使用 Keenable 前请查看其[数据隐私说明](https://docs.keenable.ai/data-privacy)；使用 DeepSeek、Tavily、TinyFish、SearchApi 或其它服务时请查看对应服务商的隐私政策。

### 工具：何时交给模型

在 **AI 配置 → 对话策略 → 工具** 可覆盖触发说法，以及「何时交给模型」：

| 界面文案 | 含义 |
| --- | --- |
| 话题相关就带上（相关即带） | 话题与工具领域沾边时交给模型 |
| 说到触发词才带上（触发才带） | 平时不带；说到触发说法或经 `tools.find` 后才出现 |

后者更省上下文。模型到底看到了什么、回复会被哪些检查拦下，见 [牛牛的上下文与回复护栏](llm-context-and-guardrails.md)。开发向见 [Bot 内置 Agent 生命周期](/developer/architecture/agent-lifecycle)；HTTP 契约见 [Agent Platform API](/common/webui/api/09-agent-platform)；排障见 [LLM 与 AI](/maintainer/operate/llm-and-ai)。

---

### 定时跟进与独立查询

开启工具后，可以在群里 @ Bot 说「2分钟后提醒我喝水」，也可以直接用自然语言说明未来七天内的具体时间（模型整理时间与事项后会先请你确认）。相对时间支持整数秒、分钟和小时；也可用「定时提醒 <Unix 秒时间戳> <事项>」指定时刻。事项最多 200 字，只能安排未来 7 天内的一次提醒。Bot 每 15 秒检查到期任务，随后结合原会话生成或整理简短提醒，主动发到原群或私聊；**不要填写私密事项**。控制台人工创建和会话里让 Bot 创建的提醒使用同一套到期投递。

说「请委派子代理独立调研……」可让模型选择只读子代理。子代理能查询北京时间和网页搜索/抓取、群记忆与群历史、人物档案及只读插件工具，不能发送消息或再委派。需要网页资料时请先配置联网搜索后端。

## 进阶：唱歌 / TTS（媒体服务）

普通聊天无需安装 AI Runtime。要使用唱歌或 TTS，打开 **数据 → 媒体 → 媒体服务**。已有服务可直接跳到下一节。

### 本机一键安装

1. 在源码安装区点 **下载并安装**，选择要准备的能力，核对所需模型、磁盘空间和设备要求。
2. 查看安装计划里的 Redis 来源。若计划显示将创建专用实例，请确认凭据准备并允许启动。若提示需要外部 Redis，先按 [AI Runtime 安装指南](/maintainer/install/ai-runtime) 配置连接，再重新预检。
3. 确认计划后，在页面查看安装进度。安装结束后逐项查看能力自检结果；缺少的音色或权重可在 **媒体资产** 补齐。
4. 确认已安装并启用 `pallas-plugin-ai-media`，在测试群试一次点歌或「牛牛说」，以实际收到结果为准。画画插件 `pallas-plugin-draw` 需单独安装。

### 连接 AI Runtime

切回常规工作区，在 **数据 → 媒体 → 媒体服务**：

| 方式 | 做法 |
| --- | --- |
| **源码（推荐本机开发）** | 未安装：「下载并安装」。托管目录已安装时打开/刷新会 `git fetch` 对比：有更新才显示「更新 Runtime」；已是最新则只留「仅重装依赖」作修复。探测失败时显示「检查并更新」。 |
| **Docker 全栈** | 用主仓 compose 起 `pallasbot-ai`。见 [Docker 部署](/maintainer/deploy/docker)。 |

控制台**不代跑** Docker。保存连接（含 Bearer）后，扩展基址会同步 Bot 侧 `AI_SERVER_*`，Token 同步 `TTS_API_TOKEN`。

然后：

1. **媒体 → 媒体资产**：官方权重可**分项下载 / 删除**（`sing_pallas` / `sing_pretrain` / `tts` 等）
2. **媒体 → 唱歌 / 牛牛说**：
   - 选择侧车**默认说话人**、**优先 SVC backend**（失败仍按 registry 回退）与 **TTS 参考音色**
   - TTS 页可配置 **中翻日**（开关、百度/有道与密钥；单独保存；落盘 AI `media_models.json`，未保存过回退 AI `.env`）
   - 同页嵌入插件配置（启停、音色映射、合成时长等）；服务地址不再在插件页填写
3. **自备唱歌音色**：放到 AI 仓 `resource/sing/models/<音色名>/`（目录名即 Speaker id，不要用 `pretrain`），刷新「唱歌」页应出现在 Speaker 列表；DDSP / RVC / SoVITS 文件约定见 [唱歌插件说明](../plugins/sing/README.md#自备音色)
4. **Docker**：页内只读就绪状态；下载换用 `pallas-bot-ai:latest` 并由启动脚本拉取；若 `data/` 卷可写，仍可切换默认说话人 / backend / 音色
5. 已有服务也需要在 Bot 的插件商店安装并启用 **`pallas-plugin-ai-media`**。

插件安装步骤见 [安装插件](install-plugins.md)

---

## 相关文档

- 维护者安装细节见 [AI Runtime](/maintainer/install/ai-runtime)  
- 运维排障见 [LLM 与 AI](/maintainer/operate/llm-and-ai)  
- 接话策略见 [@牛牛与复读](llm-and-repeater.md)  
- 组件边界见 [LLM 对话、媒体与 AI Runtime](ai-runtime-choice.md)

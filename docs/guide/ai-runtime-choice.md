# LLM 对话、媒体与 AI Runtime

只想在群里 `@牛牛` 聊聊天？在控制台接好聊天模型就行。想听牛牛唱歌、念消息，再装 Pallas-Bot-AI。

即使没接大模型，牛牛也能学群友说话、跟着复读。

## 选择组件

| 需要的能力 | 要配置什么 | 是否需要 Pallas-Bot-AI |
| --- | --- | --- |
| `@牛牛` 聊天、记忆、工具调用 | 控制台中的模型提供方、模型与对话开关 | 不需要 |
| 使用云端或本机 Ollama 模型聊天 | Provider 的 Base URL、密钥与模型 | 不需要 |
| 唱歌、TTS 等媒体任务 | AI Runtime、媒体能力包和对应插件 | 需要 |
| 遗留 RWKV 酒后对话 | AI Runtime 与旧聊天资源包 | 需要 |

普通聊天由 Bot 进程直接请求 Provider。媒体服务离线不会阻止 `@牛牛` 聊天；反过来，Provider 可用也不能代替媒体运行环境。

```mermaid
flowchart LR
    Need{需要什么能力?} -->|"@牛牛 聊天"| P["Bot 内核 + Provider<br/>控制台 AI 配置"]
    Need -->|"唱歌 / TTS"| A["Pallas-Bot-AI + 媒体包"]
    Need -->|"遗留 RWKV"| R["Pallas-Bot-AI + 旧聊天资源包"]
    P -->|"只配 Provider"| Done[完成]
    A -->|"部署 AI Runtime"| Done
    R -->|"部署 AI Runtime"| Done
```

## 配置所需能力

先[登录控制台](quickstart.md#安全访问与登录)，再选你想让牛牛做的事。聊天和唱歌可以分开配置。

<DocTabs>

<section data-tab-label="普通聊天">

### 普通聊天

进入 **AI 工作区 → AI 配置 → 模型 → 模型与提供方**，点提供方列表的 **+**。已有的[界面示意与字段说明](ai.md)可对照操作，不包含真实凭据。

![AI 配置页面：在模型与提供方列表中使用添加入口](https://PallasBot.github.io/Pallas-Bot-Docs/assets/webui-ai-config.png)

将下面字段逐项填入控制台，不要整块粘贴到配置文件。把示例地址换成供应商给出的 Base URL，把模型 ID 和密钥换成自己的值；不要在截图或求助日志里分享密钥。

```text
Base URL: https://provider.example/v1
模型 ID: your-model-id
API Key: <你的提供方密钥>
```

点击 **测试提供方** 并保存，然后开启 **AI 配置 → AI 服务**（`LLM_CHAT_ENABLED`）。到测试群明确 `@牛牛` 发一句话；收到对话回复才算验证成功。保存结果由控制台写入 `data/pallas_config/webui.json`，不必手动改文件。

</section>

<section data-tab-label="媒体与旧版 RWKV">

### 媒体与旧版 RWKV

唱歌和 TTS 需要 Pallas-Bot-AI。打开 **数据 → 媒体 → 媒体服务**，按部署方式选择：

- **本机源码**：按 [一键安装指南](/guide/ai#本机一键安装) 选择能力并确认安装计划。专用 Redis 的平台要求见 [AI Runtime 安装](/maintainer/install/ai-runtime)。
- **Docker 全栈**：用 [Compose 模板](/maintainer/deploy/docker) 部署 AI 和 Redis，再在控制台核对连接。
- **已有或远程服务**：填写 Bot 能访问的 AI 地址和鉴权信息，确认 AI 也能回调 Bot。服务启停和 Redis 由部署方管理。

安装对应插件后，在测试群确认能收到媒体结果。仅配置 Bot Provider 不会开启唱歌或 TTS。

</section>

</DocTabs>

## 排查入口

- `@牛牛` 没有回复：确认 `LLM_CHAT_ENABLED` 和 Provider 测通状态。
- 媒体任务没有结果：确认 AI Runtime、媒体能力包和 callback。
- 记忆检索不符合预期：确认存储已初始化；未配置可用 embedding 时，系统会使用关键词检索。

完整排障顺序见 [LLM 与 AI 运维](/maintainer/operate/llm-and-ai)。

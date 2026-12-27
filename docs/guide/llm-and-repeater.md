# `@牛牛` 与复读

牛牛平时自己接话，认准了 `@牛牛` 才认真聊。这是两条不同的路：**复读 / 接话**由 Repeater 用本机学到的语料来完成；**`@牛牛` 对话**才走你接好的聊天模型。模型不会反过来指挥 Repeater 发哪句。

```mermaid
flowchart LR
    Msg[群消息] --> Gate{明确 @ 牛牛?}
    Gate -->|否| Rep[复读 / 接话<br/>Repeater 检索本机语料]
    Gate -->|是| LLM[LLM 对话<br/>Bot Provider 多轮]
    Rep --> Out[发出回复]
    LLM --> Out
    Profile[群回复画像] -. 长度和节奏 .-> LLM
```

## 两条路径

| 路径 | 触发条件 | 行为 |
| --- | --- | --- |
| 复读 / 接话 | 日常群聊自动 | Repeater 从本机语料中检索、排序并直接发送 |
| `@牛牛` LLM 对话 | 明确 @ 牛，或明文点到该号专属自称 | 走 LLM 对话（仍带牛格与群味） |

LLM 对话走 **Bot Provider**（控制台 **AI 配置**）。**AI Runtime** 只用于唱歌 / TTS 等媒体与遗留 RWKV，与本页 LLM 对话路径无关。

明文点名时：专属自称（登录名 / 学到的外号，含「豆包牛牛」拆出的「豆包」等）优先唤起对应号；通称「牛牛」仍可唤起，但不独占。细则见 [persona · 通称与专属自称](../plugins/persona/README.md#通称与专属自称)。

## 复读 / 接话

- 日常群聊自动触发，优先本机学到的语料。
- 受牛格、群风格影响。
- 不调用 LLM 选句、润色、拼接或补写，Provider 忙碌也不会拖慢 Repeater 接话。

接话积极程度、语料来源、跨群共享模式（默认全局，可切互通模式）与多牛协同等可在控制台调整；详见 [复读插件](/plugins/repeater)。

## `@牛牛` LLM 对话

1. 在控制台 **AI 配置** 配好 Bot Provider 并测通。
2. 在 **AI 配置** 右上角打开 **AI 服务** 开关（**`LLM_CHAT_ENABLED`**）。
3. 在群里明确 `@牛牛`，或喊该号专属自称试一句。

对话模型结合牛格、记忆和当前群聊语境生成回复。详见 [智能对话（llm_chat）](/plugins/llm_chat) 与 [AI 扩展](ai.md)。

## 群回复习惯

群消息统计决定回复长度、段数和节奏倾向。同群账号共享画像，可以分别设置是否使用。控制台「学习 → 回复习惯」可查看统计，「学习设置」可暂停采集或清空全群画像。

旧版 Repeater 的 LLM 选句、润色和无语料补写在线任务均已删除；日常接话始终直接投递真实语料。

## 成功信号

- 未开 `LLM_CHAT_ENABLED` 时，日常接话仍可走语料。
- 打开总闸并 Provider 测通后，`@牛牛` 能收到 LLM 对话回复；日常接话仍由 Repeater 即时发送语料。

## 接下来做什么

- [`@牛牛` LLM 对话](/plugins/llm_chat)
- [复读 / 接话](/plugins/repeater)
- [牛格与群味](/plugins/persona)
- [AI 扩展](ai.md) · [LLM 对话、媒体与 AI Runtime](ai-runtime-choice.md)
- 想了解模型看到了什么、回复被怎么拦：[牛牛的上下文与回复护栏](llm-context-and-guardrails.md)
- 想了解群表达画像的后台整理与生效边界：[群洞察与回复习惯](/developer/architecture/group-insight-semantic-style)
- 开发者：[LLM 输出路径](/developer/architecture/llm-output-path)

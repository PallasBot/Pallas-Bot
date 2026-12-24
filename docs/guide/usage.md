# 命令与功能

牛牛在群里用命令（或 @ 牛牛）触发功能，完整列表与「何人可用」以 **牛牛帮助** 帮助图为准。本页只作索引，按「开箱即有 / 需安装官方插件 / 需额外能力」三组速查。

::: details 说明：权限三个词
| 词 | 意思 |
| --- | --- |
| 超管 | `pallas.toml` 里 `superusers` |
| 号主 | 该牛 `admins` 列表里的 QQ；配置见 [号主](bot-owner.md) |
| 群管 | QQ 群管理员 |
:::

## 开箱即有

| 命令 | 作用 |
| --- | --- |
| `牛牛帮助` | 功能帮助图；按「何人可用」确认当前权限 |
| `牛牛` | 打招呼（多牛同群可能齐回） |
| `牛牛喝酒` / `醒一醒` | 喝酒玩法 |
| `牛牛轮盘` | 轮盘；`牛牛救一下` / `牛牛补一枪` |
| （自然接话） | 学群友说话后复读接话 |

## 需安装官方插件

| 命令 | 插件包 |
| --- | --- |
| 决斗、八角笼 | `pallas-plugin-duel` |
| 谁是卧底 | `pallas-plugin-who-is-spy` |
| `牛牛做梦` | `pallas-plugin-dream` |
| MAA 远控 | `pallas-plugin-maa` |

安装步骤见 [安装插件](install-plugins.md)

## 需额外能力

| 命令 | 依赖 |
| --- | --- |
| `牛牛唱歌` / `牛牛点歌` / `牛牛说` | [Pallas-Bot-AI](https://github.com/PallasBot/Pallas-Bot-AI)（AI Runtime）+ `pallas-plugin-ai-media` |
| `牛牛画画` | 画画插件网关 + `pallas-plugin-draw`（默认不经 AI Runtime） |
| @ 牛 LLM 对话 | 控制台 **AI 配置** 打开 `LLM_CHAT_ENABLED`，并配置 Bot Provider；见 [AI 扩展](ai.md) |

连通性测试：群里发 `牛牛连通`（或 `牛牛网关`），各部署独立检测并回复，同一部署有多个牛牛时不重复回复。

## 成功信号

- 群里发 `牛牛帮助` 能收到帮助图。
- 已装插件的命令出现在帮助图中；AI 相关命令在 Provider / Runtime 配好后可用。

## 命令存在但我不能用

先看帮助图的「何人可用」。站点管理者可在 **控制台 → 命令权限** 核对生效等级，再检查插件是否在当前群启用；QQ 群管身份不保证能使用所有管理命令。

## 控制台入口

- **改配置**：通过[安全访问方式](quickstart.md#安全访问与登录)登录。
- **接上 QQ**：自备 OneBot V11 协议端并接入，见 [连接 QQ](connect-qq.md)。
- **关闭插件**：进入控制台 **插件**。
- **配置 Provider 或媒体**：进入 **AI 配置**。

面板说明见 [网页控制台](web-console.md)

## 接下来做什么

- [网页控制台](web-console.md)
- [@牛牛与复读](llm-and-repeater.md)
- [LLM 对话、媒体与 AI Runtime](ai-runtime-choice.md)

# 牛牛复读 `repeater`

学习群里的说话方式，接话、跟复读和贴表情。需要群内「自然接话」、不想每次都 `@` 时用本插件；明确叫牛来聊见 [智能对话](../llm_chat/README.md)。

**类型**：本体 core（默认加载）

## 安装

默认加载，无需单独安装。

## 看看牛牛怎么接话

下例是群聊示意。牛牛可能随机接话，不一定说同一句，也不保证每条都回。

<ChatPanel title="群聊示意">

<ChatMessage nickname="群友">这个活动有人去吗？</ChatMessage>

<ChatMessage nickname="牛牛">等我一下。</ChatMessage>

</ChatPanel>

日常聊天可触发随机接话；达到群内连续相同发言阈值时可能跟复读。想查固定命令，可发送：

```text
牛牛帮助
```

要禁用内容，回复目标消息并 `@牛牛` 说「不可以」，或发送 `不可以发这个` 禁用自己最近一条被引用的内容。撤回牛牛消息也可能将内容加入禁用。具体触发条件和使用者以帮助图和当前命令权限为准。

## 让哪些群互通？

`corpus_share_mode`（默认 `global`）控制同一部署内跨群范围；符合 `cross_group_threshold`（默认 `2` 个可共享群）的短句才会提升为跨群可复用语料。

要限制范围，在 **控制台 → 插件 → 复读** 把共享模式设为 `sharing_groups`。在互通组中将允许共享的群加入同一组，对该组启用「接话语料」，其余群不要加入。保存后用测试群核对成员与启用状态；随机不接话不能证明配置已生效。跨部署联邦请单独核对[共享范围](/common/corpus)。

## 常用调整

### 接话或插话太频繁？

- `answer_threshold`（默认 `3`）：调大后通常更少接话。
- `speak_threshold`（默认 `5`）：调大后通常更少主动发言。

### 连续同一句时才跟读？

`repeat_threshold`（默认 `3`）：达到这个连续相同发言次数才触发复读。例如改为 `4`，就不会在第三次触发这一条复读规则。

### 多只牛牛是否一起接话？

`fanout_enabled` 控制多牛协同接话。其余配置见 [复读配置源码](../../../packages/repeater/config.py)；控制台保存后写入 `data/pallas_config/webui.json`。

## 命令权限（代码默认）

| 命令 ID | 默认等级 |
| --- | --- |
| `repeater.ban` | 所有人 |
| `repeater.ban_latest` | 所有人 |

以控制台「命令权限」显示的生效等级为准。

## 排障

| 现象 | 处理 |
| --- | --- |
| 从不说话 / 话太多 | 调整阈值，并确认没有禁用过多内容 |
| 多牛同群只有一只接话 | 检查多牛接话与协同配置 |
| 不复读 | 检查跟复读频率和当前群聊模式 |

## 源码

[`packages/repeater/`](../../../packages/repeater/)

- `__init__.py`：元数据、禁用命令与帮助结构
- `config.py`：接话 / 复读 / 主动发言配置
- `handlers/`：学习、接话、禁用与决策

日常接话完全由 Repeater 从原始语料中选择并发送，不调用 LLM 选句或润色。Repeater 学到的牛格与群风格仍可作为明确唤醒 LLM 对话的表达参考，见 [persona](../persona/README.md)。

## 相关链接

- [命令权限](../../common/cmd_perm/README.md)
- [接话行为 persona](../persona/README.md)
- [`@牛牛` 与复读](../../guide/llm-and-repeater.md)

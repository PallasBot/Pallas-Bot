# 牛牛轮盘 `roulette`

开局先转一把轮盘，看看这枪落在谁头上。牛牛也可以解禁、再补一枪，喝醉以后甚至更容易炸膛。想在群里玩轮盘时用本插件；开局前记得给牛牛群管理员权限，不然踢人、禁言都做不了。

**类型**：本体 core（默认加载）

## 看看牛牛怎么转轮盘

<ChatPanel title="群聊示意">

<ChatMessage nickname="群友">牛牛轮盘</ChatMessage>

<ChatMessage nickname="牛牛">轮盘开局了，发「牛牛开枪」参与。</ChatMessage>

<ChatMessage nickname="群友">牛牛开枪</ChatMessage>

<ChatMessage nickname="牛牛">砰！这一枪轮到……</ChatMessage>

</ChatPanel>

示意内容，实际结果随对局和醉酒状态变化。

## 安装

默认加载，无需单独安装。

## 用法

| 命令 / 触发 | 场景 | 说明 |
| --- | --- | --- |
| `牛牛轮盘` / `牛牛轮盘踢人` / `牛牛轮盘禁言` | 群内 | 启动轮盘（默认禁言模式） |
| `牛牛开枪` | 群内 | 参与当前局 |
| `牛牛救一下 [@用户]` | 群内 | 尝试解禁，有概率炸膛 |
| `牛牛补一枪 [@用户]` | 群内 | 追加禁言，有概率炸膛 |

精确命令与「何人可用」以群内 **牛牛帮助** 为准。醉酒时表现可能更随机，见 [喝酒](../drink/README.md)。

## 命令权限（代码默认）

| 命令 ID | 默认等级 |
| --- | --- |
| `roulette.start` | 所有人 |
| `roulette.shot` | 所有人 |
| `roulette.rescue` | 所有人 |
| `roulette.punish` | 所有人 |
| `roulette.mode_switch` | 群管或号主 |

实际生效等级以控制台「命令权限」为准。面向用户的 usage 不要写死角色名。

## 配置

控制台对应插件页。见 [`packages/roulette/config.py`](../../../packages/roulette/config.py)。

保存后写入 `data/pallas_config/webui.json`。

## 排障

| 现象 | 处理 |
| --- | --- |
| 无法启动或动作失败 | 确认牛牛是本群管理员或群主，且有踢人 / 禁言等群管理权限 |
| 行为太随机 | 设计如此；醉酒时更明显 |

## 源码

[`packages/roulette/`](../../../packages/roulette/)

- `__init__.py`：元数据
- `commands.py`：开枪、救援、补枪
- `config.py`：玩法配置

## 相关链接

- [喝酒 drink](../drink/README.md)

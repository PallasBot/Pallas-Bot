# 牛牛决斗 `duel`

想在群里看牛牛打一场泰拉风味的决斗？@ 对手就能开打，也能把两只牛牛放进八角笼。打到一半还会有剧情事件，突然冒出抢答题。安装官方插件后就能玩。

**类型**：官方插件（需安装）

## 看看牛牛怎么打

<ChatPanel title="群聊示意">

<ChatMessage nickname="群友">牛牛决斗 @群友</ChatMessage>

<ChatMessage nickname="牛牛">决斗开始！先看看这一幕会遇到谁。</ChatMessage>

<ChatMessage nickname="群友">投降</ChatMessage>

<ChatMessage nickname="牛牛">本局结束。</ChatMessage>

</ChatPanel>

对局内容随机，实际回复以当前配置为准。

## 安装

控制台插件商店，或：

```bash
uv run pallas ext install pallas-plugin-duel
```

安装后重启 Bot。详见 [安装插件](../../guide/install-plugins.md)。

## 用法

| 命令 / 触发 | 场景 | 说明 |
| --- | --- | --- |
| `牛牛决斗 @对手` | 群内 | @ 一名对手；可选在末尾加幕数 |
| `牛牛决斗 @牛A @牛B` | 群内 | 两只牛直接开打 |
| `八角笼牛` | 群内 | 随机抽两只在线牛开战；可选加幕数 |
| 按幕面提示回复干员名或关键词 | 群内 | 抢答环节限时作答 |
| 对局中发送 `投降` / `认输` | 群内 | 参战的人类玩家本人认输并结束决斗（双牛局不可投降） |
| `决斗事件重载` | 群内 | 重新加载剧情事件资源 |

幕数为可选参数，直接写数字加「幕」或「回合」，范围 1～配置上限（默认 20）；不写则使用默认场数。

```text
牛牛决斗 @对手 1幕
牛牛决斗 @牛A @牛B 1幕
八角笼牛 1幕
```

示例中的「对手」「牛A」「牛B」请替换为群内实际 @ 对象；不要输入方括号或字母 N。

精确命令与「何人可用」以群内 **牛牛帮助** 为准。同群同时仅一场。

## 命令权限（代码默认）

| 命令 ID | 默认等级 |
| --- | --- |
| `duel.duel` | 所有人 |
| `duel.cage` | 所有人 |
| `duel.reload_events` | 群管或号主 |

实际生效等级以控制台「命令权限」为准。面向用户的 usage 不要写死角色名。

## 配置

控制台对应插件页；字段以扩展仓 `pallas-plugin-duel` 的 `config.py` 为准。

干员头像等资源（主仓脚本）：

```bash
uv run python scripts/fetch_arknights_duel_data.py
```

## 排障

| 现象 | 处理 |
| --- | --- |
| 无法开战 | 同群同时仅一场；检查 @ 与牛是否在线 |
| 乱入无头像 | 执行上方资源脚本 |

## 源码

扩展仓 `pallas-plugin-duel`（不在主仓 `packages/`）。资源脚本：[`scripts/fetch_arknights_duel_data.py`](../../../scripts/fetch_arknights_duel_data.py)。

仓库：[Plugin-Duel](https://github.com/PallasBot/Plugin-Duel)

## 相关链接

- [命令权限](../../common/cmd_perm/README.md)
- [安装插件](../../guide/install-plugins.md)

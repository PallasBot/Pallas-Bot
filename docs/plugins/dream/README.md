# 牛牛做梦 `dream`

喝过酒的牛牛，有时会做起梦来。梦里说出的胡话会冒在群里，也可能漂到别的群去；偶尔还会捡到别的牛牛留下的梦话。想玩跨群梦话时再装本插件，常和[喝酒](../drink/README.md)一起用。

**类型**：官方插件（需安装）

## 看看牛牛怎么做梦

<ChatPanel title="群聊示意">

<ChatMessage nickname="群友">牛牛做梦</ChatMessage>

<ChatMessage nickname="牛牛">（喝过酒的牛牛开始说起梦话……）</ChatMessage>

<ChatMessage nickname="群友">牛牛醒梦</ChatMessage>

<ChatMessage nickname="牛牛">梦醒了。</ChatMessage>

</ChatPanel>

梦话内容随机，也可能被其他牛的梦话串门。

## 安装

控制台插件商店，或：

```bash
uv run pallas ext install pallas-plugin-dream
```

## 用法

| 命令 / 触发 | 场景 | 说明 |
| --- | --- | --- |
| `牛牛做梦` | 群内 | 进入做梦状态，约 5～15 分钟 |
| `牛牛醒梦` / `牛牛别做梦` | 群内 | 结束做梦 |
| `牛牛醒一醒` | 群内 | 醒酒时一并结束做梦 |
| 回复目标消息并 @牛牛 说 `不可以` | 群内 | 清理梦库中匹配内容 |

精确命令与「何人可用」以群内 **牛牛帮助** 为准。若其他群没人做梦，也可能收不到漂流。

## 命令权限（代码默认）

| 命令 ID | 默认等级 |
| --- | --- |
| `dream.ban_cleanup` | 群管或号主 |

日常做梦命令以帮助图为准。实际生效等级以控制台「命令权限」为准。面向用户的 usage 不要写死角色名。

## 配置

控制台对应插件页。常用项含梦话间隔、保留天数等，以扩展仓 `config.py` 为准。

## 排障

| 现象 | 处理 |
| --- | --- |
| 无梦话 | 确认已发 `牛牛做梦`；无跨群漂流时也可能较静 |
| 内容过多 | 调小保留天数，或清理梦库 |

## 源码

扩展仓 `pallas-plugin-dream`。醉酒联动见主仓 [`packages/drink/`](../../../packages/drink/)。

仓库：[Plugin-Dream](https://github.com/PallasBot/Plugin-Dream)

## 相关链接

- [喝酒 drink](../drink/README.md)
- [命令权限](../../common/cmd_perm/README.md)

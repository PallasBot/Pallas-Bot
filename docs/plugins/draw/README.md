# 牛牛画画 `draw`

跟牛牛说想画什么，它就会按你的描述画一张；带张参考图，还能让它照着改。需要文生图、图生图时安装本插件。画画默认由插件直接连画图服务，不用另装 AI Runtime。

**类型**：官方插件（需安装）

## 看看牛牛怎么画

<ChatPanel title="群聊示意">

<ChatMessage nickname="群友">牛牛画画 一只戴斗篷的小羊</ChatMessage>

<ChatMessage nickname="牛牛">（发来一张画好的小羊图片）</ChatMessage>

<ChatMessage nickname="群友">牛牛画画 改成水彩风格</ChatMessage>

<ChatMessage nickname="牛牛">（按参考图发来水彩风格版本）</ChatMessage>

</ChatPanel>

## 安装

控制台插件商店，或：

```bash
uv run pallas ext install pallas-plugin-draw
```

## 用法

| 命令 / 触发 | 场景 | 说明 |
| --- | --- | --- |
| `牛牛画画 一只戴斗篷的小羊` | 群内 | 按文字生图 |
| `牛牛画画 改成水彩风格`（附参考图 / 回复图片） | 群内 | 按参考图改图，可多图；只附参考图时描述可省略 |

精确命令与「何人可用」以群内 **牛牛帮助** 为准。连通性可用 `牛牛连通` 测画图服务。

## 命令权限（代码默认）

| 命令 ID | 默认等级 |
| --- | --- |
| `draw.draw` | 所有人 |

实际生效等级以控制台「命令权限」为准。

## 配置

控制台 **插件 → 牛牛画画**：主 / 备画图线路在「画图网关」面板配置（第一条为主线）。可沿用 **AI 配置 · 接入** 的 Provider，也可手填地址与密钥。字段前缀多为 `pallas_image_*`。

保存后写入 `data/pallas_config/webui.json`。

## 排障

| 现象 | 处理 |
| --- | --- |
| 生成失败 | 看返回提示；持续失败时联系管理员，或用 `牛牛连通` 查看状态 |
| 次数或额度用尽 | 免费次数次日恢复；额外额度请联系管理员确认 |

## 源码

扩展仓 [`src/pallas_plugin_draw/`](https://github.com/PallasBot/Plugin-Draw/tree/main/src/pallas_plugin_draw)。主仓参考图逻辑：[`pallas/core/platform/media/draw_reference.py`](../../../pallas/core/platform/media/draw_reference.py)。

仓库：[Plugin-Draw](https://github.com/PallasBot/Plugin-Draw)

## 相关链接

- [命令权限](../../common/cmd_perm/README.md)
- [AI 扩展](../../guide/ai.md)

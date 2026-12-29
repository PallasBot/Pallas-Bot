<div align="center">
  <img alt="Pallas-Bot" src="docs/plugins/assets/brand-avatar.png" width="220" height="220" />
  <h1>Pallas-Bot</h1>

  <p><em>「我是来自米诺斯的祭司帕拉斯，会在罗德岛休息一段时间......<br>虽然这么说，我渴望以美酒和戏剧被招待，更渴望走向战场。」</em></p>

  <p>
    <b>每个群都能养出一只不一样的牛牛。</b><br>
    一只靠群友带大的 QQ 机器人；群风决定牛品，群友决定牛生。
  </p>

[![最新版本](https://img.shields.io/github/v/release/PallasBot/Pallas-Bot)](https://github.com/PallasBot/Pallas-Bot/releases/latest)
[![license](https://img.shields.io/badge/license-AGPL3.0-FE7D37)](./LICENSE)
[![python](https://img.shields.io/badge/Python-3.12-blue)](https://www.python.org)
[![nonebot2](https://img.shields.io/badge/nonebot2-%3E%3D2.4.4-EA5252)](https://nonebot.dev/)
[![community-bots](https://img.shields.io/endpoint?url=https%3A%2F%2Fstats.pallasbot.top%2Fv1%2Fbadges%2Fbots-online)](https://stats.pallasbot.top/)
[![stars](https://img.shields.io/github/stars/PallasBot/Pallas-Bot?style=social)](https://github.com/PallasBot/Pallas-Bot/stargazers)

[文档站](https://PallasBot.github.io/Pallas-Bot-Docs/) · [快速开始](https://PallasBot.github.io/Pallas-Bot-Docs/guide/quickstart) · [领养牛牛](#qq-群) · [社区中心](https://stats.pallasbot.top/) · [反馈问题](https://github.com/PallasBot/Pallas-Bot/issues/new/choose)

</div>

<details>
<summary>偷看牛牛的聊天记录</summary>

<p align="center">
  <img alt="群友问牛牛知不知道帕拉斯，牛牛回答「知道呀，就是我嘛」" src="docs/plugins/assets/readme-chat-pallas.jpg" width="300" />
  <img alt="群友问牛牛开不开心，牛牛回答「开心呀，被你们这样围着说话就挺开心的」" src="docs/plugins/assets/readme-chat-happy.jpg" width="300" />
</p>

</details>

## 🐮 牛牛会什么？

- **学习型复读**：牛牛会学习群友之间的对话，用学来的话参与群聊。即使没有接入大模型，牛牛也能自己接话。
- **聊天**：接入大模型后，牛牛可以和群友聊天，也能记住以前聊过的事。
- **喝酒**：可以请牛牛喝酒，喝醉了的牛牛会变得不太一样。
- **查资料**：可以查询明日方舟的干员、剧情和游戏资料。

## 🧩 牛牛还能做什么？

安装插件或配置相应服务后，还可以：

- **[唱歌和牛牛说](docs/guide/ai.md#本机一键安装)**：选个喜欢的音色，让牛牛唱歌或念出你写的话。
- **[森空岛](https://github.com/PallasBot/pallas-plugin-skland)**：让牛牛帮你查询明日方舟游戏数据。
- **[MAA 远控](https://PallasBot.github.io/Pallas-Bot-Docs/plugins/maa)**：可以让牛牛帮你控制 MAA。
- **更多插件**：在插件商店挑选需要的插件。

## 🛠️ 怎么养牛牛？

- **网页控制台**：在浏览器里管理牛牛的账号、插件和命令权限。
- **共享语料**：可以指定哪些群共享语料，也可以接入社区共享语料池。
- **多账号协同**：可以同时养好几只牛牛，让它们在同一个群里一起接话。
- **插件扩展**：除了社区插件，牛牛也支持安装 NoneBot 插件。

<details>
<summary>看看控制台首页</summary>

![Pallas-Bot 网页控制台首页仪表盘](https://raw.githubusercontent.com/PallasBot/Pallas-Bot-WebUI/dev/docs/assets/console-dashboard.png)

</details>

## 🚀 快速开始

想自己养牛牛，可以参考下面的部署教程。<br>
不想折腾部署，也可以加入 [QQ 群](#qq-群) 领养一只牛牛。

- **Windows x64 电脑**：[下载牛牛桌面版](https://github.com/PallasBot/Pallas-Bot-Desktop/releases/latest)。初次部署选安装版，可引导准备运行环境和牛牛本体；已有后端也可以使用便携版。
- **用 Docker**：参考 [Docker 部署](https://PallasBot.github.io/Pallas-Bot-Docs/maintainer/deploy/docker)，数据库也会一起启动。
- **不用 Docker**：下载 [Release 部署包](https://PallasBot.github.io/Pallas-Bot-Docs/maintainer/install/bot)，准备好 Python 3.12、`uv` 和 PostgreSQL。
- **想折腾源码**：照[源码安装](docs/guide/install-source.md)配好环境。

启动后，按[快速开始](docs/guide/quickstart.md)登录控制台，用 OneBot V11 协议端[连接 QQ](docs/guide/connect-qq.md)。

连上后，在群里或私聊牛牛发一句 `牛牛帮助`，就能看到牛牛会的功能。

> [!WARNING]
> 不要为了登录控制台把 `8088` 端口直接开放到公网。

### 想让牛牛唱歌或说话？

在插件商店安装 `pallas-plugin-ai-media`，再打开控制台 **数据 → 媒体 → 媒体服务**。

- **本机源码部署**：点「下载并安装」，选好需要的能力，确认安装计划后即可查看进度和自检结果。符合条件的 Debian 13 amd64 环境可一并安装专用 Redis，其他环境请[配置外部 Redis](docs/maintainer/install/ai-runtime.md#媒体-redis-怎么选)。
- **Docker 部署**：按[媒体全栈指南](docs/maintainer/deploy/docker.md#使用独立模板)启动服务。已有媒体服务也可以直接在控制台填写连接信息。

普通聊天无需安装媒体服务。想让牛牛画画，请单独安装并配置 `pallas-plugin-draw`。

## 📚 明日方舟检索与 MCP

> 明日方舟的干员、技能、敌人、剧情和档案资料，都可以通过 MCP 查询。

### 使用托管 MCP

无需部署或注册，在支持 Streamable HTTP 的 MCP 客户端中添加：

```text
https://mcp.pallasbot.top/mcp
```

> 不含终末地；资料非实时更新，服务设有请求限流。详情见[使用说明](https://pallasbot.github.io/Pallas-Bot-Docs/common/mcp/)。

### 自行部署

资料按需准备，不随安装包分发。部署步骤、数据来源与使用条件见 [方舟查询与 HTTP MCP](docs/developer/architecture/arknights-mcp.md)。

## 📖 文档与相关项目

<a href="https://PallasBot.github.io/Pallas-Bot-Docs/"><img src="https://img.shields.io/badge/文档站-GitHub%20Pages-FE7D37" alt="docs on GitHub Pages"></a>
<a href="https://PallasBot.github.io/Pallas-Bot-Docs/guide/quickstart"><img src="https://img.shields.io/badge/指南-快速开始-8A2BE2" alt="quickstart"></a>
<a href="https://pallasbot.notion.site/388943646d10813d9ff4dcb70d7c28e8?source=copy_link"><img src="https://img.shields.io/badge/Notion-%E7%94%A8%E6%88%B7%E5%85%AC%E5%BC%80%E8%BF%9B%E5%B1%95-000000?logo=notion" alt="用户公开进展"></a>

### 相关仓库

| 仓库 | 说明 |
| --- | --- |
| [Pallas-Bot-Docs](https://github.com/PallasBot/Pallas-Bot-Docs) | 文档站源码 |
| [Pallas-Bot-WebUI](https://github.com/PallasBot/Pallas-Bot-WebUI) | 控制台前端 |
| [Pallas-Bot-Desktop](https://github.com/PallasBot/Pallas-Bot-Desktop) | Windows 安装器与桌面客户端 |
| [Pallas-Bot-AI](https://github.com/PallasBot/Pallas-Bot-AI) | 唱歌 / TTS 等 AI Runtime |
| [TogetsuDo on Hugging Face](https://huggingface.co/TogetsuDo) | 社区 RVC / DDSP-SVC 音色模型下载 |
| [Pallas-Bot-Community-Stats](https://github.com/TogetsuDo/Pallas-Bot-Community-Stats) | 社区统计与语料中心服务 |
| [community-plugin-index](https://github.com/PallasBot/community-plugin-index) | 社区插件商店索引 |

## 💻 开发与贡献

欢迎给牛牛添点新本事，也欢迎参与文档编写、问题反馈和插件开发。

<a href="CONTRIBUTING.md"><img src="https://img.shields.io/badge/CONTRIBUTING-贡献指南-00A3FF" alt="CONTRIBUTING"></a>
<a href="AGENTS.md"><img src="https://img.shields.io/badge/AGENTS-开发约定-4EA94B" alt="AGENTS.md"></a>
<a href="https://qm.qq.com/q/yIiAajYwms"><img src="https://img.shields.io/badge/群-牛牛听话!-red?logo=tencent-qq" alt="开发者群"></a>
<a href="https://app.notion.com/invite/620c7eed0a3087b751896407b8dc8cbf915f3a22"><img src="https://img.shields.io/badge/Notion-%E5%8A%A0%E5%85%A5%E5%8D%8F%E4%BD%9C%E5%8C%BA-000000?logo=notion" alt="加入 Notion 协作区"></a>

## 🤝 社区与支持

### 🌐 牛牛社区

想看看大家都养出了什么样的牛牛？去社区中心逛逛，看看全网在线牛牛、部署规模与社区状态。

<a href="https://stats.pallasbot.top/"><img src="https://img.shields.io/badge/社区中心-stats.pallasbot.top-FE7D37" alt="社区中心"></a>

<img src="https://img.shields.io/endpoint?url=https%3A%2F%2Fstats.pallasbot.top%2Fv1%2Fbadges%2Fdeployments-online" alt="deployments online">
<img src="https://img.shields.io/endpoint?url=https%3A%2F%2Fstats.pallasbot.top%2Fv1%2Fbadges%2Fbots-online" alt="bots online">

自己部署的牛牛也可以接入[社区共享语料](https://PallasBot.github.io/Pallas-Bot-Docs/common/corpus)。[在线统计与社区中心说明](https://pallasbot.github.io/Pallas-Bot-Docs/common/community_stats)

<a id="qq-群"></a>

### 💬 QQ 群

<table>
<tr>
<td><strong>开发与部署交流</strong></td>
<td>
<a href="https://qm.qq.com/q/yIiAajYwms"><img src="https://img.shields.io/badge/群-牛牛听话!-red?logo=tencent-qq" alt="开发者群"></a>
</td>
</tr>
<tr>
<td><strong>领养牛牛</strong></td>
<td>
<a href="https://qm.qq.com/q/5GjZ2xHeb6"><img src="https://img.shields.io/badge/群-西海福牛养殖基地-c73e7e?logo=tencent-qq" alt="西海福牛养殖基地"></a>
<a href="http://qm.qq.com/cgi-bin/qm/qr?_wv=1027&k=snSe5PkcmHZrD0OA5Wzl2RAnM-qoAMUc&authKey=T%2FQlcyy31oE7YyMDMd7Yys7utl5a9jP84VYgnknra8Knsq3BhEy5TrwiWK7rG8j6&noverify=0&group_code=1043301356"><img src="https://img.shields.io/badge/群-牛牛工坊-c73e7e?logo=tencent-qq" alt="牛牛工坊"></a>
</td>
</tr>
<tr>
<td><strong>闲聊</strong></td>
<td>
<a href="https://qm.qq.com/q/8P"><img src="https://img.shields.io/badge/群-西海福牛养殖学院-00A3FF?logo=tencent-qq" alt="西海福牛养殖学院"></a>
<a href="https://qm.qq.com/q/Qgc6ir7Jk"><img src="https://img.shields.io/badge/群-丽丽玛玛玛%3F-00A3FF?logo=tencent-qq" alt="丽丽玛玛玛"></a>
</td>
</tr>
</table>

### 💝 打赏

> 唔……是要请我喝酒吗？<br>
> 那我就不客气啦！

（请备注牛牛项目，感谢你的支持 ✿✿ヽ(°▽°)ノ✿）

<a href="https://afdian.com/a/misteo">
  <img width="200" src="https://pic1.afdiancdn.com/static/img/welcome/button-sponsorme.png" alt="爱发电">
</a>

## 🙏 致谢

感谢每一位为牛牛贡献代码、反馈问题和参与社区的朋友。

[![Contributors](https://contributors-img.web.app/image?repo=PallasBot/Pallas-Bot)](https://github.com/PallasBot/Pallas-Bot/graphs/contributors)

**数据与资源**

- [ArknightsGameData](https://github.com/Kengxxiao/ArknightsGameData)：提供明日方舟游戏数据。
- [ArknightsGameResource](https://github.com/yuanyan3060/ArknightsGameResource)：提供干员头像等资源。
- [PRTS.chat](https://prts.chat/) 与 [PRTS Terrarchive](https://github.com/HTian-qwq/prts-terrarchive)：提供方舟资料及检索相关资源；资料按上游声明使用，不随本项目分发。

**框架与工具**

- [NoneBot2](https://github.com/nonebot/nonebot2)、[NapCat](https://github.com/NapNeko/NapCatQQ)
- [jieba_next](https://github.com/mxcoras/jieba-next)、[beanie](https://github.com/BeanieODM/beanie)、[CustomMarkdownImage](https://github.com/Monody-S/CustomMarkdownImage)
- [nonebot-plugin-skland](https://github.com/FrostN0v0/nonebot-plugin-skland)：感谢原作者 [FrostN0v0](https://github.com/FrostN0v0)，牛牛的森空岛插件基于该项目适配。
- [MaaAssistantArknights](https://github.com/MaaAssistantArknights/MaaAssistantArknights)：牛牛的 MAA 远控基于其[远程控制协议](https://docs.maa.plus/zh-cn/protocol/remote-control-schema.html)。

## 🔗 开源项目友链

[MaiBot](https://github.com/Mai-with-u/MaiBot) · [gsuid_core](https://github.com/Genshin-bots/gsuid_core) · [zhenxun_bot](https://github.com/zhenxun-org/zhenxun_bot) · [Amiya-Bot](https://github.com/AmiyaBot/Amiya-Bot)

## 📈 Star History

[![Star History of PallasBot/Pallas-Bot](https://api.star-history.com/svg?repos=PallasBot/Pallas-Bot&type=Date)](https://www.star-history.com/#PallasBot/Pallas-Bot&Date)

## 📄 许可证

本项目采用 [AGPL-3.0](LICENSE)（GNU Affero General Public License v3.0）许可证。

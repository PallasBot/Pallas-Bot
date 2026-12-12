<div align="center">
  <img alt="Pallas-Bot" src="docs/plugins/assets/brand-avatar.png" width="220" height="220" />
  <h1>Pallas-Bot</h1>

  <pre><code>「我是来自米诺斯的祭司帕拉斯，会在罗德岛休息一段时间......虽然这么说，我渴望以美酒和戏剧被招待，更渴望走向战场。」</code></pre>

  <p>
    <a href="https://PallasBot.github.io/Pallas-Bot-Docs/guide/quickstart">安装文档</a> ·
    <a href="https://github.com/PallasBot/Pallas-Bot/issues/new/choose">报告 Bug</a> ·
    <a href="https://github.com/PallasBot/Pallas-Bot/issues/new/choose">提出新特性</a>
  </p>
</div>

<div align="center">

[![license](https://img.shields.io/badge/license-AGPL3.0-FE7D37)](./LICENSE)
[![python](https://img.shields.io/badge/Python-3.12-blue)](https://www.python.org)
[![nonebot2](https://img.shields.io/badge/nonebot2-%3E%3D2.4.4-EA5252)](https://nonebot.dev/)
[![stars](https://img.shields.io/github/stars/PallasBot/Pallas-Bot?style=social)](https://github.com/PallasBot/Pallas-Bot/stargazers)

![learning-repeater](https://img.shields.io/badge/Core-%E5%AD%A6%E4%B9%A0%E5%9E%8B%E5%A4%8D%E8%AF%BB-8A2BE2)
[![community-bots](https://img.shields.io/endpoint?url=https%3A%2F%2Fstats.pallasbot.top%2Fv1%2Fbadges%2Fbots-online)](https://stats.pallasbot.top/)
[![tencent-qq](https://img.shields.io/badge/%E7%BE%A4-开发者群-red?style=flat&logo=tencent-qq)](https://qm.qq.com/q/yIiAajYwms)
[![tencent-qq](https://img.shields.io/badge/%E7%BE%A4-拉牛牛-c73e7e?style=flat&logo=tencent-qq)](#qq-群)

</div>

<p align="center"><b>牛牛是会学习群聊习惯的复读机</b>：群友说什么牛牛就说什么，也能结合聊天上下文、记忆和工具与群友对话。</p>

> 喜欢牛牛，就给牛牛点个 **⭐** 吧！

## ✨ 特性

🔁 **学习型复读**：学习群友说过的话，自动接话、跟复读和贴表情。

💬 **群聊对话**：结合上下文、记忆和群聊风格与群友对话，也能查询资料、调用工具。

🔎 **明日方舟检索与 MCP**：查询明日方舟 PRTS 资料，也可提供给外部 Agent。

🧩 **控制台与插件**：通过 WebUI 管理牛牛，按需安装社区插件与 NoneBot 插件。

🌐 **按需部署**：支持接入社区共享语料池，也支持多 worker 分片运行。

<details>
<summary>笨笨牛牛</summary>

<p align="center">
  <img alt="牛牛在群聊中发送消息" src="docs/plugins/assets/readme-fun-chat.jpeg" width="520" />
</p>

</details>

## 🎮 牛牛还能做什么

> 以下能力需要另行安装插件或配置服务。

🎵 **让牛牛唱歌**：点一首歌，让牛牛唱给群友听；也支持文字转语音。了解 [AI 媒体服务](https://github.com/PallasBot/Pallas-Bot-AI)。

🏝️ **森空岛**：通过[森空岛插件](https://github.com/PallasBot/pallas-plugin-skland)查询明日方舟游戏数据。

🤖 **MAA 远控**：在群聊中远程操作 MAA。了解 [MAA 插件](https://PallasBot.github.io/Pallas-Bot-Docs/plugins/maa)。

🎲 **更多玩法**：在控制台的插件商店安装其他插件，也可以接入 NoneBot 插件。

## 🚀 快速开始

> [!NOTE]
> 前置：Python 3.12、PostgreSQL、OneBot v11 协议端（如 [NapCat](https://github.com/NapNeko/NapCatQQ)）。
>
> 不想装 Python 时，可用 [Docker 部署](https://PallasBot.github.io/Pallas-Bot-Docs/deploy/docker)。

```bash
# 获取代码
git clone https://github.com/PallasBot/Pallas-Bot.git
cd Pallas-Bot

# 安装依赖（推荐 uv）
pip install uv
uv sync

# 主配置（首次部署）
cp config/pallas.example.toml config/pallas.toml
# 编辑 [bootstrap]：监听、superusers、[bootstrap.postgres]

# 开始运行（单进程）
uv run pallas
```

浏览器打开 `http://<主机>:8088/pallas/`，使用启动日志中的密钥登录。  
更完整的上手说明见文档站 [快速开始](https://PallasBot.github.io/Pallas-Bot-Docs/guide/quickstart)。

## 📚 明日方舟检索与 MCP

> 牛牛把方舟资料接成了 MCP：可以查询干员、技能和敌人，也能检索 PRTS 剧情、干员档案与时间线。

### 使用托管 MCP

无需部署或注册，在支持 Streamable HTTP 的 MCP 客户端中添加：

```text
https://mcp.pallasbot.top/mcp
```

> 提供明日方舟官方剧情、干员档案与参考资料，不含终末地；资料非实时更新，服务设有请求限流。详情见[使用说明](https://pallasbot.github.io/Pallas-Bot-Docs/common/mcp/)。

### 自行部署

资料按需准备，不随安装包分发。部署步骤、数据来源与使用条件见 [方舟查询与 HTTP MCP](docs/developer/architecture/arknights-mcp.md)。

## 📖 文档与项目

> 安装与使用看文档站；想知道牛牛最近在推进什么，可以看公开进展。

<table>
<tr>
<td><strong>文档站</strong></td>
<td><a href="https://PallasBot.github.io/Pallas-Bot-Docs/"><img src="https://img.shields.io/badge/docs-GitHub%20Pages-FE7D37" alt="docs on GitHub Pages"></a></td>
</tr>
<tr>
<td><strong>快速开始</strong></td>
<td><a href="https://PallasBot.github.io/Pallas-Bot-Docs/guide/quickstart"><img src="https://img.shields.io/badge/guide-quickstart-8A2BE2" alt="quickstart"></a></td>
</tr>
<tr>
<td><strong>公开进展 / 里程碑</strong></td>
<td><a href="https://pallasbot.notion.site/388943646d10813d9ff4dcb70d7c28e8?source=copy_link"><img src="https://img.shields.io/badge/Notion-%E7%94%A8%E6%88%B7%E5%85%AC%E5%BC%80%E8%BF%9B%E5%B1%95-000000?logo=notion" alt="用户公开进展"></a></td>
</tr>
</table>

### 相关仓库

| 仓库 | 说明 |
| --- | --- |
| [Pallas-Bot-Docs](https://github.com/PallasBot/Pallas-Bot-Docs) | 文档站源码 |
| [Pallas-Bot-WebUI](https://github.com/PallasBot/Pallas-Bot-WebUI) | 控制台前端 |
| [Pallas-Bot-AI](https://github.com/PallasBot/Pallas-Bot-AI) | 唱歌 / TTS 等 AI Runtime |
| [TogetsuDo on Hugging Face](https://huggingface.co/TogetsuDo) | 社区 RVC / DDSP-SVC 音色模型下载 |
| [Pallas-Bot-Community-Stats](https://github.com/PallasBot/Pallas-Bot-Community-Stats) | 社区统计与语料中心服务 |
| [community-plugin-index](https://github.com/PallasBot/community-plugin-index) | 社区插件商店索引 |

## 💻 开发与贡献

> [!Important]
> 想为牛牛做贡献，请先阅读 [贡献指南](CONTRIBUTING.md) 与 [AGENTS.md](AGENTS.md)。也欢迎加入开发者群交流，或加入 Notion 协作区一起跟进任务。

<table>
<tr>
<td><strong>贡献指南</strong></td>
<td><a href="CONTRIBUTING.md"><img src="https://img.shields.io/badge/CONTRIBUTING-readme-00A3FF" alt="CONTRIBUTING"></a></td>
</tr>
<tr>
<td><strong>Agent 约定</strong></td>
<td><a href="AGENTS.md"><img src="https://img.shields.io/badge/AGENTS-md-4EA94B" alt="AGENTS.md"></a></td>
</tr>
<tr>
<td><strong>开发者群</strong></td>
<td><a href="https://qm.qq.com/q/yIiAajYwms"><img src="https://img.shields.io/badge/群-牛牛听话!-red?logo=tencent-qq" alt="开发者群"></a></td>
</tr>
<tr>
<td><strong>协作区邀请</strong></td>
<td><a href="https://app.notion.com/invite/620c7eed0a3087b751896407b8dc8cbf915f3a22"><img src="https://img.shields.io/badge/Notion-%E5%8A%A0%E5%85%A5%E5%8D%8F%E4%BD%9C%E5%8C%BA-000000?logo=notion" alt="加入 Notion 协作区"></a></td>
</tr>
</table>

## 🤝 社区与支持

### 🌐 社区中心

[Pallas-Bot 社区中心](https://stats.pallasbot.top/) 是面向大家的公开主站：可看在线部署与牛牛数量，逛金句投稿墙；也可直接在主站 [投稿](https://stats.pallasbot.top/submit)。

> 自部署用户还可在本机接入**社区共享语料**，或投稿牛牛消息正文，说明见文档 [语料联邦](https://PallasBot.github.io/Pallas-Bot-Docs/common/corpus) 与 [在线统计与社区主站](https://pallasbot.github.io/Pallas-Bot-Docs/common/community_stats)。

<table>
<tr>
<td><strong>社区中心主站</strong></td>
<td><a href="https://stats.pallasbot.top/"><img src="https://img.shields.io/badge/社区中心-stats.pallasbot.top-FE7D37" alt="社区中心"></a></td>
</tr>
<tr>
<td><strong>金句投稿</strong></td>
<td><a href="https://stats.pallasbot.top/submit"><img src="https://img.shields.io/badge/投稿-stats.pallasbot.top%2Fsubmit-8A2BE2" alt="金句投稿"></a></td>
</tr>
<tr>
<td><strong>在线部署 / 牛牛</strong></td>
<td>
<img src="https://img.shields.io/endpoint?url=https%3A%2F%2Fstats.pallasbot.top%2Fv1%2Fbadges%2Fdeployments-online" alt="deployments online">
<img src="https://img.shields.io/endpoint?url=https%3A%2F%2Fstats.pallasbot.top%2Fv1%2Fbadges%2Fbots-online" alt="bots online">
</td>
</tr>
</table>

<a id="qq-群"></a>

### 💬 QQ 群

> 部署牛牛遇到问题也可以进开发者群询问哦!

<table>
<tr>
<td><strong>开发者</strong></td>
<td>
<a href="https://qm.qq.com/q/yIiAajYwms"><img src="https://img.shields.io/badge/群-牛牛听话!-red?logo=tencent-qq" alt="开发者群"></a>
</td>
</tr>
<tr>
<td><strong>拉牛牛</strong></td>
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

请作者喝杯咖啡吧（请备注牛牛项目，感谢你的支持 ✿✿ヽ(°▽°)ノ✿）：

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

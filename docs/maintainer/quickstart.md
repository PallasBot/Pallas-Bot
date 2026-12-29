# 运维入口

本页帮助安装、运行并维护 Pallas-Bot。首次部署按下面的顺序完成；已在运行的实例可直接按任务进入对应页面。

## 推荐顺序

1. 先用 [快速开始](/guide/quickstart) 跑通实例。非 Docker 长期运行使用 [Release 部署包安装](/maintainer/install/bot)；需要修改代码时看 [源码安装](/guide/install-source)，使用容器时看 [Docker 部署](/maintainer/deploy/docker)。
2. 按需安装 [WebUI](/maintainer/install/webui)、[协议端](/maintainer/install/protocol) 和 [官方插件](/maintainer/install/official-extensions)。需要决斗、MAA 或其他扩展时，看 [安装插件](/guide/install-plugins)；接入 AI 时，看 [AI 扩展](/guide/ai) 和 [AI Runtime](/maintainer/install/ai-runtime)。
3. 完成配置与权限：用 [命令权限](/maintainer/operate/command-permissions) 管理命令可用范围，用 [Web 控制台](/maintainer/operate/webui) 管理运行中的实例。
4. 上线前按 [安装验收 Checklist](/maintainer/install/ga-install-checklist) 检查；长期运行默认用 [单进程部署](/maintainer/deploy/single-process)（可带 Embedding 辅进程）。

## 按当前任务

- **Windows x64 本机安装或连接已有实例**：使用[牛牛桌面版](https://github.com/PallasBot/Pallas-Bot-Desktop/releases/latest)，图形安装见 [快速开始](/guide/quickstart)。
- **使用 Release 部署包**：见 [Release 部署包安装](/maintainer/install/bot)，包含跨平台解压、配置与首次启动。
- **使用 Docker**：见 [Docker 部署](/maintainer/deploy/docker)，包含容器部署和运行方式。
- **升级现有实例**：见 [升级](/maintainer/deploy/upgrade)；从 3.x 升级时，先看 [3.x → V4 迁移](/guide/4.0-migration)。
- **查询配置键**：见 [配置参考](/maintainer/reference/config)。
- **处理运行问题**：见 [排障](/maintainer/operate/troubleshooting)；LLM 对话或记忆异常见 [LLM 与 AI](/maintainer/operate/llm-and-ai)。

多个 Bot 账号可由统一运行时接入；本机 Embedding 等能力按需使用辅进程。旧版分片部署升级前须按[手动迁移说明](/maintainer/deploy/single-process#从旧分片部署迁移-手动)停服、禁用自动拉起并完整备份；升级后手动核对配置与协议端 WS 地址。

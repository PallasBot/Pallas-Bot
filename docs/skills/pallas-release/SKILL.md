---
name: pallas-release
description: >
  当维护者说「发版」「release」「更新公告」「错开发版」「要发 Bot/WebUI/AI 了」时，优先读取本 SKILL。
  处理 Pallas-Bot 主仓、Pallas-Bot-AI 与 Pallas-Bot-WebUI 的发版（更新公告、本地签名 Tag、dev trunk / main 快进、打 tag / Release 工作流出包）。
  本 SKILL 是发版流程的唯一权威来源。
---

# Pallas 发版（Agent 入口）

> 本 Skill 描述 Pallas-Bot、Pallas-Bot-AI 与 Pallas-Bot-WebUI 的发版流程。维护者说「发版 / release」时读取并遵守。
> 本文是发版流程的**权威来源**，不再与外部规则双源维护。
> 人类维护者的发布说明见 [pallas-release](https://github.com/PallasBot/Pallas-Bot-Docs)（如有）。

## 发布约定

Bot、WebUI、AI 都从已通过 CI 的远端 dev 发布。main 只快进；不提交版本号、不自动 bump、不重写历史。正式版本只认本地签名的 annotated tag `vX.Y.Z`，GitHub 必须能验证签名。每次先给维护者确认范围、目标 SHA、版本、公告，并取得推进 main、推送和签名授权。

## 准备和预检

1. 确认相邻仓库使用官方 origin，检查 `git log origin/main..origin/dev --oneline`、配置、迁移、用户可见行为和跨仓 manifest。每仓单独准备 UTF-8 Markdown 公告，放在仓库外。保留旧 CHANGELOG 和 release-notes 作为历史归档，新变更写清提交标题，正式版在 GitHub Release 归档公告与相邻正式标签间的提交。
2. 在 Bot 仓运行 `python3 tools/release.py --bot v4.9.0 /path/bot.md --webui v1.3.0 /path/web.md --ai v4.2.0 /path/ai.md`。只保留要发布的组件；Bot 独立发布可用 `--pin-webui v1.2.1` 复用指定已发布控制台。默认只预检，核对输出。签名密钥须已登记到 GitHub，且本地 `git verify-tag` 能验证。发布命令会读取官方 origin 和 GitHub API，需要已登录的 gh。Bot 标签首行 `WebUI: vX.Y.Z` 由工具自动写入，公告不要以 `WebUI:` 开头。
3. 明确授权后原命令加 `--publish <预检确认码>`。先签名全部目标，再推进 Bot main 以满足兼容性检查，发布 WebUI 并确认 dist.zip，随后推送 Bot 标签，同时触发固定 WebUI 的 Bot Release 和 PyPI，二者成功后再发布可选 AI。跨仓不能原子回滚。独立发版也走此命令。不要在 Actions 中另建标签。
4. 失败先核对远端引用、运行记录和资产；已推标签不能移动或覆盖。重跑已有失败的运行，PyPI 已发布勿重复上传。未推送的本地标签仅在签名、公告与目标完全一致时复用。恢复联合发布时省去已完成组件，用 `--pin-webui` 指定已发布版本。检查版本、GitHub Release、镜像和 PyPI。重建只对当前 main 标签操作，防止覆盖 latest。AI 如需使用新版工作流恢复发布，在 dev 上手动运行 Release 并填 `rebuild_tag`。工作流按 GitHub 远端标签对象验签，发行附件和镜像均使用标签对应的原提交。
5. 修订公告用 Refresh Notes 提供新正文，先预览再 apply；保留兼容说明、致谢、安装说明与提交明细。`COMPONENT=Bot TAG=vX.Y.Z ANNOUNCEMENT="$(cat /path/notes.md)" python3 tools/refresh_release_notes.py` 可在本地预览，`APPLY=true` 才会写入。旧版支持从 main 读取历史公告。原签名标签保持不变。

## Bot 公告格式（按功能分类 + 二级列表）

公告按**功能分类**组织，**同一功能的多个点用二级列表**；不要同一分类标签反复并列独立条目，也不要把功能点硬塞成一条长句。

```markdown
- **功能分类**：
  - 该功能的一个变化点，简洁一句
  - 同一功能的另一个变化点
- **另一分类**：
  - 一个变化点
- 捆绑控制台 WebUI v0.9.x（Bot 捆绑控制台时单列一条）
```

- 每条公告简洁，**不写环境变量名、默认值、预算数值**（配置项点名留给文档）。
- 条目不用句号结尾（与 4.3.x 既有风格一致）。

### 兼容性

WebUI、AI 的 release-manifest.json 须包含完整 Bot min_commit，随功能更新。独立发布时必须已进入 Bot main，联合发布时还必须被本次 Bot 目标包含。发行页自动生成兼容提示。Bot 只捆绑已发布且兼容的 WebUI，固定版本不可降级。

## 流程文件维护

本文件为权威来源。修改三仓的 tools/release_tag.py 时同步保持一致。

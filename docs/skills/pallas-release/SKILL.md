---
name: pallas-release
description: >
  当维护者说「发版」「release」「更新公告」「错开发版」「要发 Bot/WebUI/AI 了」时，优先读取本 SKILL。
  处理 Pallas-Bot 主仓、Pallas-Bot-AI 与 Pallas-Bot-WebUI 的发版（更新公告、可选 chore(release)、dev trunk / main 快进、打 tag / Release 工作流出包）。
  本 SKILL 是发版流程的唯一权威来源。
---

# Pallas 发版（Agent 入口）

> 本 Skill 描述 Pallas-Bot、Pallas-Bot-AI 与 Pallas-Bot-WebUI 的发版流程。维护者说「发版 / release」时读取并遵守。
> 本文是发版流程的**权威来源**，不再与外部规则双源维护。
> 人类维护者的发布说明见 [pallas-release](https://github.com/PallasBot/Pallas-Bot-Docs)（如有）。

## 何时触发

- 维护者说「发版准备」「release」「错开发版」「Bot/WebUI/AI 该发了」。
- 默认 **patch**；WebUI 要 minor/major 时，若通过 PR 门禁推进 `main`，给 PR 打 `bump:minor` / `bump:major`。

## 发版前必读：摸清本版内容（决定公告质量）

发版前**先完整梳理本版带了什么**，再动笔写公告：

1. **本版功能/修复**：`git log origin/main..dev --oneline`（Bot/WebUI/AI 各自仓内跑），逐条看有没有 `feat` / `fix` / 行为变化；feature 分支已合入哪些。
2. **新配置项**（写公告必须点名，尤其面向用户的开关）：
   - 新增环境变量：搜 `os.getenv(`、`env_`、`REDIS_URL` 等模式，或对照 `config/pallas.example.toml` 与 `docs/`；
   - 新增 WebUI 可调项 / config 段：搜 `install_hot_reload_config`、`env_sections.py`、`webui.json` 相关；
   - 新默认值/行为变化（如开关默认关闭、限额默认值）要写清楚开启方式。
3. **CHANGELOG 里的「提前备忘」**：维护者可能提前在 `Unreleased` / 顶部写入备忘说明（新配置、新功能、已知限制），这些是**要整理进更新公告**的材料，不是重复的内部 commit 明细。
4. **各仓配套**：确认 WebUI、AI 的 `release-manifest.json` 所需 Bot `min_commit` 已进入 Bot `main`。独立发版不要求 Bot 已打标签或发布；联合发版还要检查本轮指定 Bot 标签包含此提交。
5. **错开发版**：若维护者要求 Bot 与 WebUI 错开/间隔发版，各自按本流程单独走，版本各自独立，互不绑定。

## 联合发版（Bot + WebUI，可选 AI）

同一轮需要新 WebUI 时优先使用此流程。各仓仍可按下文独立发版。确认发布范围、版本、提交、推送和打标签授权后再执行。

1. 先确保工作流变更已进入 Bot `main`。准备待发布分支，不要提前推 `main` 或打标签：Bot `dev` 写好正式版本号、CHANGELOG 与更新公告（`chore(release)` 可选，提交形态弹性；标题带 `[joint]` 时 Auto Tag Release 会跳过，由联合发布创建标签）；WebUI `dev` 已合并 `main` 历史并写好 Unreleased、更新公告和 manifest（最低提交由本版 Bot 包含，不要手改 `package.json` 版本）；AI 若参与，`main` 的 `pyproject.toml`、`uv.lock`、公告版本须就绪。推进后先等两仓 `dev` 的 CI 通过。
2. 在 Bot `main` 运行 **Joint Release**，填 Bot、WebUI 目标版本，`bump` 选 patch/minor/major 或已有正式版 existing，AI 留空即跳过。默认只预检：核对版本、更新公告、`main` 可快进、CI 成功与 manifest 兼容性，并拒绝已占用标签或分叉分支。
3. 确认后勾选 publish 一次完成：Bot `main` 快进到 `dev` 并创建标签（Actions 用内置 token 更新 Bot 引用，避免 Auto Tag 抢先触发）→ 以 `dev` 运行 WebUI Release（CI、递增版本、提交、同时将发版提交推送到 `main` 与 `dev`、打标并发布）→ Bot Release（固定 WebUI 标签）→ PyPI → 可选 AI。不要并行重复触发。
4. Actions 需要 Bot 仓 secret `PALLAS_RELEASE_TOKEN`（目标仓 Actions 读写、Contents 读）；Bot 仓 workflow 自身 `contents: write` 用于更新 Bot 引用，WebUI workflow 自身 `contents: write` 用于发版提交与分支同步。也可在 Bot 仓用已授权的 `gh`、`jq` 运行 `BOT=vX.Y.Z WEBUI=vA.B.C BUMP=patch AI=vD.E.F bash tools/joint_release.sh`，默认预检，确认后加 `PUBLISH=true`。本地用 PAT 执行时，若 Bot `dev` tip 是不带 `[joint]` 的 `chore(release)` 提交，Auto Tag 会按独立发版处理，联合发版优先经 Actions 执行。
5. 失败先看子任务链接；超时或取消协调器不会取消子任务。优先重跑失败的子任务，成功后用 `start` / `START=bot|pypi|ai` 接续（`webui` 失败后若尚未创建标签可原步重试）。WebUI 已创建标签时禁止再次 bump；必要时选原标签重建。WebUI 发版期间 `dev` 若有新提交会阻止推送，需手动同步后再继续。PyPI 成功后不要重复上传。发布完成后核对附件、镜像与 PyPI。

## 重建与公告刷新

- **重建**：在对应仓 Release 选择含新工作流的原标签，Bot/AI 填同一版本，Bot 固定原 WebUI 标签。WebUI 标签模式不递增版本。只重建当前正式版，防止覆盖 Docker `latest`。旧标签没有新工作流时勿直接派发。
- **Refresh Notes**：Bot `main` 的独立工作流，或本地 `COMPONENT=Bot TAG=vX.Y.Z python3 tools/refresh_release_notes.py`（组件 Bot/WebUI/AI）。取目标仓 `main` 中该版本的 `### 更新公告`，保留原兼容提示、安装说明和提交明细。默认预览，确认后选 apply 或加 `APPLY=true`。线上写入需要目标仓 Contents 读写的 `PALLAS_NOTES_TOKEN`，本地用 `gh`。旧模板无法识别时停止，勿借重建修改文案。

## 分支与合入顺序

- `dev` 是唯一 trunk：功能 / 修复分支从最新 `dev` 拉出，PR `--base dev`，默认 squash 合入（多 commit、值得保留内部历史的功能可用 `--no-ff` 真实 merge）。
- `main` 永远是 `dev` 的祖先（已发布指针），只由 `dev` 快进推进：`git checkout main && git merge --ff-only dev && git push origin main`。不直接提交 `main`、不向 `main` 开 merge PR、不产生 merge commit；热修也必须先经 `dev`（或 hotfix 分支合入 `dev`）再快进 `main`。如需 PR 门禁，使用 GitHub `Rebase and merge`（线性、无 merge 父节点）。
- WebUI 与 Bot 可以独立发版；Bot Release 复用已发布且兼容的 WebUI `dist.zip`，校验 SHA-256、版本、提交和清单后重新封装。指定 `webui_tag` 失败时不降级。
- **WebUI**：更新 `main` 后由 Release 递增版本并打 `v*` tag（`release.yml` 监听 **PR merged 到 main** 或 push `v*` tag / `workflow_dispatch` 触发；PR 合入时默认 patch 递增 `package.json` 并打 tag）。直接 ff 到 `main` 不会触发 PR merged 事件，若未由其他触发条件启动则用 `workflow_dispatch`。WebUI 的 `chore(release)` 提交本身不触发打 tag，由 Release 工作流处理。
- **Bot**：`Release` 工作流监听 `v*` tag push 与 `workflow_dispatch`。快进 `main` 后，若 **push 到 main 的 HEAD 提交**是 `chore(release): vX.Y.Z`，**Auto Tag Release**（`auto-tag-release.yml`）会代打 `vX.Y.Z` tag 并触发 `Release`（出 GitHub Release / 捆绑兼容的 `dist.zip` / Docker）与 **`publish-pypi-core`**（发布 `pallas-core` 到 PyPI）；带 `[joint]` 的提交由 Joint Release 创建标签与发布，Auto Tag Release 会跳过。**`chore(release)` 只是自动打 tag 的便利约定，不是发版前提**：不写 chore 或它不在 `main` HEAD 时，直接在 `main` 手动打并推送 `vX.Y.Z` tag 即可触发 `Release` 与 `publish-pypi-core`；也可对 `Release` 工作流 `workflow_dispatch`，传入 `version=vX.Y.Z`（可选 `webui_tag=v…`），此时 PyPI 需要对 `publish-pypi-core` 另行 `workflow_dispatch`。勿空等 auto-tag。
- **AI**：`Release` 工作流监听 `v*` tag push 与 `workflow_dispatch`；打并推送 `vX.Y.Z` tag 即可发版，不依赖 `chore(release)` 提交。仅正式发版更新 `latest` 和 CUDA 稳定镜像；预发布仅推版本标签。开发镜像仅手动在 `dev` 运行 Docker Build and Push。
- 开始发版前：确认 `main` 是 `dev` 的祖先（即 `dev` 未落后于 `main`），再叠本版功能。
- 本版尚未合入 `dev` 的功能（如 feature 分支）：先合入 / cherry-pick 到 `dev`，再发版。

## 普通功能 PR 的 CHANGELOG 约定

功能通过以 `dev` 为 base 的 PR 合入；此类 PR 的 CHANGELOG 素材应**随功能记录在 `dev`**，供后续发版引用：

- 每个普通功能 PR 写好 `## [Unreleased]`（只写 `### Added` / `### Fixed` / `### Changed` 明细，**不写** `### 更新公告`，也不改版本号），随 PR 合入 `dev`。更新公告留到真正发版时再依据明细整理。
- `Unreleased` 记录必须包含在功能 PR 中并随之合入，不单独补提交；关键是**每个功能 PR 都带一次**，素材随功能落到 `dev`。
- 发版时把 `dev` 上累积的 `Unreleased` 段标题转正式段 `## [X.Y.Z]`，补充 `### 更新公告`，版本号在发版提交里改。

这样发版面对的是一份已分好类的素材，无需再从几十条 commit 重新归纳。

## `dev` 上的提交形态（弹性）

`chore(release)` 是**可选约定**，不是发版前提：Bot 与 AI 都可以通过 tag 发版，合适时把版本号与本版 CHANGELOG 随同批改动一起提交即可，不必为发版单独再拆一条 chore。按场景选择：

1. **自动打 tag（Bot 需要 Auto Tag Release 时）**：在 `dev` tip 放一条 `chore(release): vX.Y.Z`，内容仅版本号 + 本版 CHANGELOG（Bot：`pyproject.toml`、`pallas/__init__.py`、`CHANGELOG.md`）；推送 `main` 后工作流会命中并自动打 tag。
2. **合并提交**：本版改动不多，或与 README / 文档修复同批时，直接把版本号与本版 CHANGELOG 并入同批提交；推送 `main` 后手动打 tag 发版。
3. 若采用 chore 形态，建议最多一条且位于 tip，且不要在它之后继续堆 `fix` / `feat`；若已经被顶掉，发版时直接改为手动打 tag 即可，不必为此强推重排。

参考拆分（可选）：

| 提交 | 内容 |
| --- | --- |
| `feat` / `fix` … | 本版代码与测试；不单独拆发版提交时可顺带改版本号与本版 CHANGELOG |
| `chore(release): vX.Y.Z`（可选） | 需要 Auto Tag Release 时使用；**仅**版本号 + 本版 CHANGELOG（Bot：`pyproject.toml`、`pallas/__init__.py`、`CHANGELOG.md`） |

## 提交与 PR

| 项 | 约定 |
| --- | --- |
| Commit | 发版提交；采用自动打 tag 约定时为 `chore(release): vX.Y.Z`（Bot / AI 不强制单独拆出） |
| PR 标题 | 与发版 commit 标题相同 |
| PR 正文 | 只写本版变更；不写打 tag、合入顺序、CI、强推等流程说明 |
| 合入方式 | 功能 PR 默认 squash 合入 `dev`（多 commit 功能可用 `--no-ff` 真实 merge）；`main` 通过 `git merge --ff-only dev` 快进。需要 PR 门禁时可用 GitHub `Rebase and merge` |
| dev 同步 | ff 后 `main == dev`，无需 reset 或同步 `dev`←`main` |

## CHANGELOG

各仓本版都写 **`### 更新公告`**，文风按面向用户的更新说明来写（直接、可读，少空话与内部黑话）：

- **一行一点**：用无序列表书写，每条说清一件事；可写得比 Added/Fixed 更面向使用场景，但避免内部黑话。
- 不用「你会明显感觉到」一类固定小节，也不写成一大段逗号串联。
- 不写发版操作句（例如须先发 WebUI tag、须强推 `dev`）。
- 可用 `### Added` / `### Fixed` / `### Changed` 作面向开发者的明细；Bot 捆绑控制台时在公告里单列一点写清 WebUI 版本。
- CHANGELOG 顶部保持简洁：写标题与（可选）Releases 链接即可，**不要**写「遵循 Keep a Changelog / 语义化版本」一类套话。
- **公告材料来源**：优先用 CHANGELOG 里维护者提前写的备忘说明 + 发版前梳理出的新功能/配置项；用面向用户的话重组，别照抄 commit 明细。

### Bot 公告格式（按功能分类 + 二级列表）

公告按**功能分类**组织，**同一功能的多个点用二级列表**；不要同一分类标签反复并列独立条目，也不要把功能点硬塞成一条长句。

```markdown
### 更新公告

- **功能分类**：
  - 该功能的一个变化点，简洁一句
  - 同一功能的另一个变化点
- **另一分类**：
  - 一个变化点
- 捆绑控制台 WebUI v0.9.x（Bot 捆绑控制台时单列一条）
```

- 每条公告简洁，**不写环境变量名、默认值、预算数值**（配置项点名留给 `### Added` / docs）。
- 条目不用句号结尾（与 4.3.x 既有风格一致）。
- `### Added` / `### Fixed` / `### Changed` 作面向开发者明细：每条 `* type(scope): 描述` **独立一行**、不换行拼接；可按需排序归组。

### WebUI 须写最低 Bot commit

WebUI 与 AI 的兼容提示由工作流读取 `release-manifest.json` 自动生成。完整 SHA 必须已进入 Bot `main`。CHANGELOG 的兼容说明放在版本标题与 `### 更新公告` 之间，避免在发行页重复显示；细节放在 `### 功能详情` 或 Added / Fixed / Changed。

## WebUI

1. 在 `CHANGELOG.md` 的 `<!-- entries -->` 下写 `## [Unreleased]`，兼容说明放在更新公告小节之前。
2. 更新 `release-manifest.json` 的 `requires.bot.min_commit`，使用完整 40 位 SHA；Release 会校验它可从 Bot `main` 到达，并将 manifest 作为资产及 `dist.zip` 内容发布。
3. 提交 `chore(release): vX.Y.Z` 且为 **`dev` tip**（预期合入后版本；**不要**手改 `package.json` version，由合入 `main` 的 Release 递增并打 tag）。
4. 按 Model B 将 `main` 从 `dev` 快进：`git checkout main && git merge --ff-only dev && git push origin main`。需要 PR 门禁时用 GitHub `Rebase and merge`，不产生 merge commit。
5. `release.yml` 在 PR merged 到 `main`、push `v*` tag 或 `workflow_dispatch` 时运行；由 Release 工作流递增 `package.json` 并打 `vX.Y.Z` tag、出 GitHub Release 资产。直接 ff 后若未自动触发，`workflow_dispatch` 传 `bump=patch`。确认出现 tag 与资产后再收尾；ff 后 `main == dev`，无需同步分支。

## Bot

1. 确认 `main` 是 `dev` 的祖先（`dev` 未落后于 `main`）→ 合入本版功能 → 再发版。
2. 同步 `pyproject.toml` 与 `pallas/__init__.py` 版本号（在发版提交里改）。
3. `CHANGELOG.md` 顶部写本版正式段（含更新公告；Bot 直接写 `## [X.Y.Z]`，不走 Unreleased）。
4. 准备本版提交：需要 Auto Tag Release 时，提交 `chore(release): vX.Y.Z`（版本文件 + CHANGELOG 同 commit）并放在 `dev` tip；否则可把这些改动并入普通提交，不必单独拆 chore。
5. 按 Model B 将 `main` 从 `dev` 快进：`git checkout main && git merge --ff-only dev && git push origin main`。
6. 发布并核对：
   - 若 `main` HEAD 是 `chore(release): vX.Y.Z`，Auto Tag Release 自动打 tag 并触发 `Release` 与 `publish-pypi-core`。
   - 否则在 `main` 手动打并推送 tag（`git tag -a vX.Y.Z -m "chore(release): vX.Y.Z" && git push origin vX.Y.Z`），由 tag 触发 `Release` 与 `publish-pypi-core`；必要时对工作流 `workflow_dispatch`（PyPI 需另触发 `publish-pypi-core`）。
   - Release 会按当前 Bot commit 选择兼容的最新 WebUI tag，手动传入 `webui_tag` 时也必须通过 manifest 校验；没有兼容 WebUI 时直接失败，不回退到 `main`。确认出现 `vX.Y.Z` tag、Release 资产与 PyPI 发布后再收尾；ff 后 `main == dev`，无需同步分支。

## Pallas-Bot-AI

1. 确认 `main` 是 `dev` 的祖先（`dev` 未落后于 `main`）→ 合入本版改动 → 再发版。
2. 同步 `pyproject.toml` 与 `uv.lock` 的版本号，并在 `CHANGELOG.md` 顶部写本版正式段与更新公告。chore 提交可选：可用一条 `chore(release): 发布 vX.Y.Z` 带上版本号、CHANGELOG 与同批文档，也可按普通提交发版，无需单独拆 chore。
3. 推送 `dev`，再将 `main` 从 `dev` 快进并推送。推送分支不会发布 AI 镜像。
4. 打并推送 `vX.Y.Z` tag 触发 `Release` 工作流（历史惯例用签名 annotated tag：`git tag -s vX.Y.Z -m "chore(release): 发布 vX.Y.Z" && git push origin vX.Y.Z`）；确认 tag、GitHub Release 资产（含 `release-manifest.json`）与版本镜像。
5. `release-manifest.json` 仅声明最低 Bot `min_commit`，Release 和镜像工作流通过 `.github/check-bot-release.sh` 检查其已进入 Bot `main`，不依赖版本标签。

## Bot 在 `main` 直接发版（禁止）

Model B 下禁止直接在 `main` 提交、amend 或发版。发版提交必须位于 `dev` tip，再按上文将 `main` 快进到 `dev`；热修也必须先经 `dev`，不得绕过 trunk。

## 错开发版

维护者要求 Bot 与 WebUI 错开 / 间隔发版时：

- **各自独立**走本流程：版本号各自计算、各自发版提交（`chore(release)` 可选）与 tag；`main` 仍按 Model B 从 `dev` 快进，不要求同一轮。
- 先发的一方按正常流程收尾（推进 `main`、出 tag、Release 就绪）；后发的一方发起前确认已发布的 `main` 是 `dev` 祖先，再叠发版提交。
- WebUI 的「需要 Bot commit …」必须以已进入 Bot `main` 的完整 SHA 为准；不要求 Bot 与 WebUI 同轮或按固定顺序发布。
- 更新公告里各仓各自单列，不混写。

## Agent

- 先给 CHANGELOG、版本、PR / 发版提交草案，确认后再提交 / 开 PR / `--force-with-lease`。
- 开 PR 后跟 CI 与有效 review；采用 Auto Tag 约定时若 tip 已不是 `chore(release)`，可直接改为手动打 tag，不必强行重排或强推 `dev`。
- Bot / AI 发版后确认 tag、`Release` 就绪；Bot 另确认 `publish-pypi-core` 已发布 PyPI。若自动触发未生效，手动打 tag / `gh workflow run Release` 并等到 Release 就绪。
- 不擅自强推 `main`；不默认登记 Notion。

## 流程文件维护

- 本 SKILL（`docs/skills/pallas-release/SKILL.md`）是权威来源；改流程时**先改这里**。
- 各工具使用的本地副本由各自环境同步，仓库文档不记录用户路径。

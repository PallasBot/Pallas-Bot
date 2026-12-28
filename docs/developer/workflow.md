# 贡献与提交流程

本页说明如何提 Issue / PR，以及提交前要过哪些检查。完整约定亦见仓库 [CONTRIBUTING.md](https://github.com/PallasBot/Pallas-Bot/blob/main/CONTRIBUTING.md) 与 [AGENTS.md](https://github.com/PallasBot/Pallas-Bot/blob/main/AGENTS.md)。

环境已就绪时，从这里开始贡献即可。架构专题、插件骨架、WebUI 窄屏细则等按改动范围再读。

## 推荐顺序

1. 搜索是否已有同类 Issue。
2. 阅读下方「编码前必读」中与本次改动相关的条目。
3. 本地跑通 ruff / 相关 pytest，再开 PR。
4. 一个 PR 只解决一类问题。

## Issue

提交前搜索是否已有同类问题：[Issue 列表](https://github.com/PallasBot/Pallas-Bot/issues)。

- **Bug**：现象、复现步骤、环境、脱敏日志
- **功能**：要解决的实际问题与期望行为
- **文档**：过时或缺失处可直接 PR

## 分支与 PR

- 日常开发：从 `dev` 拉分支，向 `dev` 提 PR。发布时只快进 `main`，版本与公告由签名标签提供，详见[发版流程](https://github.com/PallasBot/Pallas-Bot/blob/dev/docs/skills/pallas-release/SKILL.md)
- **一个 PR 只解决一类问题**（功能 / 修复 / 文档 / 重构勿混杂）
- **最小必要改动**：避免无关格式化、大范围重排；历史问题在说明里标注「历史遗留」与「本次引入」

## 编码前必读

| 主题 | 文档 |
| --- | --- |
| 目录与分层 | [仓库布局](/developer/reference/repo-layout) |
| 架构总览 | [架构总览](/developer/architecture/overview)、[LLM 与 AI](/maintainer/operate/llm-and-ai) |
| 插件组织 | [Golden Plugin](/developer/plugin-development/golden-plugin) |
| 命令权限 | [cmd_perm](/common/cmd_perm) |
| 配置落盘 | [配置存储](/developer/architecture/config-storage) |

## 提交前自检

```bash
uv run ruff check pallas/ packages/
uv run ruff format --check pallas/ packages/
uv run pytest   # 若改动涉及已有测试覆盖的行为
```

### 插件命令权限（cmd_perm）PR 清单

若新增或修改可走 cmd_perm 的命令：

- [ ] Matcher / 手动鉴权与 `extra["command_permissions"]`（或 `registry.DEFAULT_COMMAND_PERMISSIONS`）使用**同一命令 ID**
- [ ] `usage`、`menu_data.trigger_condition` **未写死**「群管/群主/仅管理员」等静态权限文案
- [ ] 已配置 `command_permission` / `command_permissions`，帮助图「何人可用」能反映当前等级
- [ ] 与权限无关的额外条件写在 `detail_des` 或 `docs/plugins/<name>/README.md`

### WebUI / 控制台页面

改动 **Pallas-Bot-WebUI** 或主仓内嵌控制台静态资源时，须在 **≤560px** 窄屏下自检布局。见 [WebUI 前端开发](webui.md)。

## 测试数量预算

`uv run python tools/check_test_budget.py` 统计测试文件与 pytest 全量收集用例数。预警线见 `pyproject.toml` 的 `[tool.test_budget]`；超出时仅提示审查，不阻断 CI，也无需在普通 PR 中调整预算。收集失败、真实回归失败及安全审计仍须通过。优先审查重复覆盖、真实回归价值及实际耗时，不为数量指标删减有效测试。

## CI 性能预算与三仓审计

Bot、WebUI、AI 共用只读统计入口（无需安装项目依赖）：

```bash
python tools/report_ci_performance.py --save-dir /tmp/pallas-ci-baseline
python tools/report_ci_performance.py --input-dir /tmp/pallas-ci-baseline --json
python tools/report_ci_performance.py --repo Pallas-Bot-AI --event all --workflow "Docker Build and Push"
```

默认分析各仓 `dev` 最新 50 条 push 运行（按工作流名过滤），抽取最近 6 次完成的成功/失败 Job 与步骤；用 `--since 2026-12-24T04:00:00Z` / `--until` 隔离改造前后时间窗口；API 额度不足时可使用已授权的 `GH_TOKEN` 或 `--jobs 0`。运行耗时是 Actions 创建到最终更新时间（WebUI 包含开发包发布），不是精确的 git push 到必需检查通过耗时；首个 Job 等待包含调度，不能用来推断各依赖 Job 的纯排队时长。另从成功 CI 的 Job 明细中统计最后一个验证 Job 完成时刻（WebUI 不含 publish-dev），作为验证完成耗时的近似值。P95 使用 nearest-rank；成功、失败、取消分别统计，重跑的运行仅计状态不计耗时，少于 5 次成功不判定预算。

| 仓库 | 初始 P95 观察预算 | 2026-12-24 P95 基线 |
| --- | ---: | ---: |
| Bot | 280 s | 278 s（37 次成功） |
| WebUI | 195 s | 185 s（42 次成功） |
| AI | 240 s | 235 s（12 次成功） |

性能预算仅作提醒，不替代安全扫描、回归或发版门禁。先记录相同工作流与事件、相近变更范围、冷/热缓存各至少 3 次；比较新旧 P50/P95 与实际关键步骤耗时，缓存上传与恢复计入，确认全量测试数、真实浏览器/Docker 验收和发布产物均不减少，再调整预算。GitHub 托管 runner 的耗时不是账单金额；不为追求预算降低检查等级或取消正式发版检查。

## 文档写作

### 代码示例

- 教程、开发指南或 API 说明中的代码块，前面说明它解决的场景；多个场景用 `###` 分开。
- 代码块后说明预期结果或关键行为；命令示例给出最小验证方式。
- 示例应可复制运行；占位符、前置配置和破坏性影响要明确标注。
- 只展示 import 或字段清单时，注明这是速查，并链接到完整示例。

### 链接与收尾

- 链接文字直接说明目标，不使用「点击这里」或裸 URL；外链优先指向稳定、具体的官方页面。
- 纯链接型收尾按页面目的命名：教程用 `接下来做什么`，开发 / 架构用 `后续阅读`，参考页 / 用户向插件页用 `相关链接`，维护用 `相关阅读`。
- 主题型小节（如 `相关配置`、`相关 API`）保留具体主题；同一页面不要同时使用多个含义相同的收尾标题。

### 搜索与可访问性

- 标题和开头正文写出用户会搜索的功能名、命令或错误现象；不要为了字数重复关键词。
- 图片和图表的 `alt` 描述其传达的信息；纯装饰图不承载信息。
- 参考页优先准确简洁，教程优先覆盖完成任务所需的前置条件、结果和失败处理，不人为扩写。

## Commit 信息

推荐格式（与仓库日常习惯一致）：

```text
feat(scope): 简要中文说明
fix(scope): …
docs(scope): …
refactor(scope): …
chore(scope): …
```

- 一个 commit 聚焦一件事
- **勿提交** `config/pallas.toml`、`data/`、`webui.json`、token 等私密内容

## 文档改动

- 用户向插件说明：`docs/plugins/<name>/README.md`（可复制 [TEMPLATE.md](https://github.com/PallasBot/Pallas-Bot/blob/main/docs/plugins/TEMPLATE.md)）
- 架构与开发约定：`docs/developer/`
- 在线站由 CI 将主仓 `docs/` 同步至 [Pallas-Bot-Docs](https://github.com/PallasBot/Pallas-Bot-Docs)（见 [docs/README.md](https://github.com/PallasBot/Pallas-Bot/blob/main/README.md#同步-web-文档)）

本地预览同步结果：

```bash
uv run python tools/scripts/sync_docs_to_web.py
# 在 Pallas-Bot-Docs 目录执行 npm run dev
```

## 沟通

可在 Issue 留言或加入 README 中的 QQ 开发者群。

## 后续阅读

- [本地开发环境](environment.md)
- [架构总览](/developer/architecture/overview)（改内核 / 归属边界时）
- [WebUI 前端开发](webui.md)（改控制台时）

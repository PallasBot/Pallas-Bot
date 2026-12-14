# 写社区插件并上架

> **目标**：把仓库整理成商店可识别的形态，供作者自检与维护者审核
> **准备**：已完成插件开发；了解 [Golden Plugin](/developer/plugin-development/golden-plugin) 代码合同  
> **完成之后**：提交社区插件收录 Issue；维护者审核并合并候选索引 PR 后，用户可安装

用户安装见 [社区插件商店](community-plugin-store.md)。

## 你要完成什么

| 阶段 | 产出 |
| --- | --- |
| 开发 | 符合 NoneBot 包结构的独立仓库 |
| 自检 | 命令型插件可用 `metadata` 生成声明并做 L1/L2 自检；画像适用范围见下文 |
| 收录 | 提交 [社区插件收录 Issue](https://github.com/PallasBot/community-plugin-index/issues/new?template=community-plugin-intake.yml)，由维护者审核 |

## 三种接入方式（落点相同）

| 方式 | 适用 | 做法 |
| --- | --- |
| 索引收录 | 希望公开展示、被商店发现 | 提交收录 Issue，由维护者审核 |
| Git 直装 | 运维自行安装，不进公共索引 | WebUI **插件商店 → 社区插件 → 从 Git 安装** |
| 手工投放 | 内网或本地调试 | 复制目录到 `local/plugins/<id>/` |

同名冲突时 **`local/plugins` 优先于官方插件**。

## 步骤 1：整理插件目录

安装器和作者工具都可以从仓库根目录识别根包、直接子包或 `src/<包名>/`。优先使用 `pyproject.toml` 中的 NoneBot 插件声明；有多个候选时请明确指定唯一插件。安装器会把选中的包内容移至 `local/plugins/<id>/`，因此包内请使用相对导入，并避免包内文件与仓库根目录重名。

最小结构：

```text
my_plugin/
├── __init__.py          # 含 __plugin_meta__（PluginMetadata）
├── README.md            # 商店详情页会尝试展示
└── assets/
    └── icon.png         # 推荐 256×256，商店卡片图标
```

| 项 | 规则 |
| --- | --- |
| 插件 ID | 小写字母开头，仅 `a-z` / `0-9` / `_`，最长 64。建议与包目录名一致；不一致时作者 CLI 只给 warning。安装落点由索引条目或直装时填写的 ID 决定，安装器会将选中的包内容放到 `local/plugins/<id>/`，请确认包内导入在该落点可用 |
| `PLUGIN_ID` | 可在 `__init__.py` 定义，便于与目录名对齐 |
| 最低版本 | 依赖 Pallas-Bot 内核时在 README 注明（如 **4.0.0**） |
| 命令权限与帮助 | 命令型插件按 [cmd_perm](/common/cmd_perm) 声明 `command_permissions` 与帮助菜单；无命令插件无需伪造命令声明 |

## 步骤 2：维护版本与更新日志

1. **版本号**：遵循[语义化版本](https://semver.org/lang/zh-CN/)（如 `0.1.0`）。官方索引仓启用版本快照后，可自动发现已收录仓库符合条件的 annotated tag（签名可选），并静态核对对应 commit 的版本声明与 CHANGELOG；`index.json` 的 `version` 是快照不可用时的回退值。
2. **git tag**：发布时打 `vX.Y.Z`（如 `v0.1.0`），便于按 ref 安装。
3. **`CHANGELOG.md`**：仓库根目录维护，推荐 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)：日常记到 `## [Unreleased]`，发布时按版本归档。
4. **已收录插件**：官方版本快照启用且 tag 与其静态元数据检查通过后，无须为版本展示逐次更新索引；未签名 tag 可通过，但无效签名仍会被拒绝。快照不可用时商店继续显示索引里的 `version`。商店分别展示索引版本与本地安装版本。

本地安装版本优先读取插件根目录 `pyproject.toml` 的 `[project].version`；没有有效声明时读取 `__plugin_meta__.extra['version']` 字面量。没有声明时返回空版本，界面显示提交或未知；不会用索引版本冒充。

控制台 **插件商店 → 详情 → 更新日志** 取值顺序：

1. 仓库根目录 `CHANGELOG.md`（首选）
2. 缺失时，对已装到 `local/plugins/<id>/` 的副本按本地 git 提交标题兜底生成

::: tip
建议维护 `CHANGELOG.md`。缺失时用户只能看到原始提交记录；README 中可写当前版本号（如「当前版本：v0.1.0」），不要依赖徽章组件。
:::

示范仓库：[`Pallas-Plugin-Interact`](https://github.com/TogetsuDo/Pallas-Plugin-Interact)（含 `community-index.entry.json`，发版时同步其 `version`）。

### 作者 CLI 自检画像（L1 / L2）

L1/L2 是主仓作者工具用于自检的 metadata 画像，也可供维护者审核参考，不是社区索引的线上门槛或统一收录条件。收录 Issue 的预检只校验表单格式，不下载、安装或运行插件；维护者仍会人工审核申请与候选索引 PR。

| 档位 | 要点 |
| --- | --- |
| L1（本地自检） | 检查 `description`、`usage`、`command_permissions`、`menu_data` 及其中的命令 ID；目前面向命令型插件 |
| L2（本地加强自检） | L1 + `command_limits` 与权限 ID 对齐；命令推荐 `plugin_sdk` |

当前 `check --profile L1|L2` 对所有插件目录都会检查上述字段，不会识别无命令插件；因此无命令插件自检会因缺少命令 metadata 报缺项。此时画像不适用，交由维护者人工审核；不要把本地报错当成索引自动拒收，也不要为通过自检伪造命令声明。对命令型插件，metadata 声明本身也不证明处理器已接入运行时鉴权；需另行确认 matcher/handler 使用相同命令 ID 并实际执行权限检查。

## 步骤 3：准备图标与索引元数据

商店卡片与插件列表视觉资源优先级（`resolve_catalog_visuals()`）：

1. 已安装插件包内 `assets/`（`/pallas/plugin-assets/<plugin_id>/…`）
2. 商店资源快照缓存（`/pallas/store-assets/…`）
3. 索引 / 官方插件条目中的 `cover`、`icon`、`avatar`（完整 URL）
4. 自动推断远程：`https://raw.githubusercontent.com/<owner>/<repo>/<ref>/assets/icon.png`（Gitee 同理）
5. 作者 GitHub 头像（`author` 或仓库 owner）

**推荐**：仓库放 `assets/icon.png`（可选 `cover.webp`、`avatar.png`），索引只写 `repository`；装到 `local/plugins` 后控制台直接读包内文件。

包内路径规则：[Golden Plugin · 包内视觉资源](/developer/plugin-development/golden-plugin#包内视觉资源assets)。

索引单条示例（追加到 `index.json` 的 `plugins`）：

```json
{
  "id": "my_plugin",
  "name": "我的插件",
  "description": "一句话说明功能。",
  "repository": "https://github.com/you/my_plugin.git",
  "ref": "main",
  "version": "0.1.0",
  "author": "your_github_id",
  "tags": ["工具"],
  "min_pallas_version": "4.0.0"
}
```

手工编辑索引 PR 前更新根级 **`updated_at`**（ISO 日期），便于客户端刷新图标缓存；收录 Issue 工作流会自动写入该字段。

索引条目声明 `min_pallas_version` 后，Bot 的社区 Git 安装和更新（包括自动更新）会在改动本地插件前校验当前版本；低于下限或当前版本 / 非空下限无法解析时拒绝。缺少声明、插件未收录或索引暂不可用时仍可操作，但成功结果会提示兼容性未验证。

## 步骤 4：用作者工具 CLI 自检

在 **Pallas-Bot 仓库根目录**执行。

### 一份清单生成权限、帮助与入站路由

命令型插件可以准备 `commands.json`，每条命令写一次 ID、名称、权限、场景，以及 `exact`（完整命令）或 `prefix`（命令前缀）之一：

```json
[
  {"id":"my_plugin.show","label":"查看状态","permission":"everyone","scene":"私聊","exact":"牛牛状态查询"},
  {"id":"my_plugin.set","label":"修改状态","permission":"staff","scene":"群内","prefix":"牛牛设置状态","usage":"牛牛设置状态 <值>"}
]
```

`permission` 见[权限等级](/common/cmd_perm)，不能省略。`scene` 可填 `群内`、`私聊` 或 `群内或私聊`。`usage` 是帮助中展示的触发方式，`description` 是简短说明，默认分别取触发词和名称。

```bash
uv run pallas plugin community author metadata commands.json
uv run pallas plugin community author metadata commands.json --apply ./my_plugin
```

第一条只预览。第二条静态修改 `__init__.py` 中直接赋值的 `__plugin_meta__ = PluginMetadata(...)`，生成 `command_permissions`、`menu_data` 及 `exact_plaintexts` / `command_prefixes`，缺少 `usage` 时一并补齐。已有同类声明、动态 `extra` 或展开项时不会覆盖，请根据预览手工合并。工具不会导入或执行插件。

也可用 `uv run python tools/community_plugin_author.py ...` 调用兼容入口；该入口转调相同的 Pallas CLI 实现。

**声明不等于鉴权。** 必须让实际 matcher 使用相同 ID 调用 `permission_for_command` 或接入命令 SDK，并在处理器中限制群聊/私聊和实际匹配条件。入站路由用于预筛，菜单或 matcher 也可能贡献前缀。任意邀请文本、正则、被动监听等不自动推断。

### 校验插件目录

```bash
uv run pallas plugin community author check path/to/my_plugin
uv run pallas plugin community author check path/to/my_plugin --profile L2
```

检查 `__init__.py`、ID 规范、推荐 `assets/icon.png` 与 README，并输出画像摘要 JSON。

### 生成索引条目

从插件目录读 `PluginMetadata` 草稿：

```bash
uv run pallas plugin community author index-entry ./my_plugin \
  --repository https://github.com/you/my_plugin.git \
  --ref v0.1.0 --min-pallas-version 4.0.0 \
  --author your_github_id \
  --tags "工具,示例"
```

默认只输出单条 JSON，供核对或手工收录使用。在上述命令后加 `--add-to ../community-plugin-index/index.json`，可运行 L1 自检、校验目标索引、追加条目并更新 `updated_at`。不会覆盖同名 ID，不会提交、推送或自动创建 PR。请确认目标是从索引仓最新 `main` 检出的工作副本，再检查差异。

版本优先读取仓库 `[project].version`，其次是插件的 `extra["version"]` 字面量，也可指定 `--version`。显式版本与本地声明或版本号形式的 `--ref` 不一致时会报错。未指定 `--ref` 时仍跟踪 `main`；展示版本不会自动固定安装代码，工具也不联网验证 tag 是否存在。

无本地目录时也可只按仓库生成：

```bash
uv run pallas plugin community author index-entry \
  --repository https://github.com/you/my_plugin.git \
  --id my_plugin \
  --name "我的插件" \
  --description "简介"
```

无本地目录时只能生成草稿。未使用 `--add-to` 时，请把 stdout 中的 JSON 手动追加到 community-plugin-index 的 `index.json`。

### README 插件列表（索引仓 CI 自动）

**不用手改 README 表格。** 索引合并到 `main` 后，CI 运行 `tools/sync_readme.py`，更新 `<!-- PLUGIN_LIST_START -->` … `<!-- PLUGIN_LIST_END -->`。

本地预览（在 community-plugin-index 仓库根目录）：

```bash
python tools/sync_readme.py --write
python tools/sync_readme.py --check
```

### 校验 index.json

```bash
uv run pallas plugin community author validate-index
# 或指定路径
uv run pallas plugin community author validate-index /path/to/index.json
```

不指定路径时默认校验主仓的 `config/community_plugin_index.json`。索引仓另有 `python tools/validate_index.py`（与 CI 一致）。

## 步骤 5：申请收录

通过[收录申请表](https://github.com/PallasBot/community-plugin-index/issues/new?template=community-plugin-intake.yml)提交插件信息。自动预检只检查表单格式，不下载、安装或运行插件，也不会自动批准。维护者人工审核申请后，若索引仓已启用收录工作流，则手动触发工作流并完成审批，由工作流生成草稿 PR；维护者复核并合并后才正式收录。若工作流未启用或不可用，也可按索引仓要求手工提交 PR。

申请前对照：

- [ ] 公开 GitHub 仓库，HTTPS clone 可访问；其他来源可通过 Git 直装或自建索引
- [ ] 插件 ID 全局唯一，符合命名规范
- [ ] 直接用仓库根目录执行 `check`，确认能定位唯一的 NoneBot 插件包；命令型插件可按 L1/L2 自检，无命令插件会因当前 CLI 未豁免命令字段而报缺项，交由维护者人工审核
- [ ] `assets/icon.png` 或索引中提供 `icon`
- [ ] `description` 一句说清功能；`min_pallas_version` 如实填写
- [ ] 建议维护 `CHANGELOG.md`（Keep a Changelog），发布打 `vX.Y.Z` tag，条目可填 `version`

人工填写索引 PR 时还须更新 `index.json` 的 `updated_at`。合并后 CI 同步 README 插件列表；Bot 拉远程 `index.json` 即可在商店展示。

## 步骤 6：发版后同步索引

插件**已经收录**后，官方索引仓启用版本快照时，索引工作流会动态发现符合条件的 annotated `vX.Y.Z` tag（签名可选），并静态核对 tag 对应 commit 的版本声明与 CHANGELOG。通过检查的版本进入 schema v2 快照。Pallas 仅在使用默认官方索引、快照通过校验、插件 ID 与 GitHub 仓库身份匹配且快照版本不低于有效索引版本时，用快照版本覆盖商店 `index_version`；schema v2 不含签名状态，Bot 不据此推断 tag 是否签名，也不独立验证安装目录或安装 tag。快照版本只用于展示，不会固定安装 `ref` 到 tag，也不保证安装目录中的代码对应该 tag。

快照尚不可用、插件未被发现或使用私有索引时，商店仍以索引条目的 `version` 为回退展示值。以下手工同步步骤保留作回退方式：

1. 在插件仓完成发版：`CHANGELOG.md` 归档、`vX.Y.Z` tag、（若有）`community-index.entry.json` 的 `version` 一并改掉。
2. Fork / 检出 [community-plugin-index](https://github.com/PallasBot/community-plugin-index)，找到 `index.json` → `plugins` 里 **同 `id` 的那一条**。
3. 至少更新：
   - `version` → 与本次 tag 一致（不要带 `v` 前缀，如 `0.1.3`）
   - 根级 `updated_at` → 当天 ISO 日期或时间
   - 若说明、图标、`min_pallas_version`、`ref` 等有变，一并改
4. 本地校验：`python tools/validate_index.py`（或主仓 `uv run pallas plugin community author validate-index path/to/index.json`）。
5. 向索引仓提 PR，标题建议：`chore(index): <id> 升至 vX.Y.Z`。

::: tip
`ref` 若指向 `main`，用户重装会拉到最新代码；**`index_version` 是官方快照版本或回退的索引 `version`，`installed_version` 以安装目录中的声明为准**。展示版本不等于安装代码版本。不要新增第二条同 `id` 条目，只改已有那条。
:::

若需要手工维护索引回退版本，可在本仓放一份与索引对齐的 `community-index.entry.json`（见示范仓），发版时先改它，再复制字段到索引 PR，减少漏改。

### 可选接入方式：发布后自动创建索引 PR

这是可选的索引版本同步 PR 流程，不是版本快照机制，也不是官方 PyPI 发版通道；官方快照可用后，符合条件的版本展示不依赖此 PR。目前只有 `TogetsuDo/Pallas-Plugin-Memes` 完成该 PR 集成，并非全部 9 个仓库均已接入。默认关闭；要使用时，插件仓与索引仓都须各自部署工作流并配置所需 token、变量和 environment，本说明不代为启用或配置。

启用步骤：

1. 在插件仓与索引仓分别部署并配置各自的工作流。
2. 在索引仓创建 `community-index-release` environment，仅允许 `main` 分支部署；将 `INDEX_PR_TOKEN` 配置为 environment secret。该凭据仅需索引仓 `Contents: read/write` 与 `Pull requests: read/write` 权限，不可使用默认 `GITHUB_TOKEN` 替代。
3. 在每个采用该接入方式的插件仓配置 `COMMUNITY_INDEX_DISPATCH_TOKEN`，其 fine-grained PAT 仅授予目标索引仓 `Actions: write` 权限。当前 workflow 直接使用 secret，不负责签发或刷新 GitHub App 安装 token；若使用 App，须另行实现即时签发/刷新，本试点不包含该能力，不要将短期 App token 长期存为 secret。
4. 在两仓分别设置 `COMMUNITY_INDEX_SYNC_ENABLED=true`。

触发 tag、插件元数据版本与 CHANGELOG 版本须一致，格式为正式 `vX.Y.Z`。此流程只更新索引版本并创建 PR；CI 通过后仍须人工审核并合并，不会自动合并。条目的 `ref=main` 仍指向主分支，不会因发布自动固定到 tag。失败时可能留下自动 PR 分支，可重试，不会强推覆盖；未启用或未接入时继续按上文手工同步。

## 成功信号

- `pallas plugin community author check`（及可选 L2）通过。
- 索引 PR 合并后，商店能看到该插件；官方快照可用时 `index_version` 显示匹配的 tag 版本，否则显示索引 `version`。

## 私有 / 公会索引

站点可在 `config/pallas.toml` 用自建索引，不必进公共策展仓：

```toml
[env]
COMMUNITY_PLUGIN_INDEX_URL = "https://example.com/my-guild-index.json"
```

或落盘 `data/pallas_config/community_plugin_index.json` 覆盖远程。

## 接下来做什么

| 项 | 位置 |
| --- | --- |
| 商店使用 | [community-plugin-store.md](community-plugin-store.md) |
| 站点 `local/plugins` | [站点定制](/maintainer/deploy/upgrade) |
| 索引加载 | `src/console/webui/community_plugin_index.py` |
| Git 安装 | `src/console/webui/community_plugin_install.py` |
| 作者工具 | `pallas/console/cli/commands/community_plugin_author_cmd.py`（旧入口 `tools/community_plugin_author.py`） |

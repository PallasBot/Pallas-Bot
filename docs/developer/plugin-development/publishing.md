# 发布

本页对照三条分发路径：官方 PyPI、社区生态、站点本地。归属层见 [Core 与扩展](/developer/architecture/core-vs-extensions)。

站点私有插件放在 `local/plugins/` 即可，不必走 PyPI。准备公开发布时再选官方或社区路径。

## 路径矩阵

| 路径 | 归属 | 交付物 | 细节 |
| --- | --- | --- | --- |
| 官方插件 PyPI | Official | wheel、Git tag、README、semver | [extension-pypi-publish](../extension-pypi-publish.md) |
| 社区生态分发 | Community | README、metadata、图标、索引/Git | [community-plugin-author](../../guide/community-plugin-author.md) |
| 站点本地投放 | `local/plugins/` | 可维护目录 + 最小 README/metadata | 本页「本地」节 |

Core 不按独立插件发行，随主仓版本。

## 官方插件

| MUST | 检查 |
| --- | --- |
| 包名 / 仓名 / 版本一致 | `pyproject.toml` ↔ tag ↔ README 徽章 |
| 可独立安装升级 | PyPI 或文档化依赖入口 |
| 治理完备 | metadata、`activation_policy`、权限 |
| 发布链路可用 | 按 extension-pypi-publish 执行 |

## 社区插件

以下是作者自检与维护者审核的关注项，不代表线上 Issue 预检会下载或检查插件源码。

| 关注项 | 说明 |
| --- | --- |
| README | 建议说明用途、安装、依赖和最低 Pallas 版本 |
| metadata | 提供索引及运行时需要的基础信息；命令权限与帮助声明适用于命令型插件 |
| 结构 | 插件 ID 符合格式，并能定位唯一插件包；图标建议提供。包目录名与 `PLUGIN_ID` 不一致时作者 CLI 只给 warning；安装器按索引 ID 或直装时填写的 ID 安装到 `local/plugins/<id>/`，应确认包内导入在该落点可用 |
| API | 社区插件按项目 API 边界使用 `pallas.api.*` |

分发方式：索引收录、Git 直装、或拷入本地插件目录。

作者 CLI 的 L1/L2 是本地 metadata 自检画像，不是线上索引门槛。当前 L1 对所有插件都检查 `command_permissions`、`menu_data` 等命令字段；无命令插件运行该自检时会报缺项，当前没有 CLI 豁免，应由维护者人工审核判断。对命令型插件，声明权限与帮助 metadata 也不证明处理器已接入运行时鉴权。

Git 直装支持两种仓库结构：根目录即插件包（含 `__init__.py`），或插件包位于子目录（`pyproject.toml` 的 `[tool.nonebot] plugins` 声明，如 PyPI 分发仓库）；后者安装时自动提升到 `local/plugins/<id>/` 根目录。

## 本地插件

| MUST | MUST NOT |
| --- | --- |
| 目录清晰、最小 README | 依赖 `pallas.core.*` 作为长期稳定面 |
| 基本 metadata | 以「本机能跑」替代可维护结构 |

## 通用发布前检查

- [ ] README：用途、安装、依赖、版本范围
- [ ] metadata 接入现行治理
- [ ] ID / 目录 / 图标清楚
- [ ] 最小测试存在

官方额外：版本、tag、徽章、PyPI。  
社区额外：索引字段、Git 可达、商店展示文案。  
本地额外：确认无需公共发行、保留未来迁移空间。

## 后续阅读

- [Core 与扩展](/developer/architecture/core-vs-extensions)
- [仓库结构](/developer/reference/repo-layout)
- [社区插件作者指南](/guide/community-plugin-author)

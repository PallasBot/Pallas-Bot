# 社区插件商店

> **目标**：浏览策展索引并安装第三方插件到 `local/plugins/<id>/`  
> **完成之后**：社区插件出现在插件列表，重启后生效

日常总装法见 [安装插件 · 社区和本地插件](install-plugins.md#社区和本地插件)。与 **官方插件**（pip）并存；**同名时 `local/plugins` 优先**。

## 开始前准备

- **可登录的网页控制台**：进入 **插件商店**，将「商店类型」切换为「社区插件」。
- **可执行 `git` 的运行环境**：WebUI 安装社区插件时使用 Git。
- **`extra_plugin_dirs`**（推荐）：在 `pallas.toml` 的 `[bootstrap]` 写明 `["local/plugins"]`。

## WebUI 安装（推荐）

1. 打开网页控制台 → **插件商店** → 商店类型「社区插件」
2. 选条目 → **安装**（或 **安装并重启**）
3. 重启 Bot 后，在 **插件列表** 确认已加载

下图为模拟插件条目，用于展示安装及更新入口。

![插件商店 · 社区插件列表](/assets/plugin-store.png)

**不走索引**：点右上角 **Git 安装**，填插件 ID 与仓库地址即可。安装路径：`local/plugins/<插件 ID>/`。

支持仓库根包、直接子包和 `src/<包名>/` 布局。安装器需要能确定唯一插件包；若存在多个候选，请作者在 `pyproject.toml` 中声明目标插件。仅安装受信任的仓库，安装前确认分支或 tag，更新前另行备份本地改动。

建议在 `pallas.toml` 写明：

```toml
[bootstrap]
extra_plugin_dirs = ["local/plugins"]
```

## 卡片详情

点商店卡片可看：

- **README**：仓库根目录 `README.md`
- **更新日志**：优先 `CHANGELOG.md`；没有则按 git 提交标题兜底

`index_version` 是展示版本：仅使用默认官方索引时，Bot 才读取 results 分支的 schema v2 快照，并在插件 ID 与 GitHub 仓库身份匹配、快照版本不低于有效索引版本时用快照版本覆盖索引条目版本。索引工作流动态发现符合条件的 annotated `vX.Y.Z` tag（签名可选），并静态核对对应 commit 的版本声明与 CHANGELOG；快照不含签名状态，Bot 不据此推断 tag 是否签名，也不验证已安装代码。刷新失败时沿用此前同来源的有效快照；没有可用快照或仓库不匹配时保留索引版本。此展示不改变安装仓库、`ref` 或 Git 更新判定，也不保证安装目录中的代码对应快照 tag；`installed_version` 来自本地插件声明，`latest_ref` 仍是 Git commit。

官方与社区卡片详情形态相同（模拟 README，以官方插件 MAA 为例）：

![插件商店 · 卡片详情（README）](/assets/plugin-store-detail.png)

作者约定见 [写社区插件并上架](community-plugin-author.md)。

## 手动投放

把插件目录放到 `local/plugins/<名>/`，配好 `extra_plugin_dirs`（或靠自动检测），重启 Bot。  
适合：不能访问 git，或不在公共索引里。

## 收录第三方插件

通过[社区插件收录申请表](https://github.com/PallasBot/community-plugin-index/issues/new?template=community-plugin-intake.yml)提交信息即可，作者无需自行修改 `index.json` 或提交索引 PR。Issue 自动预检只检查表单格式，不下载或运行插件；维护者人工审核后，若索引仓已启用收录工作流，则手动触发并审批工作流以生成索引草稿 PR，再由维护者复核并合并。工作流未启用或不可用时可由维护者按索引仓要求手工提 PR 回退。索引只存元数据，不托管源码；未收录仍可用 **Git 安装** 或手工目录。

官方索引仓启用版本快照后，已收录插件更新版本只需在插件仓推送 `main` 与 `vX.Y.Z` tag，无需创建索引 PR；索引工作流动态发现符合条件的 annotated tag（签名可选），并静态核对版本元数据。Bot 读取 schema v2 快照，仅用其版本更新商店展示值，不验证已安装代码。快照不可用时沿用有效缓存；损坏的本地缓存视为未命中，并允许后台刷新，不影响展示索引条目的 `version`。仍可按[作者指南](community-plugin-author.md#步骤-6发版后同步索引)手工更新回退版本。

## 成功信号

- 插件出现在 `local/plugins/<id>/`。
- 重启后 **插件列表** 显示已加载；群里 **牛牛帮助** 出现对应命令（若该插件提供命令）。

## 接下来做什么

- 作者自检与上架见 [写社区插件并上架](community-plugin-author.md)
- 官方 / 社区总入口见 [安装插件](install-plugins.md)

::: details 说明：索引来源
| 优先级 | 来源 |
| --- | --- |
| 高 | 环境变量 `COMMUNITY_PLUGIN_INDEX_URL` |
| | 默认远程：`https://raw.githubusercontent.com/PallasBot/community-plugin-index/main/index.json` |
| | `data/pallas_config/community_plugin_index.json` |
| 低 | `config/community_plugin_index.json`（主仓内置，通常为空） |

远程拉失败会回退本地文件。私有索引可在 `[env]` 设 `COMMUNITY_PLUGIN_INDEX_URL`。
:::

::: details 说明：与官方插件的关系
| 类型 | 安装方式 | 优先级 |
| --- | --- | --- |
| 社区 / 站点 | `local/plugins/` | 最高 |
| 官方 pip | 商店 / `pallas ext install` | 中 |
| 仓库内副本 | 默认 `auto`：pip 未装时用副本 | 低 |

见 [安装插件](install-plugins.md)。
:::

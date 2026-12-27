# CLI 参考

维护者在 **Pallas-Bot 仓库根**用的命令行入口：`uv run pallas <子命令>`（无子命令时默认启动单进程 Bot）。

| 场景 | 入口 |
| --- | --- |
| 拉代码、同步依赖、启停、升级 Bot / WebUI | CLI |
| 官方插件装 / 卸 / 更新、运行中配置 | [网页控制台](/guide/web-console) |

完整子命令：`uv run pallas --help`。

## 升级与维护

### 版本对齐（3.x → V4 或日常升级）

```bash
uv run pallas maintenance run \
  --update-bot \
  --update-webui \
  --dev
```

等价分步：

```bash
uv run pallas update bot
uv run pallas update webui
uv run pallas sync --dev
uv run pallas restart
```

只想手动试用 WebUI 开发版时，运行 `uv run pallas update webui --channel dev`，选择与当前 Bot 兼容的最新开发构建。默认 `pallas update webui`（或显式 `--channel stable`）仍安装正式版，可用于切回；自动更新不会选择开发版。此命令只替换 WebUI 静态资源，无需启动或重启 Bot。

升级完成后，若要补装或更新官方插件，登录控制台 **插件商店** 操作（不必为插件专门记 CLI）。

### 依赖同步

```bash
uv run pallas sync              # 包装 uv sync（redis 已在主依赖）
```

### 启停

默认形态是 **unified**（单进程）。配置本机 Embedding（`local`）且已安装 `embedding-local` 时，启停会自动带上 **embed 辅进程**，无需单独启动。

```bash
uv run pallas status               # Bot + embed 辅进程折叠展示
uv run pallas logs                 # 默认日志路径与尾部
uv run pallas logs -f              # 实时跟随主日志（终端染色；Ctrl+C 退出）
uv run pallas logs -f --all        # 实时跟随主日志 + work/embed 辅进程等全部目标
uv run pallas restart
uv run pallas stop
uv run pallas run unified          # 推荐默认
```

#### 前台、后台与守护服务

- `uv run pallas`、`uv run pallas run unified` 和 `uv run pallas restart` 默认在前台运行，关闭终端或按 Ctrl+C 会停止本次进程。
- 使用 `uv run pallas -d`、`uv run pallas run unified -d` 或 `uv run pallas restart -d`（也可写 `--detach`）可转入后台。它会脱离终端并创建新会话，但不会脱离调用方的 systemd cgroup、登录会话 scope 或容器：父服务停止、会话清理或容器重启时，Bot 及辅进程仍会一起终止。`-d` 只适合临时后台运行，不提供崩溃拉起、探活重启或开机自启。
- 长期运行请使用 `uv run pallas daemon` 并交给系统守护服务，配置见 [标准生产部署](/maintainer/deploy/deployment)；由 systemd 服务托管时，使用 `systemctl restart pallas-bot`，不要再执行 `pallas restart -d`，否则新进程不属于该服务，后续 `systemctl stop` 也无法统一管理。

## 官方插件（CLI 备选）

日常装卸更新用 **WebUI 插件商店**。CLI 仅在无 UI、脚本化或排障时使用：

```bash
uv run pallas ext list
uv run pallas ext install pallas-plugin-duel --restart
uv run pallas ext update pallas-plugin-duel --restart
uv run pallas ext uninstall pallas-plugin-duel --restart
```

社区插件（git 索引）仍可用 CLI：

```bash
uv run pallas plugin install <id>
uv run pallas plugin list
```

## AI Runtime

```bash
uv run pallas ai path
uv run pallas ai setup                 # 媒体 sidecar 基础安装（不装 torch）
uv run pallas ai setup --check-only
uv run pallas ai setup --remote-only
uv run pallas ai setup --with-media    # 唱歌/TTS（装 torch CPU）
uv run pallas ai setup --with-media --gpu
```

详见 [AI Runtime 安装](/maintainer/install/ai-runtime)。普通 LLM 聊天在 WebUI「AI 工作区 → AI 配置 → 模型与提供方」配置 Provider，不依赖本命令。

## 体检

```bash
uv run pallas doctor
```

## 什么时候用 CLI vs WebUI

| 场景 | 优先 |
| --- | --- |
| 初次 clone、SSH 升级 Bot / WebUI | CLI |
| `maintenance run` 拉齐本体与 dist | CLI |
| 装 / 卸 / **更新**官方插件 | **WebUI 插件商店**；无 UI / 脚本化时 `pallas ext update` |
| 改插件配置、命令权限、治理 | **WebUI** |
| 看运行态、账号连接 | **WebUI** |
| 无 `uv`、无 SSH，只有浏览器 | **WebUI** |
| 批量脚本、CI、Docker 构建期 | CLI |

## 缺口与现状

| 缺口 | 现状 | 说明 |
| --- | --- | --- |
| 官方插件更新 | `pallas ext update` / 商店「更新」 | CLI 与商店均可 |
| AI 仓 git 对齐 | `pallas ai setup` | 升级时 AI 仓手动 `git pull` 或待 `pallas update ai` |
| `.env` 迁移 | 独立脚本 | 待 `pallas config migrate` |
| 全栈一键升级 | `maintenance` + 控制台 | Bot 侧 CLI，插件侧 WebUI / `ext update` |

维护者清单：[升级](/maintainer/deploy/upgrade)、[V4 迁移指南](/guide/4.0-migration)。

## 相关阅读

- [安装官方插件](/maintainer/install/official-extensions)
- [网页控制台](/guide/web-console)
- [运维入口](/maintainer/quickstart)

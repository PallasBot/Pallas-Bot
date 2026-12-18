# WebUI 前端开发

控制台 UI 由独立仓库 **[Pallas-Bot-WebUI](https://github.com/PallasBot/Pallas-Bot-WebUI)** 构建，产物由主仓 `pb_webui` 挂载，基址 **`/pallas/`**。本页覆盖本地联调、构建挂载、OpenAPI 契约、发布兼容基线与窄屏约定。运行日志落盘与导出见 [维护者 · 日志](/maintainer/operate/logs)。

后端 API 见 [WebUI API](/common/webui/api/)；插件配置热重载见 [WebUI 配置与热重载](/common/webui)。普通 LLM 聊天走 Bot Provider（侧栏 **AI 配置**），与媒体 / RWKV 用的 Pallas-Bot-AI 分开。

## 先做联调

```bash
# 终端 1：主仓 Bot
cd Pallas-Bot
uv run pallas

# 终端 2：WebUI 开发服务器（React，仓库根）
cd Pallas-Bot-WebUI
npm install
npm run dev    # 默认 http://127.0.0.1:5173/pallas/
```

`npm run dev` 将 `/pallas/api` 等代理到 Bot；端口非 8088 时：

```bash
VITE_PROXY_TARGET=http://127.0.0.1:<port> npm run dev
```

## 构建与挂载

默认生产栈为 **React**（`pallas_webui_frontend=react`），静态目录 **`data/pb_webui/public-react/`**。历史 Vue 见 WebUI 分支 `archive/vue`。

```bash
cd Pallas-Bot-WebUI
npm install
npm run build   # → dist/；写入 console-version.json
```

WebUI 仓库 Release 提供 **`dist.zip`**（zip 根为构建产物内容）；Bot 启动时会将其解压到 **`data/pb_webui/public-react/`**。Bot Release 附带的 `dist.zip` 另以 `public-react/` 作为 zip 根，可直接解压到 `data/pb_webui/`。

WebUI 每个发布版本还包含根目录的 `release-manifest.json`，其中 `requires.bot.min_commit` 是该版本要求的最低 Bot commit（完整 40 位 SHA）。发布校验会确认该 commit 已进入 Bot `main`；Bot 发布时只会捆绑通过该兼容校验的 WebUI tag。

本地手动部署：将构建产物放入 `data/pb_webui/public-react/`，或将 WebUI 仓库 Release 的 `dist.zip` 解压到 `data/pb_webui/public-react/`。

```bash
./tools/build_webui_dist.sh /path/to/Pallas-Bot-WebUI dist.zip
unzip -d data/pb_webui dist.zip
```

上面的脚本会生成以 `public-react/` 为根的 Bot 部署包；WebUI 仓库 Release 的 zip 根为构建产物内容，应解压到 `data/pb_webui/public-react/`。

自动更新默认从 **`PallasBot/Pallas-Bot-WebUI`** Release 下载 `dist.zip`（配置项 `pallas_webui_dist_zip_repo`）。如需固定兼容版本或使用自建源，可覆盖该配置。

### 使用 dev 构建（手动）

`Pallas-Bot-WebUI` 推送到 `dev` 时，CI 会上传名为 `webui-dev` 的 Actions artifact（内容为 `dist/`，含 `console-version.json` 与 `release-manifest.json`）。自动更新只读取正式 Release，不会安装该构建；Bot 在 `dev` 分支时默认仍使用最新兼容的正式 WebUI。

需要验证前端 `dev` 改动时，可在仓库根目录手动下载并覆盖：

```bash
# 取最近一次 dev 分支的 CI run id
gh run list --repo PallasBot/Pallas-Bot-WebUI --workflow ci.yml --branch dev --limit 1

# 下载 artifact（需要已登录 GitHub CLI）
gh run download <run-id> --repo PallasBot/Pallas-Bot-WebUI --name webui-dev --dir /tmp/webui-dev

# 备份当前产物后覆盖
cp -a data/pb_webui/public-react "data/pb_webui/public-react.backup-$(date +%Y%m%d-%H%M%S)"
mkdir -p data/pb_webui/public-react
cp -a /tmp/webui-dev/. data/pb_webui/public-react/
```

刷新浏览器（必要时强制刷新）生效。开发构建不保证与任意 Bot 提交兼容，建议配合最新 `dev` Bot；artifact 有保留期限，过期后需等待新的 `dev` 推送。出现接口不匹配、白屏或布局异常时，恢复备份目录，或执行 `uv run pallas update webui` 重新安装当前 Bot 兼容的正式版。

## OpenAPI 契约

控制台后端可在线提供：

```text
/pallas/api/openapi.json
```

离线 schema 与 WebUI 生成类型（推荐一条命令）：

```bash
cd Pallas-Bot
bash tools/run_console_openapi.sh sync
# 写出 openspec/pallas-console-v1.json
# 同级存在 Pallas-Bot-WebUI 且已 npm ci 时，一并 gen 类型
```

契约工具使用 `tools/console-openapi/uv.lock` 和独立 `.venv`，不修改 Bot 的 `.venv` 或根目录 `uv.lock`。首次调用会初始化该环境，后续复用锁定环境；离线且缓存缺包时会直接失败。更新 FastAPI、Pydantic、Starlette 或项目依赖后，运行 `uv lock --project tools/console-openapi` 并提交该目录下更新的锁文件。

仅导出 / 仅校验：

```bash
bash tools/run_console_openapi.sh export
bash tools/run_console_openapi.sh check

cd ../Pallas-Bot-WebUI
npm run sync:console-openapi-types   # 或 gen / check
npm run check:console-openapi-types
```

- Bot pre-commit：每次 commit 跑 `sync-console-openapi`（openspec 有实质变更时改写并要求重新 stage）
- WebUI pre-commit：从同级 Bot `openspec` gen 类型（有改动则 exit 1 以便 stage）
- 路径：`PALLAS_WEBUI_ROOT` / `PALLAS_BOT_ROOT`；默认互为同级目录
- CI：Bot drift check；WebUI 对照主仓 `main` 的 openspec 校验已提交类型

合并顺序：先合 Bot（含 openspec）→ 再合 WebUI（含生成类型）。

### DynamicConfigPanel（插件 config 元数据）

插件 `config.py` 的 Pydantic 字段可通过 `Field(..., json_schema_extra={...})` 驱动 WebUI 表单：

| 键 | 作用 |
| --- | --- |
| `ui_group` | 分组标题（DynamicConfigPanel 折叠卡片） |
| `ui_order` | 组内排序，越小越靠前 |
| `ui_hidden` | 进阶项，默认折叠在「高级」组 |
| `secret` | 字符串打码 + 眼睛切换 |
| `multiline` | 多行 textarea |
| `ui_widget` / `ui_gateway` | 非默认控件；`provider_gateway` 渲染主备 Provider 线路面板（用 `ui_provider_gateway()` 生成） |

未在 schema 声明但写入 `webui.json` 的键会在面板底部「未声明的环境键」列出；需改 Raw TOML 模式编辑。主备线路细节见 [DynamicConfigPanel](plugin-development/dynamic-config-panel.md#provider-主备线路-provider-gateway)。

## 代码约定

| 项 | 约定 |
| --- | --- |
| 技术栈 | React 18、TypeScript、Vite、react-router-dom、TanStack Query、shadcn/ui |
| 主要目录 | `src/pages/` 页面、`src/styles/` 全局与控制台样式 |
| 样式 | 优先复用 `src/styles/console/` 与既有 utility；页面特有样式带根类名前缀 |
| 控件 | 优先 `src/components/ui/`（shadcn） |
| 函数命名 | 非必要不以 `_` 开头；注释保持精简 |

仓库根 [AGENTS.md](https://github.com/PallasBot/Pallas-Bot-WebUI/blob/main/AGENTS.md) 与主仓 AGENTS.md 中 WebUI 章节保持一致。

## 窄屏体验（必做）

大量用户在手机或窄窗口使用控制台。**新增或改动标题栏、表格、批量操作、侧栏按钮时，必须在 ≤560px 下可用。**

自检断点：`src/styles/console/app.css`（或等价全局样式）中 `@media (max-width: 560px)`。

| 场景 | 做法 |
| --- | --- |
| 面板标题 +「添加到侧栏」 | 宽屏标题与操作同排；窄屏标题与 `+` 同一行，批量/危险按钮次行 |
| 实例/协议双行标题 | 沿用 `inst-db-panel__*` / PageChrome 布局 |
| 多列表格 | 列多或长路径时窄屏优先卡片列表 |
| 全局按钮全宽规则 | 勿误伤标题栏内按钮 |

参考页面：`FriendsGroupsPage.tsx`、`DatabaseBackupsPage.tsx`、`InstancesPage.tsx`、`ProtocolPage.tsx`。

提交前用 DevTools 响应式模式或真机预览 **≤560px** 宽度，勿只验桌面宽屏。

## 与主仓协作

| 改动类型 | 仓库 |
| --- | --- |
| 新页面、样式、前端交互 | Pallas-Bot-WebUI |
| 新 API、权限、配置落盘 | Pallas-Bot（`pb_webui` / `pallas/console/webui`） |

PR 仍建议**单一主题**：前后端分拆为两个 PR 时，在描述中互相链接。

## 插件包内视觉资源

插件列表、商店本地插件与帮助图共用后端 `resolve_catalog_visuals()`。在 `local/plugins/<id>/` 或 `packages/<id>/` 放置 `assets/cover.png`、`assets/icon.png` 等（完整候选见 [Golden Plugin · 包内视觉资源](/developer/plugin-development/golden-plugin#包内视觉资源-assets)）后：

- API 字段 `cover` / `icon` / `avatar` 按 **包内 → 商店缓存 → 远程** 合并后返回 `/pallas/plugin-assets/…` 或 `/pallas/store-assets/…`
- 前端 `resolvePluginIconForRow()` **优先**使用上述 API 字段，再回退商店远程 URL 或品牌 mascot
- bundled README 中相对路径 `assets/…` 会改写为同前缀 URL（`normalizeBundledReadmeMarkdown`）
- 插件列表及商店视觉资源可附加 `pb_thumb=128` 或 `pb_thumb=384`，获取等比且不放大的 PNG 缩略图；无参数、其他尺寸、SVG/GIF/动画或不可生成时保留原图。README 仍使用无参数原 URL。缩略图缓存独立存于 `data/pb_webui/asset-thumbnails/`，最多 256 项、48 MiB，源文件更新后失效；磁盘不可写时仍可直接返回生成的小图。

## 提交

```bash
npm run build   # 提交前确保通过
```

Commit 推荐：`feat(webui): 中文说明` / `fix(webui): …`

## 后续阅读

- [贡献与提交流程](workflow.md)
- [WebUI 插件配置（后端）](/common/webui)
- [WebUI API](/common/webui/api/)
- [本地开发环境](environment.md)

## 部署级外观偏好

所有显式外观设置（包括表格每页数量和 Git 历史条数）通过已鉴权的控制台 API
`GET/PATCH /preferences/ui` 保存至 Bot 数据目录下的 `pb_webui/ui-preferences`。未初始化 GET 返回默认值、
`initialized=false`、`revision=null`，不会新建设置文件。客户端写入必须提交当前 revision，首次写入传 null；
版本不一致返回 HTTP 409，应重新读取后提示用户处理冲突，不能静默覆盖；客户端只自动重试未冲突字段，冲突项保留服务端值并提示用户重新调整。

强调色字段 `accentPreset` 支持内置色和 `custom`，`customAccent` 只接受六位十六进制颜色
（`#RRGGBB`），统一大写，默认 `#A78BFA`。历史偏好文件缺少该字段时，读取使用默认值而不触发写入。
背景主题遮罩 `wallpaper.scrim` 支持 0–100，默认 80；背景模糊 0–48px、玻璃模糊 0–60px、圆角 0–24px、卡片不透明度 0–1、阴影强度 0–2.5，原默认值保持不变。
新版客户端明确切换强调色时应同时提交这两个字段；旧客户端未提交 `customAccent` 时不会覆盖已保存的
自定义强调色，其他设置照常合并。预览只在客户端进行，保存仍须符合 revision 校验。

字体偏好 `fontMode` 支持 `misans`（默认）、`system`、`custom`；`customFontFamily` 为单一本机字体名称（最多 80 字符），不保存字体文件、外部地址或 CSS。
客户端应同时提交字体模式与名称；各客户端自行检测字体，缺失时使用系统后备字体。历史设置缺字段时读取默认值，不改写原记录。

自定义背景仅存私有文件，不能使用远程地址或嵌入配置。上传 `POST /preferences/wallpaper` 为 multipart
（`file` 和 `revision`，初始 revision 用空字符串）；文件上限 20 MiB，像素上限 1600 万，支持
PNG/JPEG/WebP/AVIF/BMP/GIF 的静态首帧，实际解码后重新编码为 WebP。反向代理的请求体上限需略大于
20 MiB，以容纳 multipart 开销。上传选择自定义背景并将预设设为 none；PATCH 明确选择任何预设都会清除
自定义图。DELETE 同一路径传 JSON revision，仅删除图像；GET `/preferences/wallpaper/image?revision=图片版本`
需要认证且不允许客户端缓存。上述路径均相对于控制台 API 前缀；设置响应均返回完整当前快照。

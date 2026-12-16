# 互通组 API

按能力划分的跨群共享范围：一个互通组包含若干 QQ 群，并可分别开启共享能力。当前已接线能力为「接话语料」（`corpus`）、「黑话」（`jargon`）与「群记忆」（`memory`）。

实现：`packages/pb_webui/sharing_groups_api.py`、`pallas/product/sharing_groups.py`。数据保存在 `data/pallas_config/sharing_groups.json`，写入使用跨进程文件锁和原子替换；读取异常时按未配置处理，仅保留本群范围。

基址与鉴权同 [WebUI API 契约](/common/webui/api/)。写操作需写 token（`X-Pallas-Token` 或会话写权限）。下表路径相对 `/pallas/api`。

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/sharing-groups` | | 列表、计数及可用能力定义 |
| GET | `/sharing-groups/resolve` | | Query：`group_id`（必填）、`capability`（默认 `corpus`）。返回本群与直接所属、已启用且开启该能力的互通组成员并集；不沿其他成员继续扩展（非传递） |
| GET | `/sharing-groups/{group_id}` | | 单个互通组详情 |
| POST | `/sharing-groups` | 是 | Body：`name`、`color`（`#RRGGBB`）、`note`、`enabled`、`member_group_ids`、`capabilities` |
| PUT | `/sharing-groups/{group_id}` | 是 | Body 同上，另需当前 `revision`；版本冲突返回 `409` |
| DELETE | `/sharing-groups/{group_id}` | 是 | Query：`revision`（必填）；版本冲突返回 `409` |

约定：

- `member_group_ids` 为正整数 QQ 群号，不能重复；返回时按升序排列。
- `capabilities` 只接受已注册能力键（当前为 `corpus`、`jargon`、`memory`），缺省为关闭。
- 同一互通组可被多个功能复用；解析只看当前群是否**直接**属于该组，不因其他成员属于另一组而扩大范围。
- 组停用或能力关闭只停止共享读取，不影响原有群内数据；本 API 不复制或迁移语料。
- 接话语料是否使用互通组由 repeater 插件配置 `corpus_share_mode` 决定（`global` 默认，`sharing_groups` 互通模式）。
- 群记忆在互通组开启 `memory` 能力后，群聊检索会合并当前群与直接互通组的同 Bot 群级记忆（`visibility=group`）；默认不开启，不影响原有单群隔离。

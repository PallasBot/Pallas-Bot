"""复读表单的展示与写入约束；不改变旧部署的启动配置。"""

from typing import Any

from .field_labels import webui_field_label

PROBABILITIES = {
    "split_probability",
    "speak_continuously_probability",
    "speak_poke_probability",
    "reaction_probability",
    "sticker_followup_rate",
}
MINIMUMS = {
    "repeat_threshold": 2,
    "cross_group_threshold": 1,
    "speak_threshold": 1,
    "duplicate_reply": 0,
    "speak_continuously_max_len": 1,
    "save_count_threshold": 1,
    "save_time_threshold": 1,
    "save_reserved_size": 0,
    "topics_size": 1,
    "topics_importance": 0,
}
DEPENDENCIES = {
    "learn_concurrency": "repeater_learn_enabled",
    "learn_queue_max_size": "repeater_learn_enabled",
    "topics_size": "repeater_answer_enabled",
    "topics_importance": "repeater_answer_enabled",
    "image_candidate_weight": "repeater_answer_enabled",
    "answer_threshold": "repeater_answer_enabled",
    "answer_threshold_weights": "repeater_answer_enabled",
    "cross_group_threshold": "repeater_answer_enabled",
    "repeat_threshold": "repeater_repeat_enabled",
    "speak_threshold": "repeater_speak_enabled",
    "speak_continuously_probability": "repeater_speak_enabled",
    "speak_continuously_max_len": "repeater_speak_enabled",
    "speak_poke_probability": "repeater_speak_enabled",
    "fanout_max_bots": "fanout_enabled",
    "enable_probability_reaction": "enable_reaction",
    "reaction_probability": "enable_probability_reaction",
    "enable_face_reaction": "enable_reaction",
    "reply_with_same_emoji": "enable_auto_reply_on_reaction",
}
COMMON = {
    "repeater_answer_enabled",
    "repeater_repeat_enabled",
    "repeater_speak_enabled",
    "repeater_learn_enabled",
    "answer_threshold",
    "answer_threshold_weights",
    "repeat_threshold",
    "speak_threshold",
    "enable_reaction",
    "enable_auto_reply_on_reaction",
    "sticker_followup_rate",
    "corpus_share_mode",
}
PRESETS = [
    {"label": "安静", "threshold": 4, "weights": [5, 15, 80]},
    {"label": "适中", "threshold": 3, "weights": [7, 23, 70]},
    {"label": "活跃", "threshold": 3, "weights": [35, 45, 20]},
]


def repeater_groups(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups = {}
    for field in sorted(fields, key=lambda f: f.get("ui_order", 0)):
        key = field["name"]
        if key in COMMON:
            field["ui_tier"] = "common"
        if key in DEPENDENCIES:
            field["ui_depends_on"] = {DEPENDENCIES[key]: "true"}
        if key in PROBABILITIES:
            field.update(ui_widget="percent", min_value=0, max_value=1)
        if key in MINIMUMS:
            field["min_value"] = MINIMUMS[key]
        if key == "answer_threshold":
            field["ui_widget"] = {"kind": "answer_frequency", "presets": PRESETS}
        if key == "speak_threshold":
            field["ui_widget"] = {
                "kind": "speak_frequency",
                "presets": [
                    {"label": "偶尔", "threshold": 10},
                    {"label": "适中", "threshold": 5},
                    {"label": "频繁", "threshold": 2},
                ],
            }
        title = field.get("ui_group") or "其他"
        if key in {"topics_size", "topics_importance", "image_candidate_weight"}:
            title = "候选排序"
        area = {
            "接话": "接话与复读",
            "复读": "接话与复读",
            "回复方式": "接话与复读",
            "表情回应": "表情与互动",
            "追加表情包": "表情与互动",
            "学习与持久化": "高级设置",
            "多账号接话": "高级设置",
            "诊断": "高级设置",
            "候选排序": "高级设置",
        }.get(title, title)
        group = groups.setdefault(title, {"id": f"ui:{title}", "title": title, "area": area, "field_names": []})
        if title in {"学习与持久化", "诊断", "候选排序", "多账号接话"}:
            group["advanced"] = True
        group["field_names"].append(key)
    return list(groups.values())


def validate_repeater_changes(values: dict[str, Any], changed: set[str]) -> None:
    for key in changed & PROBABILITIES:
        if not 0 <= values[key] <= 1:
            raise ValueError(f"{webui_field_label(key)}须在 0% 到 100% 之间（原始值 0～1）")
    for key in changed & MINIMUMS.keys():
        if values[key] < MINIMUMS[key]:
            raise ValueError(f"{webui_field_label(key)}不能小于 {MINIMUMS[key]}")
    if changed & {"answer_threshold", "answer_threshold_weights"}:
        weights = values["answer_threshold_weights"]
        if not weights or min(weights) < 0 or not any(weights):
            raise ValueError("接话权重须为非负整数，至少一项大于 0")
        if values["answer_threshold"] < len(weights):
            raise ValueError("接话门槛不能小于权重档数，请提高门槛或减少档数")
    if changed & {"save_count_threshold", "save_reserved_size"}:
        if values["save_reserved_size"] >= values["save_count_threshold"]:
            raise ValueError("保存后保留的消息数须小于触发保存的消息条数")

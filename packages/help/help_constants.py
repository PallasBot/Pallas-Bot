# 帮助图首页大标题：品牌名分两段，后段用强调色
HELP_PAGE_TITLE_HEAD = "明日方舟Bot"
HELP_PAGE_TITLE_ACCENT = "帕拉斯"
HELP_PAGE_TITLE = f"{HELP_PAGE_TITLE_HEAD} {HELP_PAGE_TITLE_ACCENT}"
HELP_PAGE_TITLE_SUPERUSER = "（超级用户）"


def help_title_note(show_ignored: bool) -> str:
    role = HELP_PAGE_TITLE_SUPERUSER if show_ignored else ""
    return f"{role} · 牛牛是一只靠群友带大的 QQ 机器人"


# 帮助首页插件表状态列：专用占位符 + 成图文案
HELP_STATUS_PLACEHOLDER = "__HELP_ROW_STATUS__"
HELP_STATUS_ON = "● 已启用"
HELP_STATUS_OFF = "○ 已停用"

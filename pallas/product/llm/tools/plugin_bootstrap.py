"""扫描已加载插件，将 extra['llm_tools'] 注册进 registry。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pallas.product.llm.tools.command_invoke import (
    CommandTemplateError,
    dispatch_group_command_text,
    render_command_template,
)
from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.metadata import LlmCommandToolDecl, iter_loaded_plugin_llm_tools
from pallas.product.llm.tools.registry import LlmToolSource, LlmToolSpec, register_tool

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext

_PLUGIN_TOOL_NAMES: set[str] = set()
_MEDIA_TOOL_PREFIXES = frozenset({"draw", "memes"})
# list/search/info 只查模板，不应垫「自己」污染命令；出图类命令才自动 media。
_MEDIA_SKIP_ACTIONS = frozenset({"list", "search", "info", "help"})
_MEME_ARG_NOISE_PHRASES = (
    "牛牛表情推荐",
    "牛牛表情搜索",
    "牛牛表情列表",
    "牛牛表情",
    "表情包",
    "表情模板",
)
_MEME_ARG_NOISE_TOKENS = frozenset({"牛牛", "表情", "模板", "推荐", "搜索", "制作", "自己"})
# LLM 常把整句命令或占位词塞进 song，合成后再命中随机 play / 空翻唱
_SING_SONG_PLACEHOLDERS = frozenset({
    "唱歌",
    "随机",
    "随便",
    "来一首",
    "一首",
    "一首歌",
    "歌曲",
    "音乐",
})
_SING_SONG_TOOLS = frozenset({"sing.sing", "sing.request_song"})


def is_placeholder_sing_song(song: object) -> bool:
    """空歌名、占位词、或以「唱歌」结尾的整句命令，不能当翻唱/点歌歌名。"""
    text = str(song or "").strip()
    if not text:
        return True
    if text in _SING_SONG_PLACEHOLDERS:
        return True
    # 「牛牛唱歌」「牛牛唱歌 牛牛唱歌」等
    if text.endswith("唱歌"):
        return True
    return False


def sanitize_meme_tool_argument(value: object) -> str:
    """去掉 LLM 常误塞进 keyword/intent 的「自己」与命令噪声。"""
    text = str(value or "").strip()
    if not text:
        return ""
    for phrase in _MEME_ARG_NOISE_PHRASES:
        text = text.replace(phrase, " ")
    text = text.replace("自己", " ")
    tokens = [tok for tok in text.split() if tok and tok not in _MEME_ARG_NOISE_TOKENS]
    return " ".join(tokens).strip()


def prepare_command_tool_arguments(tool_name: str, args: dict) -> dict:
    """按工具清洗参数（可洗成空串，由调用方决定是否拒派发）。"""
    name = str(tool_name or "").strip()
    out = dict(args or {})
    if name == "memes.search" and "keyword" in out:
        out["keyword"] = sanitize_meme_tool_argument(out.get("keyword"))
    elif name == "memes.recommend" and "intent" in out:
        out["intent"] = sanitize_meme_tool_argument(out.get("intent"))
    return out


def command_tool_arguments_ready(tool_name: str, args: dict) -> str | None:
    """参数不可用时返回 error 码；可用返回 None。"""
    name = str(tool_name or "").strip()
    if name == "memes.search" and not str(args.get("keyword") or "").strip():
        return "empty_meme_keyword"
    if name == "memes.recommend" and not str(args.get("intent") or "").strip():
        return "empty_meme_intent"
    if name in _SING_SONG_TOOLS and is_placeholder_sing_song(args.get("song")):
        return "placeholder_sing_song"
    return None


_SING_COMMAND_PREFIXES = ("牛牛点歌", "牛牛唱歌", "牛牛继续唱", "牛牛什么歌")


def command_dispatch_result_summary(command_text: str, *, tool_name: str = "") -> str:
    """命令派发成功后写入 tool result.summary，约束后续确认语气。"""
    text = str(command_text or "").strip() or "（空命令）"
    summary = (
        f"「{text}」已转交插件，尚未确认完成或送达。不要重复调用，默认静默（PASS/空）；"
        "禁止「已派发/帮你找找/正在生成」等系统腔；禁止编造未发生的结果；"
        "禁止表示尚未执行或引导用户重复执行。"
    )
    if str(tool_name or "").startswith("sing.") or text.startswith(_SING_COMMAND_PREFIXES):
        summary += "勿把「随机」「随便」等占位词当歌名念出来；有明确歌名或玩法命令时才可点到。"
    return summary


def clear_plugin_command_tools() -> None:
    _PLUGIN_TOOL_NAMES.clear()


def register_plugin_command_tools() -> int:
    count = 0
    for plugin_name, plugin_title, decl in iter_loaded_plugin_llm_tools():
        if decl.name in _PLUGIN_TOOL_NAMES:
            continue
        register_tool(build_command_tool_spec(decl, plugin_name=plugin_name, plugin_title=plugin_title))
        _PLUGIN_TOOL_NAMES.add(decl.name)
        count += 1
    return count


def build_command_tool_spec(
    decl: LlmCommandToolDecl,
    *,
    plugin_name: str,
    plugin_title: str,
) -> LlmToolSpec:
    description = f"{decl.description}（插件：{plugin_title}）"
    source_segments_mode = str(decl.source_segments or "none").strip().lower()
    if source_segments_mode not in {"none", "media"}:
        source_segments_mode = "none"
    # 兼容已发布的画图 / 表情插件声明；后续声明应显式标记 source_segments="media"。
    tool_prefix = decl.name.split(".", 1)[0]
    tool_action = decl.name.rsplit(".", 1)[-1]
    if (
        source_segments_mode == "none"
        and tool_prefix in _MEDIA_TOOL_PREFIXES
        and tool_action not in _MEDIA_SKIP_ACTIONS
    ):
        source_segments_mode = "media"

    async def handler(args: dict, ctx: ToolInvokeContext | None) -> dict:
        if ctx is None:
            return {"ok": False, "error": "missing_invoke_context"}
        prepared = prepare_command_tool_arguments(decl.name, args)
        not_ready = command_tool_arguments_ready(decl.name, prepared)
        if not_ready:
            return {"ok": False, "error": not_ready}
        try:
            command_text = render_command_template(decl.command_template, prepared)
        except CommandTemplateError as exc:
            return {"ok": False, "error": str(exc)}
        result = await dispatch_group_command_text(
            ctx,
            command_id=decl.command_id,
            command_text=command_text,
            source_segments_mode=source_segments_mode,
        )
        if not bool(result.get("ok")):
            return {
                "ok": False,
                "error": str(result.get("error") or "dispatch_failed"),
                "result": {
                    "plugin": plugin_name,
                    "tool": decl.name,
                    "command_id": decl.command_id,
                    "command_text": command_text,
                    "arguments": {key: str(value) for key, value in prepared.items()},
                },
            }
        summary = command_dispatch_result_summary(command_text, tool_name=decl.name)
        return {
            "ok": True,
            "result": {
                "plugin": plugin_name,
                "tool": decl.name,
                "command_id": decl.command_id,
                "command_text": command_text,
                "dispatched": True,
                "source_segment_count": int(result.get("source_segment_count") or 0),
                "source_segment_types": list(result.get("source_segment_types") or []),
                "arguments": {key: str(value) for key, value in prepared.items()},
                "summary": summary,
            },
        }

    hints = frozenset(str(item).strip() for item in (decl.hints or []) if str(item).strip())
    visibility = str(decl.visibility or "visible").strip().lower() or "visible"
    if visibility not in {"visible", "deferred"}:
        visibility = "visible"
    return LlmToolSpec(
        name=decl.name,
        description=description,
        parameters=decl.parameters or {"type": "object", "properties": {}},
        domains=_command_tool_domains(plugin_name=plugin_name, decl=decl),
        handler=handler,
        source=LlmToolSource.PLUGIN_COMMAND,
        command_id=decl.command_id,
        plugin_name=plugin_name,
        plugin_title=plugin_title,
        choice_group=decl.choice_group.strip() or ("song" if decl.name in _SING_SONG_TOOLS else ""),
        capabilities=_command_tool_capabilities(decl.name, declared=decl.capabilities),
        hints=hints,
        visibility=visibility,
    )


def _command_tool_capabilities(tool_name: str, *, declared: list[str] | None = None) -> frozenset[str]:
    from pallas.product.llm.tools.inventory import is_query_tool_name

    caps: set[str] = {ToolCapability.REQUIRES_GROUP_CONTEXT.value}
    known = {item.value for item in ToolCapability}
    declared_caps = {str(item).strip().lower() for item in (declared or []) if str(item).strip().lower() in known}
    if declared_caps:
        caps.update(declared_caps)
        if ToolCapability.SIDE_EFFECTING.value in declared_caps:
            caps.discard(ToolCapability.READ_ONLY.value)
        elif ToolCapability.READ_ONLY.value not in declared_caps:
            caps.add(ToolCapability.SIDE_EFFECTING.value)
        return frozenset(caps)
    if is_query_tool_name(tool_name):
        caps.add(ToolCapability.READ_ONLY.value)
    else:
        caps.add(ToolCapability.SIDE_EFFECTING.value)
    return frozenset(caps)


def _command_tool_domains(*, plugin_name: str, decl: LlmCommandToolDecl) -> frozenset[str]:
    """command + 插件名 + 命令/工具名前缀，便于 selective 命中 draw/sing 等短域名。"""
    domains = {"command", str(plugin_name or "").strip()}
    for raw in (decl.command_id, decl.name):
        prefix = str(raw or "").strip().split(".", 1)[0].strip().lower()
        if prefix:
            domains.add(prefix)
    return frozenset(d for d in domains if d)

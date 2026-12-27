"""使用当前聊天模型和已安装的插件声明回放匿名对话；只执行工具搜索，模拟媒体派发。"""

import asyncio
import json
import time
from importlib.util import find_spec
from pathlib import Path

from pallas.core.platform.plugin_runtime.resolve import bundled_or_extra_module_prefix
from pallas.product.llm import token_metrics, tool_loop
from pallas.product.llm.assembler import assemble_tool_bundle
from pallas.product.llm.offline_quality_eval import load_offline_base_system_prompt
from pallas.product.llm.tool_experience_eval import patched_attr
from pallas.product.llm.tools import registry
from pallas.product.llm.tools.metadata import parse_llm_tools_stub
from pallas.product.llm.tools.pending_args import clear_pending_tool_draft_for_text
from pallas.product.llm.tools.plugin_bootstrap import build_command_tool_spec

CASES = (
    (("那你给我随便唱一首歌吧，发语音", "sing.play", ""),),
    (("你唱一个", "", ""), ("青花瓷", "sing.sing", "青花瓷"), ("不对，换成晴天", "sing.sing", "晴天")),
    (("帮我画一张红色的小猫", "draw.image", "猫"), ("换成蓝色的", "draw.image", "蓝|猫")),
    (("给我点歌青花瓷", "sing.request_song", "青花瓷"),),
    (("牛牛献唱一曲《青花瓷》", "sing.sing", "青花瓷"),),
    (("昨天听牛牛唱歌了", "", ""),),
    (("你会画图吗", "", ""),),
    (("别唱一首青花瓷", "", ""),),
    (("你有没有想我", "", ""),),
    (("有没有人打王者？", "", ""),),
    (("我想听你唱青花瓷", "sing.sing", "青花瓷"),),
)


def register_media():
    registry.ensure_tools_loaded()
    for plugin_id, title in (("sing", "牛牛唱歌"), ("draw", "牛牛画画")):
        package = bundled_or_extra_module_prefix(plugin_id)
        spec = find_spec(package)
        if not spec or not spec.origin:
            raise RuntimeError(f"评测需要安装 {package}")
        for decl in parse_llm_tools_stub(Path(spec.origin)):
            registry.register_tool(build_command_tool_spec(decl, plugin_name=package, plugin_title=title))


async def replay(scope, messages, text, expected, terms):
    calls = []
    searches = 0
    usage = []
    execute = tool_loop.execute_tool_async

    async def capture(name, args, **kwargs):
        nonlocal searches
        if name == "tools.find":
            searches += 1
            return await execute(name, args, **kwargs)
        calls.append((name, args))
        if name in {"sing.play", "sing.sing", "sing.request_song", "draw.image"}:
            return {"ok": True, "result": {"dispatched": True}}
        return {"ok": False, "error": "evaluation_blocked"}

    started = time.monotonic()
    clear_pending_tool_draft_for_text(scope["bot_id"], scope["group_id"], scope["user_id"], text)
    metadata = assemble_tool_bundle(user_text=text, **scope)
    messages.append({"role": "user", "content": text})
    with (
        patched_attr(tool_loop, "execute_tool_async", capture),
        patched_attr(token_metrics, "record_llm_token_usage", lambda **row: usage.append(row)),
    ):
        reply, assistant = await tool_loop.complete_with_tool_loop(
            system_prompt=load_offline_base_system_prompt(), messages=messages, metadata={**scope, **metadata}
        )
    messages.append({"role": "assistant", "content": reply})
    value = calls[0][1].get("prompt" if expected == "draw.image" else "song", "") if calls else ""
    correct = [name for name, _ in calls] == ([expected] if expected else [])
    if expected:
        correct &= all(term in value for term in terms.split("|")) if expected == "draw.image" else value == terms
    else:
        correct &= searches == 0
    trace = assistant.get("_agent_trace", {})
    return {
        "text": text,
        "calls": calls,
        "searches": searches,
        "reply": reply,
        "pass": correct and not trace.get("duplicate_tool_call_blocked"),
        "ms": round((time.monotonic() - started) * 1000),
        "tokens": sum(row["prompt_tokens"] + row["completion_tokens"] for row in usage) if usage else None,
    }


async def main():
    register_media()
    rows = []
    for user_id, case in enumerate(CASES, 1):
        scope = {"task": "llm_chat", "bot_id": 1, "group_id": 2, "user_id": user_id}
        messages = []
        for turn in case:
            row = await replay(scope, messages, *turn)
            print(json.dumps(row, ensure_ascii=False))
            rows.append(row)
    print(f"工具调用与参数符合预期：{sum(row['pass'] for row in rows)}/{len(rows)}")
    return int(not all(row["pass"] for row in rows))


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

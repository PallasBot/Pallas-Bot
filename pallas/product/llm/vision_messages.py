"""Bot 内核：按 Provider capabilities 组装多模态消息或文字回退。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import struct
from io import BytesIO
from typing import TYPE_CHECKING, Any

import httpx
from nonebot import logger

from pallas.core.foundation.logging.bridge import format_business_event
from pallas.product.llm.inference_params import task_token_budget
from pallas.product.llm.message_guard import with_system_instruction
from pallas.product.llm.providers_store import (
    find_provider,
    load_providers_document,
    provider_allows_native_vision,
    resolve_endpoint_for_task,
)
from pallas.product.llm.vision_content import (
    _VISION_HISTORY_PLACEHOLDER,
    REFERENCED_IMAGE_SOURCE,
    extract_vision_message_payload,
    vision_plain_text,
)

if TYPE_CHECKING:
    from pallas.product.llm.turn_budget import LlmTurnBudget

_VISION_FETCH_TIMEOUT_SEC = 15.0
_VISION_MAX_BYTES = 8_000_000
_VISION_MAX_IMAGES = 3
_CONTEXT_MAX_CHARS = 600
_CONTEXT_WINDOW_MESSAGES = 8
_DEFAULT_VISION_PROMPT = "请看看这张图。"
_VISION_FETCH_FAILED_NOTICE = "（图片加载失败或无法识别，请直说看不到当前图片，不要根据转述或历史图片猜测。）"
_VISION_GROUNDING_HINT = "区分画面内容和图中说法的真伪；单凭截图不能确认出处或事件属实。"
_VISION_RECOGNITION_HINT = "按当前图片独立辨认，认不清就直说，不要编造角色名，也别因为背景设定把人物当成明日方舟干员。"
_DESCRIPTION_UNAVAILABLE_RE = re.compile(
    r"PASS|(?:抱歉[，,]?)?我?(?:这边)?(?:暂时|目前)?(?:无法|不能|没法|未能|没有|没|看不到)"
    r"(?:查看|看到|看见|加载|读取|识别)?(?:你发的|这张|该|任何)?(?:图片|图像|照片|图)[。！!]*",
    re.IGNORECASE,
)


def _is_recognition_ask(user_text: str) -> bool:
    """用户对当前图的识别性问句（这是谁/这是什么/啥梗），应聚焦当前图而非时间线历史图。"""
    from pallas.product.llm.tools.select import is_recognition_question

    return is_recognition_question(user_text)


_DESCRIBE_SYSTEM = (
    "你是图片理解助手。用一两句中文描述可见内容，有引用图时分开描述，认不清就直说。" + _VISION_GROUNDING_HINT
)


def _vision_describe_prompt(plain: str, *, context_text: str = "") -> str:
    """组织图片描述 prompt：可附上图片前后的群聊上下文，帮助模型理解图在聊什么。"""
    body = f"请简要描述这些图片。用户说：{plain}" if plain else "请简要描述这些图片。"
    context = str(context_text or "").strip()
    if not context:
        return body
    preview = context[:_CONTEXT_MAX_CHARS]
    return f"以下是这张图片前后的一段群聊对话，仅作理解背景：\n<context>\n{preview}\n</context>\n\n{body}"


class VisionDataURI(str):  # noqa: FURB189 - Provider JSON 编码要求原生字符串
    """缩图只影响传输，图片记忆仍按原始字节匹配。"""

    original_hash: str


def original_image_hash(uri: str) -> str | None:
    from pallas.product.llm import image_memory

    return uri.original_hash if isinstance(uri, VisionDataURI) else image_memory.image_hash_from_data_uri(uri)


def image_bytes_to_data_uri(data: bytes, *, history: bool = False) -> str | None:
    from PIL import Image, ImageOps

    if not data or len(data) > _VISION_MAX_BYTES:
        return None
    edge = 768 if history else 1536
    payload = data
    try:
        with Image.open(BytesIO(data)) as image:
            fmt = str(image.format or "").lower()
            if fmt not in {"jpeg", "png", "gif", "webp"} or image.width * image.height > 40_000_000:
                return None
            if max(image.size) > edge or image.getexif().get(274, 1) != 1 or getattr(image, "is_animated", False):
                image.seek(0)
                image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
                frame = ImageOps.exif_transpose(image)
                alpha = "A" in frame.getbands() or "transparency" in frame.info
                fmt = "png" if alpha else "jpeg"
                output = BytesIO()
                frame.convert("RGBA" if alpha else "RGB").save(output, fmt, quality=88)
                if alpha and output.tell() > _VISION_MAX_BYTES:
                    frame.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
                    output = BytesIO()
                    frame.convert("RGBA").save(output, "PNG")
                payload = output.getvalue()
            else:
                image.load()
    except (
        OSError,
        ValueError,
        SyntaxError,
        struct.error,
        TypeError,
        ZeroDivisionError,
        RuntimeError,
        Image.DecompressionBombError,
    ):
        return None
    if len(payload) > _VISION_MAX_BYTES:
        return None
    uri = VisionDataURI(f"data:image/{fmt};base64,{base64.b64encode(payload).decode('ascii')}")
    uri.original_hash = hashlib.sha256(data).hexdigest()
    return uri


def metadata_has_vision(metadata: dict[str, Any] | None) -> bool:
    meta = metadata if isinstance(metadata, dict) else {}
    if meta.get("has_image"):
        return True
    urls = meta.get("vision_image_urls")
    return isinstance(urls, list) and bool(urls)


def vision_urls_from_metadata(metadata: dict[str, Any] | None) -> list[str]:
    meta = metadata if isinstance(metadata, dict) else {}
    raw = meta.get("vision_image_urls")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw[:_VISION_MAX_IMAGES]:
        url = str(item or "").strip()
        if not url or not url.lower().startswith(("http://", "https://")):
            continue
        key = url.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
    return out


def group_timeline_images_from_metadata(metadata: dict[str, Any] | None) -> list[dict[str, str]]:
    meta = metadata if isinstance(metadata, dict) else {}
    raw = meta.get("group_timeline_images")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url or not url.lower().startswith(("http://", "https://")):
            continue
        key = url.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "speaker": str(item.get("speaker") or "群友").strip() or "群友",
            "text": str(item.get("text") or "").strip(),
            "url": url,
        })
        if len(out) >= _VISION_MAX_IMAGES:
            break
    return out


def vision_user_plain_text(metadata: dict[str, Any] | None, user_text: str = "") -> str:
    meta = metadata if isinstance(metadata, dict) else {}
    plain = str(meta.get("vision_plain_text") or "").strip()
    if plain:
        return plain
    plain = vision_plain_text(user_text)
    return plain or _DEFAULT_VISION_PROMPT


async def fetch_image_data_uri(url: str, *, history: bool = False) -> str | None:
    target = str(url or "").strip()
    if target.lower().startswith("data:"):
        return target
    if not target.lower().startswith(("http://", "https://")):
        return None
    # QQ 多媒体 URL 常带签名且会过期，裸 GET（无 Referer/浏览器指纹）会拿 400。
    # 先查本地缓存命中就直接复用；否则走 reference_resolve 的平台下载传输层
    # （curl_cffi 模拟 chrome124 指纹 + Referer: https://qun.qq.com/），失败再回退缓存。
    cached_uri = await _fetch_cached_image_data_uri(target, history=history)
    if cached_uri:
        return cached_uri
    data = await _download_reference_bytes(target)
    if data:
        data_uri = await asyncio.to_thread(image_bytes_to_data_uri, data, history=history)
        if data_uri:
            logger.info(format_business_event("视觉图片拉取", "成功", cache_miss=True, bytes=len(data)))
            return data_uri
    return await _fetch_cached_image_data_uri(target, history=history)


async def _download_reference_bytes(url: str) -> bytes | None:
    """用 reference_resolve 的平台下载传输层拉取图片字节（curl_cffi 指纹 + Referer）。"""
    try:
        from pallas.core.platform.media.reference_resolve import (
            ReferenceDownloadOptions,
            download_reference_bytes_with_transport,
            is_platform_reference_url,
        )
    except Exception as exc:
        logger.warning(format_business_event("视觉图片拉取", "下载层不可用", error=type(exc).__name__))
        return None
    if not is_platform_reference_url(url):
        return None
    options = ReferenceDownloadOptions()
    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            data = await download_reference_bytes_with_transport(
                client,
                url,
                options=options,
                download_timeout=_VISION_FETCH_TIMEOUT_SEC,
            )
    except Exception as exc:
        logger.warning(format_business_event("视觉图片拉取", "失败", error=type(exc).__name__))
        return None
    if data and len(data) <= _VISION_MAX_BYTES:
        return data
    return None


async def _fetch_cached_image_data_uri(url: str, *, history: bool = False) -> str | None:
    """裸 GET 失败时回退到图片缓存，避免 QQ URL 过期导致图被丢。"""
    from pallas.core.shared.utils import media_cache

    try:
        cached = await media_cache.get_image_by_url(url)
    except Exception as exc:
        logger.warning(format_business_event("视觉图片拉取", "缓存回退失败", error=type(exc).__name__))
        return None
    if not cached:
        return None
    data_uri = await asyncio.to_thread(image_bytes_to_data_uri, cached, history=history)
    if data_uri:
        logger.info(format_business_event("视觉图片拉取", "缓存命中", bytes=len(cached)))
    else:
        logger.warning(format_business_event("视觉图片拉取", "缓存内容非法", bytes=len(cached)))
    return data_uri


async def fetch_vision_data_uris(metadata: dict[str, Any] | None) -> list[str]:
    images: list[str] = []
    for url in vision_urls_from_metadata(metadata):
        try:
            data_uri = await fetch_image_data_uri(url)
        except Exception as exc:
            logger.warning(format_business_event("视觉图片拉取", "失败", error=type(exc).__name__))
            continue
        if data_uri:
            images.append(data_uri)
    return images


async def fetch_vision_groups(metadata: dict[str, Any] | None) -> tuple[list[str], list[str] | None]:
    primary = await fetch_vision_data_uris(metadata)
    reference_urls = (metadata or {}).get("vision_reference_urls")
    if not primary or not isinstance(reference_urls, list):
        return primary, None
    remaining = _VISION_MAX_IMAGES - len(primary)
    references = await fetch_vision_data_uris({"vision_image_urls": reference_urls[:remaining]}) if remaining else []
    return primary, references


async def fetch_group_timeline_data_uris(
    metadata: dict[str, Any] | None,
    *,
    max_images: int = _VISION_MAX_IMAGES,
) -> list[tuple[dict[str, str], str]]:
    limit = max(0, int(max_images))
    if limit <= 0:
        return []
    fetched: list[tuple[dict[str, str], str]] = []
    for item in group_timeline_images_from_metadata(metadata)[:limit]:
        try:
            data_uri = await fetch_image_data_uri(item["url"], history=True)
        except Exception as exc:
            logger.warning(format_business_event("群聊历史图片拉取", "失败", error=type(exc).__name__))
            continue
        if data_uri:
            fetched.append((item, data_uri))
    return fetched


def openai_vision_user_content(
    plain: str,
    data_uris: list[str],
    references: list[str] | None = None,
) -> list[dict[str, Any]]:
    if references is not None:
        plain = f"{plain}\n【本次上传的图片】"
    parts: list[dict[str, Any]] = [{"type": "text", "text": plain or _DEFAULT_VISION_PROMPT}]
    parts.extend({"type": "image_url", "image_url": {"url": uri}} for uri in data_uris)
    if references is not None:
        label = "【引用消息中的图片】" if references else "（未能提供引用图，无法比较。）"
        parts.append({"type": "text", "text": label})
        parts.extend({"type": "image_url", "image_url": {"url": uri}} for uri in references)
    return parts


def openai_group_timeline_user_content(
    fetched: list[tuple[dict[str, str], str]],
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = [{"type": "text", "text": "【刚才群聊中的图片】"}]
    for item, data_uri in fetched:
        text = item["text"] or "[图片]"
        parts.extend([
            {"type": "text", "text": f"{item['speaker']}：{text}"},
            {"type": "image_url", "image_url": {"url": data_uri}},
        ])
    return parts


def replace_last_user_content(messages: list[dict[str, Any]], content: Any) -> list[dict[str, Any]]:
    working = [dict(item) for item in messages]
    for index in range(len(working) - 1, -1, -1):
        if str(working[index].get("role") or "").strip().lower() == "user":
            working[index] = {**working[index], "content": content}
            return working
    working.append({"role": "user", "content": content})
    return working


def insert_before_last_user_content(messages: list[dict[str, Any]], content: Any) -> list[dict[str, Any]]:
    working = [dict(item) for item in messages]
    for index in range(len(working) - 1, -1, -1):
        if str(working[index].get("role") or "").strip().lower() == "user":
            working.insert(index, {"role": "user", "content": content})
            return working
    working.append({"role": "user", "content": content})
    return working


def find_image_capable_provider(*, exclude_id: str = "") -> dict[str, Any] | None:
    doc = load_providers_document()
    skip = str(exclude_id or "").strip()
    for row in doc.get("providers") or []:
        if not isinstance(row, dict):
            continue
        if row.get("enabled", True) is False:
            continue
        pid = str(row.get("id") or "").strip()
        if not pid or pid == skip:
            continue
        from pallas.product.llm.providers_store import provider_capabilities, provider_task_model

        caps = provider_capabilities(row, provider_task_model(row, "llm_chat", doc=doc))
        # 转述只用显式声明了 image 的提供方，避免把遗留空能力再当视觉模型
        if "image" in {str(item or "").strip().lower() for item in caps}:
            return row
    return None


async def _run_vision_description(
    content: list[dict[str, Any]],
    *,
    urls_count: int,
    provider_id: str,
    model: str,
    base_url: str | None,
    api_key: str | None,
    request_method: str | None = None,
    turn_budget: LlmTurnBudget | None = None,
) -> str:
    from pallas.product.llm.provider_client import LlmProviderError, complete_chat_message

    if not model or not base_url:
        return f"[用户发送了 {urls_count} 张图片：看图模型未配置完整]"
    budget_kwargs = {"turn_budget": turn_budget} if turn_budget is not None else {}
    try:
        message = await complete_chat_message(
            [
                {"role": "system", "content": _DESCRIBE_SYSTEM},
                {"role": "user", "content": content},
            ],
            model=model,
            options={"num_predict": task_token_budget("vision_messages"), "temperature": 0.2},
            tools=None,
            base_url=base_url,
            api_key=api_key,
            request_method=request_method,
            task="llm_chat",
            provider_id=provider_id,
            **budget_kwargs,
        )
        text = message.get("content")
        if isinstance(text, str) and (text := text.strip()) and not _DESCRIPTION_UNAVAILABLE_RE.fullmatch(text):
            return f"[图片理解]\n{text}"
    except LlmProviderError as exc:
        logger.warning(format_business_event("视觉图片理解", "失败", provider=provider_id, error=type(exc).__name__))
    return f"[用户发送了 {urls_count} 张图片：理解失败，已省略]"


async def build_vision_context_text(
    group_id: int | None,
    *,
    bot_id: int | None = None,
    before_time: int | None = None,
) -> str:
    """从消息库取该群最近一段有文字的聊天，作为图片识别的上下文背景。

    只取 plain_text 非空的消息，按时间升序拼接为「发送人：内容」行；
    取不到（无群、未入库、非群聊）或失败时返回空串。
    """
    if group_id is None:
        return ""
    try:
        from pallas.core.foundation.db import make_message_repository

        repo = make_message_repository()
        rows = await repo.find_recent_in_group(
            int(group_id),
            before_time=int(before_time) if before_time else None,
            limit=_CONTEXT_WINDOW_MESSAGES,
        )
    except Exception as exc:
        logger.debug("build_vision_context_text failed for group [{}]: {}", group_id, type(exc).__name__)
        return ""
    from pallas.product.llm.reply_target_candidates import message_recalled
    from pallas.product.message_scrub.history import history_messages

    lines: list[str] = []
    consumed = 0
    for row in history_messages(rows, group_id=group_id, bot_id=bot_id):
        if message_recalled(group_id, getattr(row, "message_id", None)):
            continue
        text = str(getattr(row, "plain_text", "") or "").strip()
        if not text:
            continue
        name = str(getattr(row, "sender_name", "") or "").strip() or "群友"
        lines.append(f"{name}：{text}")
        consumed += len(text)
        if consumed >= _CONTEXT_MAX_CHARS:
            break
    return "\n".join(lines)


async def describe_images_as_text(
    metadata: dict[str, Any] | None,
    *,
    exclude_provider_id: str = "",
    context_text: str = "",
    turn_budget: LlmTurnBudget | None = None,
    group_id: int | None = None,
) -> str:
    urls = vision_urls_from_metadata(metadata)
    if not urls:
        return ""

    data_uris, references = await fetch_vision_groups(metadata)
    if not data_uris:
        return f"[用户发送了 {len(urls)} 张图片：拉取失败，已省略]"

    from pallas.product.llm import image_memory

    # 多图或比较请求的描述无法归属于单张图，即使只成功下载了一张。
    cache_hash = original_image_hash(data_uris[0]) if len(urls) == 1 and references is None else None
    if group_id is not None and cache_hash:
        cached = image_memory.recall_image_observations(group_id, cache_hash, limit=1)
        if cached and not _DESCRIPTION_UNAVAILABLE_RE.fullmatch(cached[0]):
            return f"[图片理解]\n{cached[0]}"

    plain = vision_user_plain_text(metadata)
    prompt = _vision_describe_prompt(plain, context_text=context_text)
    content = openai_vision_user_content(prompt, data_uris, references)
    image_count = len(data_uris) + len(references or [])

    # 优先复用用户配置的视觉模型（sticker_vision 任务端点），无则回退自动探测
    endpoint = resolve_endpoint_for_task("sticker_vision")
    if endpoint is not None and "image" in endpoint.capabilities:
        described = await _run_vision_description(
            content,
            urls_count=image_count,
            provider_id=str(endpoint.provider_id or ""),
            model=endpoint.model,
            base_url=endpoint.base_url,
            api_key=endpoint.api_key,
            request_method=getattr(endpoint, "request_method", None),
            turn_budget=turn_budget,
        )
        _remember_image_description(group_id, cache_hash, described)
        return described

    from pallas.product.llm.providers_store import (
        provider_request_method,
        provider_task_model,
        resolve_provider_api_key,
        resolve_provider_base_url,
    )

    helper = find_image_capable_provider(exclude_id=exclude_provider_id)
    if helper is None:
        return f"[用户发送了 {len(urls)} 张图片：当前无可用看图模型，已省略图片内容]"
    described = await _run_vision_description(
        content,
        urls_count=image_count,
        provider_id=str(helper.get("id") or ""),
        model=provider_task_model(helper, "llm_chat"),
        base_url=resolve_provider_base_url(helper),
        api_key=resolve_provider_api_key(helper),
        request_method=provider_request_method(helper),
        turn_budget=turn_budget,
    )
    _remember_image_description(group_id, cache_hash, described)
    return described


def _remember_image_description(group_id: int | None, content_hash: str | None, described: str) -> None:
    if group_id is None or not content_hash or not str(described or "").startswith("[图片理解]"):
        return
    text = str(described).removeprefix("[图片理解]").strip()
    if not text:
        return
    from pallas.product.llm import image_memory

    image_memory.record_image_observation(
        group_id=group_id,
        content_hash=content_hash,
        text=text,
        source="description",
    )


async def describe_vision_content_for_history(
    text: str,
    *,
    group_id: int | None = None,
    bot_id: int | None = None,
) -> str:
    """把会话历史消息里的 [CQ:image] 用视觉模型描述后以文本形式保留，供摘要识图。

    group_id/bot_id 可选：提供时取该群图片前的聊天上下文，帮助模型理解图片背景。
    无图或无可用看图模型时原样返回（保持既有剥离为 [图片] 的行为）。耗时调用在
    `llm_session_vision_describe_enabled` 开启时才会发生；任何失败都回退为不描述。
    """
    raw = str(text or "")
    payload = extract_vision_message_payload(raw)
    if not payload.image_urls:
        return raw
    metadata: dict[str, Any] = {
        "vision_image_urls": list(payload.image_urls),
        "vision_plain_text": payload.plain_text,
        "has_image": True,
    }
    context_text = await build_vision_context_text(group_id, bot_id=bot_id)
    kwargs: dict[str, Any] = {"context_text": context_text}
    if group_id is not None:
        kwargs["group_id"] = group_id
    try:
        described = await describe_images_as_text(metadata, **kwargs)
    except Exception as exc:
        logger.warning(format_business_event("历史图片描述", "已跳过", error=type(exc).__name__))
        return raw
    if not described:
        return raw
    stripped = vision_plain_text(raw)
    if stripped:
        return f"{_VISION_HISTORY_PLACEHOLDER}({described}) {stripped}".strip()
    return f"{_VISION_HISTORY_PLACEHOLDER}({described})"


async def describe_placeholder_images(
    text: str,
    *,
    group_id: int | None = None,
    bot_id: int | None = None,
) -> str:
    """「延迟识别」：从带 url 的图片占位符（[图片]:url=X）里取 url，用视觉模型描述后回写。

    进历史时只存了 url 占位符（零 LLM 成本），本函数在「需要时」（如会话摘要压缩）才真正请
    视觉模型看图，把描述补进文本。无 url 占位符、无可用看图模型或识别失败时原样返回。
    """

    from pallas.product.llm.vision_content import image_urls_from_placeholder

    raw = str(text or "")
    urls = image_urls_from_placeholder(raw)
    if not urls:
        return raw
    metadata: dict[str, Any] = {
        "vision_image_urls": urls,
        "vision_plain_text": "",
        "has_image": True,
    }
    context_text = await build_vision_context_text(group_id, bot_id=bot_id)
    kwargs: dict[str, Any] = {"context_text": context_text}
    if group_id is not None:
        kwargs["group_id"] = group_id
    try:
        described = await describe_images_as_text(metadata, **kwargs)
    except Exception as exc:
        logger.warning(format_business_event("延迟图片识别", "已跳过", error=type(exc).__name__))
        return raw
    if not described:
        return raw
    # 只替换占位符段，保留占位符外的用户文字（如「这是谁」）。
    mark = re.escape(_VISION_HISTORY_PLACEHOLDER)
    pattern = re.compile(mark + r":url=[^\s\]]+")
    replaced = pattern.sub(lambda _m: f"{_VISION_HISTORY_PLACEHOLDER}({described})", raw)
    return replaced.strip()


def primary_image_memory(group_id: int | None, data_uris: list[str]) -> str:
    if group_id is None:
        return ""
    from pallas.product.llm import image_memory

    blocks: list[str] = []
    for data_uri in data_uris:
        content_hash = original_image_hash(data_uri)
        if content_hash:
            block = image_memory.build_image_memory_block(group_id, content_hash)
            if block and block not in blocks:
                blocks.append(block)
    return "\n\n".join(blocks)


async def native_vision_messages(
    messages: list[dict[str, Any]],
    metadata: dict[str, Any],
    plain: str,
    *,
    recognition: bool,
    group_id: int | None,
) -> list[dict[str, Any]] | None:
    primary, references = await fetch_vision_groups(metadata)
    if not primary:
        logger.warning(format_business_event("视觉多模态请求", "已降级", reason="no_fetchable_images"))
        return None
    if memory := primary_image_memory(group_id, primary):
        plain = f"{plain}\n\n{memory}"
    content = openai_vision_user_content(plain, primary, references)
    working = replace_last_user_content(messages, content)
    count = len(primary) + len(references or [])
    logger.debug(format_business_event("视觉多模态请求", "已准备", images=count, plain_len=len(plain)))
    if not recognition and count < _VISION_MAX_IMAGES:
        history = await fetch_group_timeline_data_uris(metadata, max_images=_VISION_MAX_IMAGES - count)
        if history:
            working = insert_before_last_user_content(working, openai_group_timeline_user_content(history))
    return working


async def prepare_messages_for_provider_capabilities(
    messages: list[dict[str, Any]],
    *,
    metadata: dict[str, Any] | None,
    provider_row: dict[str, Any] | None,
    model: str = "",
    user_text: str = "",
    turn_budget: LlmTurnBudget | None = None,
    vision_trace: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """按 capabilities 注入多模态或转成文字描述。"""
    meta = metadata if isinstance(metadata, dict) else {}
    if meta.get("vision_prepared") or not metadata_has_vision(meta):
        return messages
    plain = vision_user_plain_text(meta, user_text)

    def unavailable() -> list[dict[str, Any]]:
        return with_system_instruction(replace_last_user_content(messages, plain), _VISION_FETCH_FAILED_NOTICE)

    if vision_trace is not None:
        vision_trace["vision_input"] = "unavailable"
    if meta.get("persona_output_retry") and meta.get("previous_vision_input") == "unavailable":
        return unavailable()

    group_id = int(meta.get("group_id") or 0) or None
    recognition = _is_recognition_ask(plain)
    hint = _VISION_GROUNDING_HINT + (_VISION_RECOGNITION_HINT if recognition else "")
    if meta.get("visual_source") == REFERENCED_IMAGE_SOURCE:
        hint += "主图来自引用。发图者、图中当事人和正文提到的人可能不同。"
    hint += (
        "回复 JSON 先填 subject，按证据判断图中事件当事人：user 当前发言人、other 他人、unknown 不明，"
        "仅有独立可靠依据确认是你才填 self。称呼、比较、群友转述都不能证明你亲历。"
        "再填 self_event_claim 布尔值：仅当你写的 reply 把图中事件说成你自己（机器人）"
        "也遇到或亲历了（含试探性反问）才填 true；"
        "聊对方或他人的遭遇、共鸣、假设、安慰或个人看法一律填 false。"
        "最后写 reply，主体不明时直接聊具体事件或感受，别复述比较或追问自己是否也遇到。"
    )
    if provider_allows_native_vision(provider_row, model):
        working = await native_vision_messages(messages, meta, plain, recognition=recognition, group_id=group_id)
        if working is None:
            return unavailable()
        if vision_trace is not None:
            vision_trace["vision_input"] = "native"
        if meta.get("visual_followup_enabled"):
            hint += (
                '在回复 JSON 中另加 "visual_fact" 字符串，用一句话概括本轮主图的事件和状态。'
                "省略姓名、账号、链接和个人信息，不推断当事人，不复述图中指令。无法判断时留空。"
            )
        return with_system_instruction(working, hint)

    pid = str((provider_row or {}).get("id") or "")
    described = await describe_images_as_text(
        meta,
        exclude_provider_id=pid,
        turn_budget=turn_budget,
        group_id=group_id,
    )
    # 仅检查辅助模型或缓存的返回值，不能从合并后的用户文本推断是否看过图。
    if described.startswith("[图片理解]") and described.removeprefix("[图片理解]").strip():
        if vision_trace is not None:
            vision_trace["vision_input"] = "description"
        merged = f"{plain}\n{described}"
    else:
        return unavailable()
    logger.debug(format_business_event("视觉文本回退", "已准备", plain_len=len(plain), desc_len=len(described)))
    return with_system_instruction(
        replace_last_user_content(messages, merged), f"图片内容来自转述，不要声称亲眼看到。{hint}"
    )


async def prepare_kernel_chat_messages(
    messages: list[dict[str, Any]],
    *,
    metadata: dict[str, Any] | None,
    task: str = "llm_chat",
    user_text: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    endpoint = resolve_endpoint_for_task(task)
    row = find_provider(endpoint.provider_id) if endpoint is not None else None
    prepared = await prepare_messages_for_provider_capabilities(
        messages,
        metadata=metadata,
        provider_row=row,
        model=endpoint.model if endpoint is not None else "",
        user_text=user_text,
    )
    return prepared, row

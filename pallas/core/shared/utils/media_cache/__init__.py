import asyncio
import hashlib
import html
import re
import time
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

import httpx
from nonebot import get_driver, logger
from nonebot.adapters.onebot.v11 import MessageSegment

from pallas.core.foundation.db import ImageCache, make_image_cache_repository
from pallas.core.foundation.db.blob_store import read_image_blob_at
from pallas.core.foundation.db.repository import ImageCachePrunePolicy, ImageCachePruneResult
from pallas.core.foundation.db.runtime import is_mongodb_backend, is_postgresql_backend
from pallas.core.foundation.logging.throttle import log_rate_limited
from pallas.core.platform.work_jobs.models import InvalidWorkJobPayloadError, WorkJob, normalize_work_job_batch
from pallas.core.platform.work_jobs.runtime import build_work_job_store

image_cache_repo = make_image_cache_repository()
_image_capture_queue: asyncio.Queue[WorkJob] | None = None
_image_capture_tasks: list[asyncio.Task[None]] = []
_image_capture_dropped: int = 0
_image_capture_rate_limited: int = 0
_image_capture_rate_stamps: dict[tuple[int, int], float] = {}
_image_capture_global_window: list[float] = []
_IMAGE_CAPTURE_QUEUE_MAX = 1024
_IMAGE_CAPTURE_MIN_INTERVAL_SEC = 2.0
_IMAGE_CAPTURE_GLOBAL_RATE_PER_SEC = 4
_IMAGE_CAPTURE_GLOBAL_WINDOW_SEC = 1.0
_IMAGE_CAPTURE_MAX_AGE_SEC = 600.0
_IMAGE_CAPTURE_DOWNLOAD_BUDGET_SEC = 15.0
_IMAGE_CAPTURE_RETRY_BASE_SEC = 0.2
_IMAGE_CAPTURE_RETRY_MAX_SEC = 30.0
_IMAGE_CAPTURE_DOWNLOAD_LIMITED_TIMEOUT = httpx.Timeout(8.0, connect=3.0)
_image_download_client: httpx.AsyncClient | None = None
_image_download_lock = asyncio.Lock()


async def _fetch_image_bytes(url: str) -> tuple[bytes | None, int | None]:
    """图片下载专用：短超时 + 不重试，避免图床慢/断连长时间占用 work worker。

    返回 (内容, HTTP 状态码)；网络异常时状态码为 None。
    """
    global _image_download_client
    async with _image_download_lock:
        if _image_download_client is None or _image_download_client.is_closed:
            _image_download_client = httpx.AsyncClient(
                timeout=_IMAGE_CAPTURE_DOWNLOAD_LIMITED_TIMEOUT,
                follow_redirects=True,
            )
    client = _image_download_client
    try:
        rsp = await client.get(url)
    except httpx.HTTPError:
        return None, None
    if rsp.status_code != httpx.codes.OK:
        return None, rsp.status_code
    return rsp.content, rsp.status_code


_IMAGE_CAPTURE_BOUND = False


def _image_capture_rate_pass(bot_id: int, group_id: int) -> bool:
    """每群每 bot 间隔 + 全局滑动窗口限流，避免群图洪峰打爆 work 队列。"""
    key = (int(bot_id), int(group_id))
    now = time.monotonic()
    last = _image_capture_rate_stamps.get(key)
    if last is not None and now - last < _IMAGE_CAPTURE_MIN_INTERVAL_SEC:
        return False
    window = _image_capture_global_window
    while window and now - window[0] >= _IMAGE_CAPTURE_GLOBAL_WINDOW_SEC:
        window.pop(0)
    if len(window) >= _IMAGE_CAPTURE_GLOBAL_RATE_PER_SEC:
        return False
    window.append(now)
    _image_capture_rate_stamps[key] = now
    if len(_image_capture_rate_stamps) > 8192:
        cutoff = now - 60.0
        for k in [k for k, v in _image_capture_rate_stamps.items() if v < cutoff]:
            _image_capture_rate_stamps.pop(k, None)
    return True


def image_capture_queue() -> asyncio.Queue[WorkJob]:
    global _image_capture_queue
    if _image_capture_queue is None:
        _image_capture_queue = asyncio.Queue(maxsize=_IMAGE_CAPTURE_QUEUE_MAX)
    return _image_capture_queue


def _image_capture_workers_running() -> bool:
    return bool(_image_capture_tasks) and any(not task.done() for task in _image_capture_tasks)


def normalize_image_cq_code(image_seg: MessageSegment) -> str:
    return re.sub(r"\.image,.+?\]", ".image]", str(image_seg))


def is_valid_image_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    hostname = parsed.hostname
    return parsed.scheme in {"http", "https"} and bool(hostname) and "&" not in hostname and bool(parsed.path)


def image_capture_payload(image_seg: MessageSegment) -> dict[str, str] | None:
    cq_code = normalize_image_cq_code(image_seg)
    url = str(image_seg.data.get("url") or "").strip()
    if not cq_code or not is_valid_image_http_url(url):
        return None
    return {"cq_code": cq_code, "url": url}


async def handle_image_cache_capture(payload: dict[str, object]) -> None:
    """由 work 进程下载一条图片并写入缓存。"""
    cq_code = str(payload.get("cq_code") or "").strip()
    url = str(payload.get("url") or "").strip()
    if not cq_code:
        raise ValueError("image cache capture cq_code is required")
    if not is_valid_image_http_url(url):
        raise ValueError("image cache capture url must use a valid http or HTTPS url")
    created_at = float(payload.get("created_at") or 0)
    if created_at > 0 and time.time() - created_at > _IMAGE_CAPTURE_MAX_AGE_SEC:
        log_rate_limited(
            logger,
            "info",
            "image_cache.capture.stale",
            "image cache capture skipped stale after [{}]s",
            int(time.time() - created_at),
        )
        return
    cache = await image_cache_repo.find_by_cq_code(cq_code)
    if cache is None:
        try:
            content, status = await asyncio.wait_for(_fetch_image_bytes(url), _IMAGE_CAPTURE_DOWNLOAD_BUDGET_SEC)
        except TimeoutError:
            log_rate_limited(
                logger,
                "warning",
                "image_cache.download.timeout",
                "image cache download timed out after [{}]s",
                _IMAGE_CAPTURE_DOWNLOAD_BUDGET_SEC,
            )
            return
        if content is None:
            log_rate_limited(
                logger,
                "warning",
                f"image_cache.download.{status or 'unknown'}",
                "image cache download skipped after HTTP failure status [{}]",
                status or "unknown",
            )
            return
        values = {
            "cq_code": cq_code,
            "content_hash": hashlib.sha256(content).hexdigest(),
            "blob_data": content,
            "ref_times": 1,
            "date": int(str(datetime.now().date()).replace("-", "")),
        }
        cache = ImageCache(**values) if is_mongodb_backend() else ImageCache.model_construct(**values)
        await image_cache_repo.insert(cache)
        return
    # 已有缓存：只累加 ref_times + 刷鲜日期，不重写大字段，也不再补下载
    # （补下载的"第三次后才下载"逻辑在历史里制造了 99.5% NULL 行，issue #224）
    today = int(datetime.now().date().strftime("%Y%m%d"))
    await image_cache_repo.touch(cq_code, date=today)


async def run_image_capture_consumer() -> None:
    while True:
        queue = image_capture_queue()
        first = await queue.get()
        jobs = [first]
        try:
            while len(jobs) < 64:
                try:
                    jobs.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            valid_jobs, invalid_count = normalize_work_job_batch(jobs) if is_postgresql_backend() else (jobs, 0)
            if invalid_count:
                log_rate_limited(
                    logger,
                    "warning",
                    "image_cache.capture.invalid_payload",
                    "Image cache capture discarded [{}] permanently invalid jobs",
                    invalid_count,
                )
            retry_delay = min(_IMAGE_CAPTURE_RETRY_BASE_SEC, _IMAGE_CAPTURE_RETRY_MAX_SEC)
            while valid_jobs:
                try:
                    await build_work_job_store().enqueue_many(valid_jobs)
                    break
                except InvalidWorkJobPayloadError as exc:
                    # The PG store validates at the write boundary; isolate a concurrent mutation too.
                    valid_jobs, invalid_in_batch = normalize_work_job_batch(valid_jobs)
                    if invalid_in_batch:
                        log_rate_limited(
                            logger,
                            "warning",
                            "image_cache.capture.invalid_payload",
                            "Image cache capture discarded [{}] permanently invalid jobs",
                            invalid_in_batch,
                        )
                    else:
                        log_rate_limited(
                            logger,
                            "warning",
                            "image_cache.capture.outbox_retry",
                            "Image cache capture outbox batch with [{}] jobs failed ([{}]); retrying",
                            len(valid_jobs),
                            type(exc).__name__,
                        )
                        await asyncio.sleep(retry_delay)
                        retry_delay = min(retry_delay * 2, _IMAGE_CAPTURE_RETRY_MAX_SEC)
                except Exception as exc:
                    log_rate_limited(
                        logger,
                        "warning",
                        "image_cache.capture.outbox_retry",
                        "Image cache capture outbox batch with [{}] jobs failed ([{}]); retrying",
                        len(valid_jobs),
                        type(exc).__name__,
                    )
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(retry_delay * 2, _IMAGE_CAPTURE_RETRY_MAX_SEC)
        finally:
            for _job in jobs:
                queue.task_done()


async def start_image_capture_workers() -> None:
    global _image_capture_tasks
    if _image_capture_workers_running():
        return
    await stop_image_capture_workers()
    _image_capture_tasks = [asyncio.create_task(run_image_capture_consumer(), name="image_capture_outbox_writer")]


async def stop_image_capture_workers() -> None:
    global _image_capture_tasks
    if not _image_capture_tasks:
        return
    tasks = list(_image_capture_tasks)
    _image_capture_tasks = []
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def ensure_image_capture_workers() -> None:
    bind_image_capture_lifecycle()
    if _image_capture_workers_running():
        return
    asyncio.create_task(start_image_capture_workers())


def bind_image_capture_lifecycle() -> None:
    global _IMAGE_CAPTURE_BOUND
    if _IMAGE_CAPTURE_BOUND:
        return
    _IMAGE_CAPTURE_BOUND = True
    driver = get_driver()

    @driver.on_shutdown
    async def _on_shutdown() -> None:
        await stop_image_capture_workers()
        global _image_download_client
        if _image_download_client is not None:
            await _image_download_client.aclose()
            _image_download_client = None


async def insert_image(
    image_seg: MessageSegment,
    *,
    bot_id: int = 0,
    group_id: int = 0,
    message_id: int = 0,
) -> None:
    global _image_capture_dropped, _image_capture_rate_limited
    payload = image_capture_payload(image_seg)
    if payload is None:
        return
    if not _image_capture_rate_pass(bot_id, group_id):
        _image_capture_rate_limited += 1
        if _image_capture_rate_limited == 1 or _image_capture_rate_limited % 200 == 0:
            logger.info(
                "Image cache capture was rate limited and skipped [{}] items.",
                _image_capture_rate_limited,
            )
        return
    cq_hash = hashlib.sha256(payload["cq_code"].encode()).hexdigest()[:16]
    payload["created_at"] = time.time()
    job = WorkJob.create(
        kind="image_cache.capture",
        payload=payload,
        idempotency_key=f"image_cache.capture:{int(bot_id)}:{int(group_id)}:{int(message_id)}:{cq_hash}",
    )
    ensure_image_capture_workers()
    try:
        image_capture_queue().put_nowait(job)
    except asyncio.QueueFull:
        _image_capture_dropped += 1
        if _image_capture_dropped == 1 or _image_capture_dropped % 200 == 0:
            logger.info(
                "Image cache capture queue reached maximum [{}] and dropped [{}] items.",
                _IMAGE_CAPTURE_QUEUE_MAX,
                _image_capture_dropped,
            )


def _read_cache_blob(cache: ImageCache | None) -> bytes | None:
    """优先 repo 已填充的 blob，否则读文件；迁移期旧行 blob_data 仍在 DB 时直接用。"""
    if not cache:
        return None
    if cache.blob_data:
        return cache.blob_data
    if cache.blob_path:
        return read_image_blob_at(cache.blob_path)
    return None


async def get_image(cq_code) -> bytes | None:
    """按 cq_code 取出缓存的二进制图片；没有缓存或缓存为空时返回 None。"""
    cache = await image_cache_repo.find_by_cq_code(cq_code)
    return await asyncio.to_thread(_read_cache_blob, cache)


async def bind_image_content_hash(cq_code: str, content: bytes) -> str:
    content_hash = hashlib.sha256(content).hexdigest()
    await image_cache_repo.bind_content_hash(cq_code, content_hash)
    return content_hash


async def get_image_by_content_hash(content_hash: str) -> bytes | None:
    cache = await image_cache_repo.find_by_content_hash(content_hash)
    return await asyncio.to_thread(_read_cache_blob, cache)


async def get_image_by_url(url: str) -> bytes | None:
    """按 URL 匹配完整 CQ 字符串取缓存二进制。

    缓存 ``cq_code`` 内的 URL 是 HTML entity 形态（``&amp;``），而视觉侧拿到的是解码后的
    URL，因此这里先做 html.escape 再查询。
    """
    escaped = html.escape(str(url or ""), quote=False)
    if not escaped:
        return None
    cache = await image_cache_repo.find_by_url(escaped)
    return await asyncio.to_thread(_read_cache_blob, cache)


async def get_latest_image() -> bytes | None:
    """取最近一张可发送的缓存图片。"""
    cache = await image_cache_repo.find_latest_with_blob()
    return await asyncio.to_thread(_read_cache_blob, cache)


async def get_recent_images(limit: int) -> list[tuple[str, bytes]]:
    rows = await image_cache_repo.find_recent_with_blob(limit)
    images: list[tuple[str, bytes]] = []
    for row in rows:
        data = await asyncio.to_thread(_read_cache_blob, row)
        if data:
            images.append((row.cq_code, data))
    return images


async def clear_image_cache(days: int = 5, times: int = 3):
    idate = int(str((datetime.now() - timedelta(days=days)).date()).replace("-", ""))
    await image_cache_repo.delete_old(idate)
    await image_cache_repo.delete_low_ref(times)


async def prune_image_cache(*, today: date | None = None) -> ImageCachePruneResult:
    current = today or datetime.now().date()
    single_use_before = int((current - timedelta(days=30)).strftime("%Y%m%d"))
    absolute_before = int((current - timedelta(days=90)).strftime("%Y%m%d"))
    result = await image_cache_repo.prune(
        ImageCachePrunePolicy(
            single_use_before=single_use_before,
            absolute_before=absolute_before,
            max_blob_bytes=20 * 1024**3,
            batch_size=1000,
        )
    )
    logger.info(
        "Image cache pruned [{}] rows and [{}] bytes, leaving [{}] bytes.",
        result.deleted_rows,
        result.deleted_blob_bytes,
        result.remaining_blob_bytes,
    )
    return result


async def reset_image_cache_runtime_state_for_tests() -> None:
    global _image_capture_queue, _image_capture_dropped
    await stop_image_capture_workers()
    _image_capture_queue = None
    _image_capture_dropped = 0


if __name__ == "__main__":
    asyncio.run(clear_image_cache(5, 3))

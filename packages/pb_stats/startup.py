from nonebot import get_driver, logger
from nonebot_plugin_apscheduler import scheduler

from pallas.api.logging import register_plugin_startup_ready
from pallas.product.community_stats.scheduler import start_community_stats_reporter
from pallas.product.control_plane.bootstrap_client import (
    ensure_control_plane_bootstrap,
    renew_control_plane_bootstrap_if_due,
)
from pallas.product.corpus.enroll import ensure_corpus_community_enrolled

driver = get_driver()


@driver.on_startup
async def pb_stats_startup() -> None:
    try:
        await ensure_control_plane_bootstrap()
    except Exception as e:
        logger.warning("control_plane bootstrap: startup failed: {}", e)
    scheduler.add_job(
        renew_control_plane_bootstrap_if_due,
        trigger="interval",
        seconds=30,
        id="control_plane_bootstrap_refresh",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=30,
    )
    try:
        await ensure_corpus_community_enrolled()
    except Exception as e:
        logger.warning("corpus enroll: startup failed: {}", e)
    try:
        await start_community_stats_reporter()
        register_plugin_startup_ready("pb_stats", detail="社区统计周期上报已调度")
    except Exception as e:
        logger.warning("pb_stats: startup failed: {}", e)

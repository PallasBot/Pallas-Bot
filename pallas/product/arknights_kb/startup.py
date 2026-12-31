"""主进程定期检查已启用的数据包。"""

from __future__ import annotations

from nonebot import get_driver, logger

from pallas.core.foundation.startup_report import register_startup_scheduled

_HOOK_REGISTERED = False


def register_arknights_kb_startup_hook() -> None:
    global _HOOK_REGISTERED
    if _HOOK_REGISTERED:
        return
    driver = get_driver()

    @driver.on_startup
    async def schedule_arknights_kb_on_startup() -> None:
        from nonebot_plugin_apscheduler import scheduler

        scheduler.add_job(check_updates, "interval", minutes=5, id="pallas_data_packs", replace_existing=True)
        register_startup_scheduled("数据包自动更新")
        await check_updates()

    _HOOK_REGISTERED = True


async def check_updates() -> None:
    from .packs import manager

    try:
        manager.schedule(automatic=True)
    except (OSError, ValueError) as exc:
        logger.warning("读取数据包配置失败 [{}]", type(exc).__name__)

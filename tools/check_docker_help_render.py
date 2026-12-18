"""Render the stock help menu in the built Docker image without Pillow fallback."""

import asyncio
import io
from unittest.mock import patch

import nonebot
from PIL import Image


async def check_help_render() -> None:
    from nonebot_plugin_htmlrender.render import shutdown_render

    from packages.help.menu_rows import HelpMenuRow
    from packages.help.renderer import render_plugin_menu_to_image

    help_plugin = nonebot.get_plugin("help")
    if help_plugin is None:
        raise RuntimeError("Could not load the help plugin")

    rows = [HelpMenuRow(1, help_plugin, "牛牛帮助", "查看插件和命令", True)]
    try:
        with patch(
            "packages.help.draw_plugin_menu.draw_plugin_menu_image",
            side_effect=AssertionError("The Docker help menu did not use the HTML renderer"),
        ):
            result = await render_plugin_menu_to_image(rows, show_ignored=False)
        with Image.open(io.BytesIO(result)) as image:
            image.load()
            if image.width < 500 or image.height < 100:
                raise AssertionError(f"Invalid help image size: {image.size}")
            print(f"Rendered HTML help menu: {image.format}, {image.width}x{image.height}")
    finally:
        await shutdown_render()


def main() -> None:
    from pallas.core.foundation.config.repo_settings import apply_repo_settings_to_environ

    apply_repo_settings_to_environ()
    nonebot.init()
    if nonebot.load_plugin("packages.help") is None:
        raise RuntimeError("Could not load packages.help")
    asyncio.run(check_help_render())


if __name__ == "__main__":
    main()

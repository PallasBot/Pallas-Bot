import threading
from unittest.mock import AsyncMock

import pytest
from PIL import Image


@pytest.mark.asyncio
async def test_html_help_encodes_off_loop_and_reuses_cache(monkeypatch, tmp_path):
    from packages.help import html_renderer, renderer

    loop_thread = threading.get_ident()
    png = renderer._png_bytes(Image.new("RGBA", (16, 16)))
    render = AsyncMock(return_value=png)
    monkeypatch.setattr(html_renderer, "render_help_template", render)
    monkeypatch.setattr(renderer, "get_cache_path", lambda *args: tmp_path / "help.png")
    encode = renderer.encode_help_image_for_send

    def checked_encode(image):
        assert threading.get_ident() != loop_thread
        return encode(image)

    monkeypatch.setattr(renderer, "encode_help_image_for_send", checked_encode)
    for _ in range(2):
        assert await renderer.render_help_html_image_bytes("menu", {}, group_id=42, style_name="test") == png
    render.assert_awaited_once()

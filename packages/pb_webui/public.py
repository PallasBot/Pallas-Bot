"""将构建产物挂到 webui_public_path()（默认 public-react）；子路径为文件时直出，否则回退 SPA。"""

from __future__ import annotations

import posixpath
import re
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import anyio
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from nonebot import logger
from starlette import status

from packages.pb_webui.asset_thumbnails import AssetThumbnailCache, requested_thumbnail_size
from packages.pb_webui.data_dir import pb_webui_data_dir
from packages.pb_webui.misans import FONT_NAME, available
from packages.pb_webui.static_encoding import dist_file_response, is_sidecar
from pallas.console.webui.console_login import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SEC,
    install_pallas_http_request_context_middleware,
    verify_session_token,
)

if TYPE_CHECKING:
    from .config import Config

_HASHED_ASSET_RE = re.compile(r"-[A-Za-z0-9_-]{8,}\.[A-Za-z0-9]+$")


class _CachedStaticFiles(StaticFiles):
    def __init__(self, *args: Any, cache_control: str = "public, max-age=3600", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.cache_control = cache_control

    async def get_response(self, path: str, scope: Any) -> Any:
        response = await super().get_response(path, scope)
        if response.status_code < 400:
            response.headers.setdefault("Cache-Control", self.cache_control)
        return response


class _ThumbnailStaticFiles(_CachedStaticFiles):
    def __init__(self, *args: Any, thumbnails: AssetThumbnailCache, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.thumbnails = thumbnails

    async def get_response(self, path: str, scope: Any) -> Any:
        request = Request(scope)
        size = requested_thumbnail_size(request)
        # 只在现有视觉资源范围内走同一 StaticFiles 安全路径解析；其他请求不受影响。
        if (
            size is not None
            and request.method in {"GET", "HEAD"}
            and Path(path).parts[:1]
            in {
                ("cover",),
                ("icon",),
                ("avatar",),
            }
        ):
            try:
                full_path, info = await anyio.to_thread.run_sync(self.lookup_path, path)
            except (OSError, ValueError):
                # 由原 StaticFiles 处理相同的路径和异常。
                return await super().get_response(path, scope)
            if info is not None and S_ISREG(info.st_mode):
                response = await self.thumbnails.response(request, Path(full_path), size)
                if response is not None:
                    return response
        return await super().get_response(path, scope)


def _static_file_response(request: Request, path: Path, *, request_path: str) -> Response:
    headers: dict[str, str] = {}
    normalized = request_path.lstrip("/")
    if normalized.startswith("assets/") and _HASHED_ASSET_RE.search(path.name):
        headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif normalized.startswith(("assets/", "_pallas_ui/")):
        headers["Cache-Control"] = "public, max-age=3600"
    return dist_file_response(request, path, headers=headers)


_PLACEHOLDER_HTML = """\
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8" />
  <title>Pallas-Bot 控制台</title>
</head>
<body style="font-family: system-ui, sans-serif; padding: 2rem">
  <h1>Pallas-Bot 控制台</h1>
  <p>尚未部署前端资源。请将构建产物放入 <code>data/pb_webui/public-react</code>（默认 React）
  或 <code>data/pb_webui/public</code>（Vue），
  或设置 <code>pallas_webui_dist_zip_url</code> 为 dist 的 zip 直链，由插件在启动时自动解压。</p>
  <p>API 探测请访问 <a href="api/health">api/health</a>（相对本页，即
  控制台基址 + <code>/api/health</code>)。</p>
  </body>
</html>
"""


def register_routes(
    app,
    *,
    public_dir: Path,
    base: str,
    plugin_config: Config,
) -> None:
    install_pallas_http_request_context_middleware(app)
    base = (base or "/pallas").strip()
    if not base.startswith("/"):
        base = "/" + base
    base = base.rstrip("/")

    def dev_mode_active() -> bool:
        return bool(getattr(plugin_config, "pallas_webui_dev_mode", False))

    root_resolved = public_dir.resolve()
    legacy_page_cookie = "pallas_webui_page_token"

    def _is_token_valid(token: str | None) -> bool:
        return bool((token or "").strip()) and verify_session_token(token)

    def _request_token(request: Request, query_token: str | None) -> str:
        c = (request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
        if c:
            return c
        return (query_token or request.cookies.get(legacy_page_cookie) or "").strip()

    def _refresh_page_cookie(response: Response, request: Request, token: str) -> None:
        if not verify_session_token(token):
            return
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SEC,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
            path="/",
        )

    def _login_redirect(next_path: str, *, reason: str = "") -> RedirectResponse:
        encoded_next = quote(next_path, safe="/?=&-_.~")
        if reason:
            encoded_reason = quote(reason, safe="")
            return RedirectResponse(url=f"{base}/login?next={encoded_next}&reason={encoded_reason}", status_code=307)
        return RedirectResponse(url=f"{base}/login?next={encoded_next}", status_code=307)

    def _pick_static_target(raw_path: str) -> Path | None:
        """同步 IO：在 root_resolved 内挑选要响应的静态文件；越界一律返回 None。"""
        normalized = posixpath.normpath("/" + raw_path).lstrip("/")
        try:
            candidate = (public_dir / normalized).resolve()
        except (OSError, RuntimeError):
            return None
        try:
            candidate.relative_to(root_resolved)
        except ValueError:
            return None
        if candidate.is_file():
            return candidate
        if candidate.is_dir():
            inner = candidate / "index.html"
            if inner.is_file():
                return inner
        return None

    def _pick_index_fallback() -> Path | None:
        idx = public_dir / "index.html"
        return idx if idx.is_file() else None

    router = APIRouter()

    shared_pallas_ui_dir = Path(__file__).resolve().parent.parent / "pb_protocol" / "web" / "static" / "pallas_ui"
    # 须在 warm_plugin_store_assets 之前挂载：目录可能尚未存在，否则 SPA catch-all 会吞掉图片 URL。
    data_dir = pb_webui_data_dir(create=True)
    plugin_store_assets_dir = data_dir / "store-assets"
    thumbnails = AssetThumbnailCache(data_dir / "asset-thumbnails")
    plugin_store_assets_dir.mkdir(parents=True, exist_ok=True)
    use_priest_avatar = shared_pallas_ui_dir.is_dir()

    font = data_dir / "fonts/misans" / FONT_NAME

    @router.get(f"{base}/fonts/misans/font.css", include_in_schema=False)
    def misans_styles() -> Response:
        css = (
            '@font-face{font-family:"Pallas MiSans";'
            f'src:url("./{FONT_NAME}") format("truetype");'
            "font-weight:150 700;font-style:normal;font-display:swap}"
        )
        return Response(
            css if available(data_dir) else "", media_type="text/css", headers={"Cache-Control": "no-cache"}
        )

    @router.get(f"{base}/fonts/misans/{FONT_NAME}", include_in_schema=False)
    def misans_font() -> FileResponse:
        if not available(data_dir):
            raise HTTPException(status_code=404, headers={"Cache-Control": "no-store"})
        return FileResponse(
            font, media_type="font/ttf", headers={"Cache-Control": "public, max-age=31536000, immutable"}
        )

    def _spa_file_response(request: Request, path: Path) -> Response:
        return dist_file_response(
            request,
            path,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"},
            allow_not_modified=False,
        )

    def _spa_index_response(request: Request) -> Response:
        idx = public_dir / "index.html"
        if idx.is_file():
            return _spa_file_response(request, idx)
        logger.warning(
            "[WebUI] 未找到 {}，可设置 pallas_webui_dist_zip_url 或手动放置构建产物。",
            public_dir / "index.html",
        )
        return HTMLResponse(
            content=_PLACEHOLDER_HTML,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    @router.get(f"{base}/login", include_in_schema=False, response_model=None)
    async def _login(request: Request) -> Response:
        """鉴权豁免：出 SPA（React LoginPage）；登录走 POST /api/auth/login。"""
        return _spa_index_response(request)

    @router.post(f"{base}/logout", include_in_schema=False, response_model=None)
    async def _logout() -> RedirectResponse:
        response = RedirectResponse(url=f"{base}/login", status_code=303)
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        response.delete_cookie(key=legacy_page_cookie, path=base or "/")
        return response

    @router.get(f"{base}/plugin-assets/{{plugin_id}}/{{asset_path:path}}", include_in_schema=False, response_model=None)
    async def _plugin_package_asset(request: Request, plugin_id: str, asset_path: str) -> Response:
        from pallas.console.webui.plugin_package_assets import resolve_plugin_package_asset_file

        path = await anyio.to_thread.run_sync(resolve_plugin_package_asset_file, plugin_id, asset_path)
        if path is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="asset not found")
        if (size := requested_thumbnail_size(request)) is not None:
            thumbnail = await thumbnails.response(request, path, size)
            if thumbnail is not None:
                return thumbnail
        response = FileResponse(path)
        response.headers.setdefault("Cache-Control", "public, max-age=3600")
        return response

    @router.get(
        f"{base}",
        include_in_schema=False,
        response_model=None,
    )
    async def _trailing() -> RedirectResponse:  # pragma: no cover - 路由注册
        return RedirectResponse(url=f"{base}/", status_code=307)

    @router.get(f"{base}/", include_in_schema=False, response_model=None)
    async def _index(request: Request, token: str | None = Query(default=None)) -> Response:
        got = ""
        if not dev_mode_active():
            got = _request_token(request, token)
            if not got:
                return _login_redirect(str(request.url.path))
            if not _is_token_valid(got):
                return _login_redirect(
                    str(request.url.path),
                    reason="未登录或会话已失效，请重新登录",
                )
        idx = public_dir / "index.html"
        if idx.is_file():
            response = _spa_file_response(request, idx)
            if got and _is_token_valid(got):
                _refresh_page_cookie(response, request, got)
            return response
        logger.warning(
            "[WebUI] 未找到 {}，可设置 pallas_webui_dist_zip_url 或手动放置构建产物。",
            public_dir / "index.html",
        )
        return HTMLResponse(
            content=_PLACEHOLDER_HTML,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    @router.get(f"{base}/favicon.ico", include_in_schema=False, response_model=None)
    async def _favicon() -> FileResponse:
        ico = public_dir / "favicon.ico"
        if not ico.is_file():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no favicon")
        response = FileResponse(ico)
        response.headers.setdefault("Cache-Control", "public, max-age=86400")
        return response

    readme_brand_avatar = Path(__file__).resolve().parent / "static" / "brand-avatar.png"

    @router.get(f"{base}/assets/brand-avatar.png", include_in_schema=False, response_model=None)
    async def _readme_brand_avatar() -> FileResponse:
        avatar = readme_brand_avatar if readme_brand_avatar.is_file() else None
        if avatar is None:
            fallback = public_dir / "assets" / "brand-avatar.png"
            avatar = fallback if fallback.is_file() else None
        if avatar is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="brand avatar not found")
        response = FileResponse(avatar)
        response.headers.setdefault("Cache-Control", "public, max-age=86400")
        return response

    @router.get(
        f"{base}/" + "{path:path}",
        include_in_schema=False,
        response_model=None,
    )
    async def _static_or_spa(
        request: Request,
        path: str,
        token: str | None = Query(default=None),
    ) -> Response:
        if path == "api" or path.startswith("api/"):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"JSON 接口请使用 {base}/api/，勿走静态 catch-all",
            )
        if is_sidecar(Path(path)):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="asset not found")
        target = _pick_static_target(path)
        if target is not None:
            if is_sidecar(target):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="asset not found")
            if target.suffix.lower() == ".html":
                if dev_mode_active():
                    return _spa_file_response(request, target)
                got = _request_token(request, token)
                if _is_token_valid(got):
                    response = _spa_file_response(request, target)
                    _refresh_page_cookie(response, request, got)
                    return response
                return _login_redirect(f"{base}/{path}", reason="请先登录后再访问页面")
            return _static_file_response(request, target, request_path=path)
        fallback = _pick_index_fallback()
        if fallback is not None:
            if dev_mode_active():
                return _spa_file_response(request, fallback)
            got = _request_token(request, token)
            if _is_token_valid(got):
                response = _spa_file_response(request, fallback)
                _refresh_page_cookie(response, request, got)
                return response
            return _login_redirect(f"{base}/{path}", reason="请先登录后再访问页面")
        return HTMLResponse(
            content=_PLACEHOLDER_HTML,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    if use_priest_avatar:
        app.mount(
            f"{base}/_pallas_ui",
            _CachedStaticFiles(directory=str(shared_pallas_ui_dir)),
            name="pallas_webui_pallas_ui",
        )

    app.mount(
        f"{base}/store-assets",
        _ThumbnailStaticFiles(directory=str(plugin_store_assets_dir), thumbnails=thumbnails),
        name="pallas_webui_store_assets",
    )

    app.include_router(router)

"""HTTP representation negotiation for the WebUI dist (not API payloads)."""

from __future__ import annotations

import re
import zlib
from email.utils import parsedate_to_datetime
from mimetypes import guess_type
from operator import itemgetter
from stat import S_ISREG
from typing import TYPE_CHECKING, cast

from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.middleware.gzip import GZipMiddleware

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

    from fastapi import Request
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

_COMPRESSIBLE = frozenset({
    ".js",
    ".mjs",
    ".cjs",
    ".css",
    ".html",
    ".htm",
    ".json",
    ".svg",
    ".txt",
    ".xml",
    ".wasm",
    ".map",
    ".webmanifest",
})
_ENCODINGS = (("br", ".br"), ("gzip", ".gz"))
_Q_VALUE = re.compile(r"(?:0(?:\.\d{0,3})?|1(?:\.0{0,3})?)\Z")
_NEGOTIATED = "pallas.dist_negotiated"
_ORIGINAL_SEND = "pallas.dist_original_send"


def is_compressible(path: Path) -> bool:
    return path.suffix.lower() in _COMPRESSIBLE


def is_sidecar(path: Path) -> bool:
    return path.suffix.lower() in {".br", ".gz"} and is_compressible(path.with_suffix(""))


def accepted_encodings(values: list[str]) -> dict[str, float]:
    quality: dict[str, float] = {}
    for value in values:
        for item in value.split(","):
            name, _, parameters = item.strip().partition(";")
            name = name.strip().lower()
            if name not in {"br", "gzip", "identity", "*"}:
                continue
            weight = 1.0
            if parameters:
                key, eq, value = parameters.partition("=")
                value = value.strip()
                weight = float(value) if eq and key.strip().lower() == "q" and _Q_VALUE.fullmatch(value) else 0.0
            # Duplicate declarations are ambiguous; honor the most restrictive value.
            quality[name] = min(quality.get(name, 1.0), weight)
    return quality


class DistAwareGZipMiddleware:
    """Leave an already-negotiated dist response alone, even when it is identity."""

    def __init__(self, app: ASGIApp, minimum_size: int = 1024, compresslevel: int = 6) -> None:
        self.app = app
        self.gzip = GZipMiddleware(self._dispatch, minimum_size=minimum_size, compresslevel=compresslevel)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        await self.gzip({**scope, _ORIGINAL_SEND: send}, receive, send)

    async def _dispatch(self, scope: Scope, receive: Receive, send: Send) -> None:
        original_send = cast("Send", scope.pop(_ORIGINAL_SEND))

        async def dispatch(message: Message) -> None:
            if scope.get(_NEGOTIATED):
                await original_send(message)
            else:
                await send(message)

        await self.app(scope, receive, dispatch)


class _EncodedFileResponse(FileResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # If identity is forbidden a Range client can get a full encoded object.
        # Don't send partial compressed streams or compare them with raw ranges.
        raw_headers = [(k, v) for k, v in scope["headers"] if k not in {b"range", b"if-range"}]
        await super().__call__({**scope, "headers": raw_headers}, receive, send)


def _gzip_stream(source: Path) -> Iterator[bytes]:
    compressor = zlib.compressobj(6, zlib.DEFLATED, 31)
    with source.open("rb") as handle:
        for chunk in iter(lambda: handle.read(64 * 1024), b""):
            if packed := compressor.compress(chunk):
                yield packed
    yield compressor.flush()


def _not_modified(request: Request, response: Response, *, dynamic: bool = False) -> bool:
    if tags := request.headers.get("if-none-match"):
        return tags.strip() == "*" or response.headers["ETag"].removeprefix("W/") in {
            tag.strip().removeprefix("W/") for tag in tags.split(",")
        }
    if not dynamic and (since := request.headers.get("if-modified-since")):
        try:
            lhs = parsedate_to_datetime(since)
            rhs = parsedate_to_datetime(response.headers["Last-Modified"])
            return lhs >= rhs
        except (IndexError, OverflowError, TypeError, ValueError):
            pass
    return False


def dist_file_response(
    request: Request,
    source: Path,
    *,
    headers: Mapping[str, str] | None = None,
    allow_not_modified: bool = True,
) -> Response:
    if not is_compressible(source):
        return FileResponse(source, headers=headers)

    request.scope[_NEGOTIATED] = True
    headers = {**(headers or {}), "Vary": "Accept-Encoding"}
    quality = accepted_encodings(request.headers.getlist("accept-encoding"))
    wildcard = quality.get("*")
    # Implicit identity is the fallback, unless all unspecified encodings are rejected.
    identity = quality.get("identity", 0.0 if wildcard == 0 else 0.001)
    source_stat = source.stat()
    options = []

    if "range" not in request.headers or identity == 0:
        for encoding, suffix in _ENCODINGS:
            weight = quality.get(encoding, wildcard or 0.0)
            if weight <= 0:
                continue
            packed = source.with_name(source.name + suffix)
            try:
                stat = packed.lstat()
            except OSError:
                continue
            # No symlinks or bogus/ineffective sidecars. ZIP extraction can vary file
            # timestamps by seconds, so tolerate a small extraction-order difference.
            if not S_ISREG(stat.st_mode) or not 0 < stat.st_size < source_stat.st_size:
                continue
            if stat.st_mtime + 2 < source_stat.st_mtime:
                continue
            options.append((weight, encoding, packed, stat))

    selected = max(options, key=itemgetter(0), default=None)
    dynamic = False
    if selected is not None and selected[0] >= identity:
        _, encoding, path, stat = selected
        headers["Content-Encoding"] = encoding
        headers["Accept-Ranges"] = "none"
        response = _EncodedFileResponse(
            path,
            headers=headers,
            stat_result=stat,
            media_type=guess_type(source.name)[0] or "application/octet-stream",
        )
        etag = response.headers["ETag"].strip('"')
        response.headers["ETag"] = f'"{etag}-{encoding}"'
    elif (
        request.method in {"GET", "HEAD"}
        and "range" not in request.headers
        and source_stat.st_size >= 1024
        and quality.get("gzip", wildcard or 0.0) > 0
        and quality.get("gzip", wildcard or 0.0) >= identity
    ):
        # Old WebUI archives have no precompressed files. Retain gzip for these
        # clients, with a representation-specific validator and no second middleware pass.
        dynamic = True
        raw = FileResponse(source, headers=headers, stat_result=source_stat)
        encoded_headers = dict(raw.headers)
        encoded_headers.pop("content-length", None)
        raw_etag = raw.headers["ETag"].strip('"')
        encoded_headers.update({
            "etag": f'W/"{raw_etag}-dynamic-gzip"',
            "content-encoding": "gzip",
            "accept-ranges": "none",
        })
        if request.method == "HEAD":
            response = Response(headers=encoded_headers)
            if "content-length" in response.headers:
                del response.headers["content-length"]
        else:
            response = StreamingResponse(_gzip_stream(source), headers=encoded_headers)
    elif identity > 0:
        response = FileResponse(source, headers=headers, stat_result=source_stat)
    else:
        return Response(status_code=406, headers={"Vary": "Accept-Encoding", "Cache-Control": "no-store"})

    if allow_not_modified and _not_modified(request, response, dynamic=dynamic):
        retained = {"etag", "cache-control", "vary", "last-modified"}
        return Response(status_code=304, headers={k: v for k, v in response.headers.items() if k in retained})
    return response

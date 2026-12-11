"""Expose only bounded conversion requests through the public proxy."""

import io
import zipfile
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler

from fastapi import HTTPException
from starlette.responses import JSONResponse


_WEB_PATH = "/markitdown"
_CONVERSIONS = {
    "/api/convert", "/api/convert/zip", "/api/convert/url", "/api/convert/url-batch",
    "/api/crawl/discover", "/api/gdrive/upload",
}
_UPLOADS = {"/api/convert", "/api/convert/zip"}
_FILE_LIMIT = 54 * 1024 * 1024
_SMALL_LIMIT = 2 * 1024 * 1024


class PublicConversionGuard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if path.startswith(_WEB_PATH + "/"):
            scope = dict(scope, path=path[len(_WEB_PATH):])
            path = scope["path"]
        method = scope["method"]
        if not (
            (path == "/api/health" and method in {"GET", "HEAD", "OPTIONS"})
            or (path in _CONVERSIONS and method in {"POST", "OPTIONS"})
        ):
            await JSONResponse({"detail": "변환 API 경로를 찾을 수 없습니다."}, status_code=404)(scope, receive, send)
            return

        limit = _FILE_LIMIT if path in _UPLOADS else _SMALL_LIMIT
        too_large = "요청 파일의 합계가 변환 서버의 용량 한도를 넘었습니다."
        length = dict(scope["headers"]).get(b"content-length")
        if length and (not length.isdigit() or int(length) > limit):
            await JSONResponse({"detail": too_large}, status_code=413)(scope, receive, send)
            return

        received = 0

        async def bounded_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(413, too_large)
            return message

        await self.app(scope, bounded_receive, send)


def validate_document_archive(data: bytes) -> None:
    if not data.startswith(b"PK"):
        return
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = archive.infolist()
        if len(members) > 10000 or sum(member.file_size for member in members) > 128 * 1024 * 1024:
            raise ValueError("문서 내부 압축을 풀 때 허용 크기를 초과합니다.")


class GoogleScriptRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        url = urlsplit(new_url)
        allowed = (
            (url.hostname == "script.google.com" and url.path.startswith("/macros/"))
            or (url.hostname == "script.googleusercontent.com" and url.path == "/macros/echo")
        )
        if not allowed or url.scheme != "https" or url.port is not None or url.username is not None:
            raise ValueError("Google Apps Script의 공식 주소로만 이동할 수 있습니다.")
        return super().redirect_request(request, fp, code, message, headers, new_url)

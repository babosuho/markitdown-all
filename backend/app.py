"""
FastAPI Server for All-to-Markdown
Provides endpoints for document conversion, ZIP packaging, and static UI serving.
Supports Multimodal Gemini Vision AI for image-heavy slide decks and PDFs.
"""
import io
import json
import logging
import os
import ssl
import urllib.request
import zipfile
from urllib.parse import urlsplit
from typing import List, Optional
from concurrent.futures import ThreadPoolExecutor

from pydantic import BaseModel
from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from markitdown import StreamInfo

from backend.parsers.smart_router import SmartRouter, ConversionResult
from backend.parsers.threads_reader import is_threads_url, threads_to_markdown
from backend.parsers.web import fetch_public_page
from backend.public_guard import GoogleScriptRedirect, PublicConversionGuard, validate_document_archive

PUBLIC_MODE = os.environ.get("MARKITDOWN_PUBLIC") == "1"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("app")

app = FastAPI(
    title="All-to-Markdown API",
    description="Intelligent multi-format document to Markdown converter for Obsidian and AI pipelines with Vision AI",
    version="1.1.0"
)

if PUBLIC_MODE:
    app.add_middleware(PublicConversionGuard)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://markitdown-all.pages.dev"] if PUBLIC_MODE else ["*"],
    allow_origin_regex=r"https://[a-z0-9-]+\.markitdown-all\.pages\.dev" if PUBLIC_MODE else None,
    allow_methods=["GET", "POST"] if PUBLIC_MODE else ["*"],
    allow_headers=["Content-Type", "X-Gemini-API-Key"] if PUBLIC_MODE else ["*"],
)

router = SmartRouter()
thread_pool = ThreadPoolExecutor(max_workers=4)


def get_default_api_key() -> str:
    """Retrieve the default key in local mode only."""
    if PUBLIC_MODE:
        return ""
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass

    for k, v in os.environ.items():
        clean_k = k.strip().upper()
        if clean_k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_KEY") and v and v.strip():
            return v.strip().strip("'\"")
    return ""


def _process_single_file(
    file_bytes: bytes,
    filename: str,
    enable_frontmatter: bool,
    tags: Optional[List[str]],
    use_vision: bool = False,
    api_key: Optional[str] = None,
) -> ConversionResult:
    if PUBLIC_MODE:
        try:
            validate_document_archive(file_bytes)
        except (ValueError, zipfile.BadZipFile) as exc:
            return ConversionResult(filename, "", 0, 0, "Upload validation", False, str(exc))
    return router.convert_file(
        source=file_bytes,
        filename=filename,
        enable_frontmatter=enable_frontmatter,
        frontmatter_tags=tags,
        use_vision=use_vision and (not PUBLIC_MODE or bool(api_key)),
        gemini_api_key=api_key or get_default_api_key(),
    )


@app.get("/api/health")
def health_check():
    default_key = get_default_api_key()
    return {
        "status": "healthy",
        "service": "All-to-Markdown",
        "version": "1.1.0",
        "vision_ai_available": True,
        "has_default_api_key": bool(default_key),
        "supported_extensions": list(router.OFFICE_EXTENSIONS | router.HWPX_EXTENSIONS | router.TEXT_EXTENSIONS),
    }


@app.post("/api/convert")
async def convert_documents(
    files: List[UploadFile] = File(...),
    enable_frontmatter: bool = Form(True),
    tags: Optional[str] = Form(None),
    use_vision: bool = Form(False),
    api_key: Optional[str] = Form(None),
    x_gemini_api_key: Optional[str] = Header(None),
):
    """
    Convert single or multiple uploaded files to Markdown.
    Supports Vision AI when use_vision is True and Gemini API key is provided.
    """
    if not files:
        raise HTTPException(status_code=400, detail="업로드된 파일이 없습니다.")

    parsed_tags = [t.strip() for t in tags.split(",")] if tags else None
    effective_api_key = api_key or x_gemini_api_key or get_default_api_key()

    # Read all files into memory
    file_payloads = []
    for f in files:
        content = await f.read()
        file_payloads.append((content, f.filename or "document"))

    # Convert concurrently
    futures = [
        thread_pool.submit(
            _process_single_file,
            content,
            fname,
            enable_frontmatter,
            parsed_tags,
            use_vision,
            effective_api_key,
        )
        for content, fname in file_payloads
    ]
    results = [f.result() for f in futures]

    output_list = []
    success_count = 0
    failed_count = 0

    for r in results:
        if r.success:
            success_count += 1
        else:
            failed_count += 1

        md_name = os.path.splitext(r.filename)[0] + ".md"
        output_list.append({
            "filename": r.filename,
            "md_filename": md_name,
            "markdown": r.markdown,
            "char_count": r.char_count,
            "line_count": r.line_count,
            "parser_used": r.parser_used,
            "success": r.success,
            "error": r.error,
        })

    return {
        "total": len(output_list),
        "success_count": success_count,
        "failed_count": failed_count,
        "results": output_list,
    }


@app.post("/api/convert/zip")
async def convert_and_download_zip(
    files: List[UploadFile] = File(...),
    enable_frontmatter: bool = Form(True),
    tags: Optional[str] = Form(None),
    use_vision: bool = Form(False),
    api_key: Optional[str] = Form(None),
    x_gemini_api_key: Optional[str] = Header(None),
):
    """
    Convert multiple files and directly download as a single ZIP archive.
    """
    if not files:
        raise HTTPException(status_code=400, detail="업로드된 파일이 없습니다.")

    parsed_tags = [t.strip() for t in tags.split(",")] if tags else None
    effective_api_key = api_key or x_gemini_api_key or get_default_api_key()

    file_payloads = []
    for f in files:
        content = await f.read()
        file_payloads.append((content, f.filename or "document"))

    futures = [
        thread_pool.submit(
            _process_single_file,
            content,
            fname,
            enable_frontmatter,
            parsed_tags,
            use_vision,
            effective_api_key,
        )
        for content, fname in file_payloads
    ]
    results = [f.result() for f in futures]

    # Create ZIP in-memory
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as z:
        for r in results:
            if r.success and r.markdown:
                md_name = os.path.splitext(r.filename)[0] + ".md"
                z.writestr(md_name, r.markdown.encode("utf-8"))

    zip_buffer.seek(0)
    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="all-converted-markdown.zip"'},
    )


class GDriveUploadRequest(BaseModel):
    webhook_url: str
    filename: str
    markdown: str
    subfolder: Optional[str] = None


@app.post("/api/gdrive/upload")
def upload_to_gdrive(req: GDriveUploadRequest):
    """
    Proxy upload to Google Apps Script webhook to bypass browser CORS redirects.
    Supports subfolder organization for batch-converted documents.
    """
    try:
        endpoint = urlsplit(req.webhook_url)
        valid = (
            endpoint.scheme == "https" and endpoint.hostname == "script.google.com"
            and endpoint.port is None and endpoint.username is None
            and endpoint.path.startswith("/macros/") and endpoint.path.endswith("/exec")
        )
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(status_code=400, detail="올바른 Google Apps Script URL이 아닙니다.")

    payload = {"filename": req.filename, "markdown": req.markdown}
    if req.subfolder:
        payload["subfolder"] = req.subfolder

    data = json.dumps(payload).encode("utf-8")
    req_obj = urllib.request.Request(
        req.webhook_url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "All-to-Markdown-Converter"},
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), GoogleScriptRedirect())
        with opener.open(req_obj, timeout=15) as response:
            res_body = response.read(65536).decode("utf-8")
            try:
                parsed = json.loads(res_body)
                if parsed.get("status") == "error":
                    raise HTTPException(status_code=500, detail=parsed.get("message", "구글 드라이브 스크립트 실행 오류"))
                return parsed
            except json.JSONDecodeError:
                return {"status": "success", "raw": res_body}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"구글 드라이브 전송 실패: {str(e)}")


class UrlConvertRequest(BaseModel):
    url: str
    enable_frontmatter: bool = True
    tags: Optional[str] = None
    crawl_subpages: bool = False
    max_pages: int = 10


def _convert_single_url(target_url: str, enable_frontmatter: bool = True, tags: Optional[str] = None) -> dict:
    from urllib.parse import urlparse
    from backend.parsers.markdown_cleaner import MarkdownCleaner

    target_url = target_url.strip()
    if not target_url.startswith("http://") and not target_url.startswith("https://"):
        target_url = "https://" + target_url

    domain = "webpage"
    parser_name = "MarkItDown Web Reader"
    try:
        parsed_url = urlparse(target_url)
        domain = parsed_url.hostname or domain
        if is_threads_url(target_url):
            parser_name = "Threads"
            page_title, raw_markdown = threads_to_markdown(target_url)
        else:
            engine = router.markitdown_parser.md_engine
            if PUBLIC_MODE:
                page = fetch_public_page(target_url)
                filename = os.path.basename(urlsplit(page.url).path) or None
                info = StreamInfo(filename=filename, mimetype=page.content_type.split(";", 1)[0] or None)
                result = engine.convert_stream(io.BytesIO(page.content), stream_info=info)
            else:
                result = engine.convert_url(target_url)
            raw_markdown = result.text_content or ""
            page_title = getattr(result, "title", None) or domain

        if not page_title or page_title.strip() == "":
            path_slug = parsed_url.path.strip("/").replace("/", "_")
            page_title = f"{domain}_{path_slug}" if path_slug else domain

        # Clean title for safe filename
        safe_title = "".join(c for c in page_title if c.isalnum() or c in (" ", "_", "-", ".", "(", ")")).strip()
        if not safe_title:
            safe_title = domain
        safe_title = safe_title[:60]
        md_filename = f"{safe_title}.md"

        # Tags
        parsed_tags = [t.strip() for t in tags.split(",")] if tags else ["web-article", "all-to-markdown"]

        # Clean markdown & add Obsidian YAML frontmatter
        cleaned_body = MarkdownCleaner.clean(raw_markdown)
        if not cleaned_body.strip():
            raise ValueError("웹페이지 본문을 가져오지 못했습니다. 원문 텍스트를 파일로 저장한 뒤 파일 변환을 사용해 주세요.")
        if enable_frontmatter:
            cleaned = MarkdownCleaner.add_frontmatter(
                cleaned_body,
                filename=md_filename,
                tags=parsed_tags,
                extra_meta={"source_url": target_url, "parser": parser_name},
            )
        else:
            cleaned = cleaned_body

        line_count = len(cleaned.splitlines())
        char_count = len(cleaned)

        return {
            "filename": f"URL: {target_url}",
            "md_filename": md_filename,
            "markdown": cleaned,
            "char_count": char_count,
            "line_count": line_count,
            "parser_used": parser_name,
            "success": True,
            "error": None,
            "source_url": target_url,
        }
    except Exception as e:
        return {
            "filename": f"URL: {target_url}",
            "md_filename": f"{domain}_error.md",
            "markdown": "",
            "char_count": 0,
            "line_count": 0,
            "parser_used": parser_name,
            "success": False,
            "error": str(e) if isinstance(e, ValueError) else "웹페이지 본문을 변환하지 못했습니다.",
            "source_url": target_url,
        }


def _discover_internal_pages(root_url: str, max_pages: int = 50) -> list:
    from urllib.parse import urlparse, urljoin
    from bs4 import BeautifulSoup
    import requests

    if not root_url.startswith("http://") and not root_url.startswith("https://"):
        root_url = "https://" + root_url

    parsed_root = urlparse(root_url)
    base_domain = parsed_root.netloc.lower()

    skip_extensions = (
        ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico",
        ".pdf", ".zip", ".tar", ".gz", ".rar", ".7z",
        ".mp3", ".mp4", ".wav", ".avi", ".mov",
        ".css", ".js", ".json", ".xml", ".woff", ".woff2", ".ttf"
    )

    discovered = []
    visited_urls = set()
    queue = [root_url]
    visited_pages_count = 0
    max_crawl_depth = 5  # 최대 5페이지까지 순회 탐색하여 링크 수집

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    while queue and len(discovered) < max_pages and visited_pages_count < max_crawl_depth:
        current_url = queue.pop(0)
        norm_current = current_url.split("#")[0].rstrip("/")
        if norm_current in visited_urls:
            continue
        visited_urls.add(norm_current)
        visited_pages_count += 1

        try:
            if PUBLIC_MODE:
                public_page = fetch_public_page(current_url)
                page_content = public_page.content
                current_url = public_page.url
            else:
                page_content = requests.get(current_url, headers=headers, verify=False, timeout=8).content
            soup = BeautifulSoup(page_content, "html.parser")

            if visited_pages_count == 1:
                root_title = ""
                if soup.title and soup.title.string:
                    root_title = soup.title.string.strip()
                if not root_title:
                    root_title = f"{base_domain} (홈페이지)"
                discovered.append({
                    "url": root_url,
                    "title": root_title,
                    "path": parsed_root.path or "/",
                    "is_root": True
                })

            for tag in soup.find_all("a", href=True):
                href = tag["href"].strip()
                if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                    continue

                full_url = urljoin(current_url, href)
                full_url = full_url.split("#")[0].rstrip("/")
                if not full_url:
                    continue

                p = urlparse(full_url)
                if p.netloc.lower() != base_domain and p.netloc.lower() != f"www.{base_domain}" and f"www.{p.netloc.lower()}" != base_domain:
                    continue

                if any(p.path.lower().endswith(ext) for ext in skip_extensions):
                    continue

                if full_url not in visited_urls and not any(d["url"] == full_url for d in discovered):
                    link_text = tag.get_text(strip=True)
                    title = link_text if link_text else (p.path.strip("/") or "페이지")
                    if len(title) > 60:
                        title = title[:60] + "..."
                    discovered.append({
                        "url": full_url,
                        "title": title,
                        "path": p.path or "/",
                        "is_root": False
                    })
                    queue.append(full_url)

                    if len(discovered) >= max_pages:
                        break
        except Exception as e:
            logger.warning("Error discovering subpages: %s", type(e).__name__)
            continue

    if not discovered:
        discovered.append({
            "url": root_url,
            "title": root_url,
            "path": "/",
            "is_root": True
        })

    return discovered[:max_pages]


def _crawl_internal_urls(root_url: str, max_pages: int = 10) -> list:
    pages = _discover_internal_pages(root_url, max_pages=max_pages)
    return [p["url"] for p in pages]


class UrlDiscoverRequest(BaseModel):
    url: str
    max_pages: int = 50


@app.post("/api/crawl/discover")
def discover_subpages(req: UrlDiscoverRequest):
    """
    Scrapes a webpage to discover same-domain subpage links, titles, and paths.
    Returns a list for users to inspect and selectively convert.
    """
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="탐색할 웹페이지 URL을 입력해 주세요.")

    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url

    pages = _discover_internal_pages(url, max_pages=min(max(1, req.max_pages), 200))
    from urllib.parse import urlparse
    domain = urlparse(url).netloc
    return {
        "base_url": url,
        "domain": domain,
        "total": len(pages),
        "pages": pages,
    }


class UrlBatchConvertRequest(BaseModel):
    urls: List[str]
    enable_frontmatter: bool = True
    tags: Optional[str] = None


@app.post("/api/convert/url-batch")
def convert_batch_urls_to_markdown(req: UrlBatchConvertRequest):
    """
    Converts a selected list of URLs to Markdown in parallel.
    """
    if not req.urls:
        raise HTTPException(status_code=400, detail="변환할 URL 목록이 비어 있습니다.")

    target_urls = req.urls[:30]

    futures = [
        thread_pool.submit(_convert_single_url, u, req.enable_frontmatter, req.tags)
        for u in target_urls
    ]
    results = [f.result() for f in futures]
    success_count = sum(1 for r in results if r.get("success"))

    return {
        "total": len(results),
        "success_count": success_count,
        "failed_count": len(results) - success_count,
        "results": results,
    }


@app.post("/api/convert/url")
def convert_url_to_markdown(req: UrlConvertRequest):
    """
    Firecrawl-style web page to Markdown converter.
    Extracts clean readable content from any webpage and formats it for Obsidian/AI pipelines.
    Supports single page or deep subpage crawling on the same domain.
    """
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="변환할 웹페이지 URL을 입력해 주세요.")

    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url

    target_urls = [url]
    crawl_subpages = req.crawl_subpages and not is_threads_url(url)
    if crawl_subpages:
        target_urls = _crawl_internal_urls(url, max_pages=min(max(1, req.max_pages), 20))

    results = []
    for u in target_urls:
        item = _convert_single_url(u, enable_frontmatter=req.enable_frontmatter, tags=req.tags)
        results.append(item)

    success_count = sum(1 for r in results if r.get("success"))

    if not crawl_subpages and len(results) == 1:
        single = dict(results[0])
        single["total"] = 1
        single["results"] = results
        return single

    return {
        "total": len(results),
        "success_count": success_count,
        "failed_count": len(results) - success_count,
        "results": results,
    }


# Mount frontend static directory if exists
frontend_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")
if os.path.exists(frontend_dir):
    app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")

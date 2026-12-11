"""Collect publicly visible Threads posts and their author's continuations."""

import html
import os
from pathlib import Path
import re
from threading import BoundedSemaphore
from urllib.parse import parse_qs, quote, urlsplit


_HOSTS = {"www.threads.com", "threads.com", "www.threads.net", "threads.net"}
_POST = re.compile(r"/@([A-Za-z0-9._]+)/post/([A-Za-z0-9_-]+)/?")
_SHARE = re.compile(r"/share/[A-Za-z0-9_-]+/?")
_CARD = '[data-pressable-container="true"]'
_BROWSER_SLOT = BoundedSemaphore(1)
_MAX_POSTS = 30
_MAX_CHARS = 100000

# Read individual post cards so quoted posts and unrelated recommendations never
# become part of the body of a parent. The first four header spans include the
# public Threads Author label when Threads supplies it.
_CARD_SCRIPT = r"""
cardSelector => Array.from(document.querySelectorAll(cardSelector)).slice(0, 100).map(card => {
    const owns = node => node.closest(cardSelector) === card;
    const post = Array.from(card.querySelectorAll('a[href*="/post/"]')).filter(owns)
        .map(anchor => {
            const url = new URL(anchor.href, location.origin);
            const match = url.pathname.match(/^\/@([A-Za-z0-9._]+)\/post\/([A-Za-z0-9_-]+)\/?$/);
            return match && ['threads.com', 'www.threads.com', 'threads.net', 'www.threads.net'].includes(url.hostname)
                ? {author: match[1], id: match[2]} : null;
        }).find(Boolean);
    if (!post) return null;
    const spans = Array.from(card.querySelectorAll('span[dir="auto"]')).filter(owns).map(node => ({
        text: (node.innerText || '').trim(),
        inLink: Boolean(node.closest('a')),
        node,
    }));
    const isAuthor = span => ['작성자', 'Author', 'Autore', 'Autor'].includes(span.text);
    const authorReply = spans.slice(1, 5).some(isAuthor);
    let start = 2;
    while (start < spans.length && (isAuthor(spans[start]) || spans[start].text === '·')) start++;
    const body = [];
    const links = [];
    for (const {text, inLink, node} of spans.slice(start)) {
        if (!text) continue;
        if (/^[0-9,.\s]+$/.test(text)) {
            if (body.length) break;
            continue;
        }
        if (inLink && body.length) continue;
        if (['더 보기', 'See more', '답글', 'Reply'].includes(text)) continue;
        if (body.includes(text)) continue;
        body.push(text);
        const parentAnchor = node.closest('a[href]');
        const anchors = parentAnchor ? [parentAnchor] : [...node.querySelectorAll('a[href]')];
        for (const anchor of anchors.filter(owns)) {
            const label = (anchor.innerText || '').trim();
            if (label && text.includes(label)) links.push({label, href: anchor.href});
        }
    }
    return {...post, authorReply, text: body.join('\n').slice(0, 20000), links: links.slice(0, 40)};
}).filter(Boolean)
"""


def is_threads_url(url: str) -> bool:
    return (urlsplit(url).hostname or "").lower() in _HOSTS


def _canonical_input(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.hostname not in _HOSTS
        or parts.scheme not in {"http", "https"}
        or parts.username is not None
        or parts.password is not None
        or parts.port is not None
        or not (_POST.fullmatch(parts.path) or _SHARE.fullmatch(parts.path))
    ):
        raise ValueError("Threads 게시물이나 공유 링크를 입력해 주세요.")
    return "https://www.threads.com" + parts.path


def _playwright_executable() -> str | None:
    configured = os.environ.get("MARKITDOWN_CHROME_PATH")
    candidates = (
        configured,
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "/usr/bin/chromium",
    )
    return next((path for path in candidates if path and Path(path).is_file()), None)


def _only_meta(route) -> None:
    target = urlsplit(route.request.url)
    host = target.hostname or ""
    static_host = any(host == base or host.endswith("." + base) for base in ("cdninstagram.com", "fbcdn.net"))
    if target.scheme == "https" and target.port in (None, 443) and (host in _HOSTS or static_host):
        route.continue_()
    else:
        route.abort()


def _collect(url: str) -> tuple[str, list[dict]]:
    from playwright.sync_api import Error, TimeoutError, sync_playwright

    if not _BROWSER_SLOT.acquire(timeout=4):
        raise ValueError("다른 Threads 링크를 처리 중입니다. 잠시 후 다시 시도해 주세요.")
    try:
        with sync_playwright() as playwright:
            options = {"headless": True, "timeout": 12000}
            executable = _playwright_executable()
            if executable:
                options["executable_path"] = executable
            browser = playwright.chromium.launch(**options)
            try:
                context = browser.new_context(locale="ko-KR", viewport={"width": 1200, "height": 900}, service_workers="block")
                context.route("**/*", _only_meta)
                page = context.new_page()
                response = page.goto(url, wait_until="domcontentloaded", timeout=16000)
                if not response or response.status >= 400 or not _POST.fullmatch(urlsplit(page.url).path):
                    raise ValueError("공개 Threads 게시물로 이동하지 못했습니다.")
                try:
                    page.locator(_CARD).first.wait_for(timeout=4500)
                except TimeoutError:
                    pass
                page.wait_for_timeout(900)
                posts = {}
                for step in range(4):
                    for card in page.evaluate(_CARD_SCRIPT, _CARD):
                        previous = posts.get(card["id"])
                        if previous is None or len(card["text"]) > len(previous["text"]):
                            posts[card["id"]] = card
                    if step < 3:
                        page.evaluate("window.scrollBy(0, Math.round(window.innerHeight * 0.85))")
                        page.wait_for_timeout(650)
                return page.url, list(posts.values())
            finally:
                browser.close()
    except Error as exc:
        raise ValueError("Threads 공개 페이지를 읽지 못했습니다. 잠시 후 다시 시도해 주세요.") from exc
    finally:
        _BROWSER_SLOT.release()


def _body_text(text: str) -> str:
    # The visual x/y sequence marker is a separate UI element, not body text.
    return re.sub(r"\s*\n\d{1,3}\n/\n\d{1,3}(?=\n|$)", "", text).strip()


def _link_destination(href: str) -> str | None:
    try:
        parsed = urlsplit(href)
        if parsed.scheme == "https" and parsed.hostname in {"l.threads.com", "l.threads.net"}:
            href = parse_qs(parsed.query, max_num_fields=20).get("u", [""])[0]
            parsed = urlsplit(href)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or len(href) > 4096
            or any(char.isspace() for char in href)
        ):
            return None
        return quote(href, safe=":/?#[]@!$&'()*+,;=%-._~")
    except ValueError:
        return None


def _body_markdown(text: str, links: list[dict]) -> str:
    escaped = html.escape(text, quote=False)
    replacements = {}
    for link in links:
        label = link["label"]
        # A repeated label may also appear as plain text in the post.
        if text.count(label) != 1:
            continue
        destination = _link_destination(link["href"])
        if not destination:
            continue
        escaped_label = html.escape(label, quote=False)
        host = urlsplit(destination).hostname.removeprefix("www.")
        visible = label.removeprefix("https://").removeprefix("http://").removeprefix("www.")
        if visible.startswith(host + "/"):
            replacements[escaped_label] = f"<{destination}>"
        else:
            link_text = re.sub(r"([\\[\]])", r"\\\1", escaped_label)
            replacements[escaped_label] = f"[{link_text}](<{destination}>)"
    if not replacements:
        return escaped
    pattern = "|".join(re.escape(label) for label in sorted(replacements, key=len, reverse=True))
    return re.sub(pattern, lambda match: replacements[match.group()], escaped)


def _author_posts(post_url: str, cards: list[dict]) -> list[tuple[str, str]]:
    identity = _POST.fullmatch(urlsplit(post_url).path)
    if not identity:
        raise ValueError("Threads 원본 글의 주소를 찾지 못했습니다.")
    author, root_id = identity.groups()
    parts = []
    seen = set()
    total = 0
    for card in cards:
        post_id = card.get("id", "")
        if (
            card.get("author", "").casefold() != author.casefold()
            or not re.fullmatch(r"[A-Za-z0-9_-]+", post_id)
            or post_id in seen
            or (post_id != root_id and (not parts or card.get("authorReply") is not True))
        ):
            continue
        text = _body_text(card.get("text", ""))
        if not text:
            continue
        total += len(text)
        if len(parts) >= _MAX_POSTS + 1 or total > _MAX_CHARS:
            break
        markdown = _body_markdown(text, card.get("links", []))
        parts.append((f"https://www.threads.com/@{author}/post/{post_id}", markdown))
        seen.add(post_id)
    if not parts:
        raise ValueError("Threads 원글 본문을 가져오지 못했습니다. 공개 게시물인지 확인해 주세요.")
    return parts


def threads_to_markdown(url: str) -> tuple[str, str]:
    resolved, cards = _collect(_canonical_input(url))
    entries = _author_posts(resolved, cards)
    author = _POST.fullmatch(urlsplit(resolved).path).group(1)
    sections = [
        f"# Threads @{author}",
        f"> 공개 화면에서 확인한 원글과 작성자 이어쓰기 {len(entries) - 1}개입니다.",
    ]
    for index, (source, text) in enumerate(entries):
        heading = "원글" if not index else f"작성자 이어쓰기 {index}"
        sections.append(f"## {heading}\n\n[Threads에서 보기]({source})\n\n{text}")
    return f"Threads {author}", "\n\n".join(sections) + "\n"

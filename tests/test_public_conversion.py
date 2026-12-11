from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from backend.app import app
from backend.parsers import threads_reader, web


def test_threads_share_link_exports_only_original_author(monkeypatch):
    root_url = "https://www.threads.com/@author/post/Root_12"
    cards = [
        {"author": "author", "id": "Root_12", "text": "Root post\n1\n/\n3"},
        {"author": "author", "id": "Quoted", "text": "Unrelated quote"},
        {"author": "other", "id": "ReplyX", "text": "Other people's comment", "authorReply": True},
        {"author": "author", "id": "Reply_1", "text": "First continuation", "authorReply": True},
        {"author": "author", "id": "Reply_1", "text": "Duplicate", "authorReply": True},
        {"author": "AUTHOR", "id": "Reply_2", "text": "Second continuation", "authorReply": True},
    ]
    collect = Mock(return_value=(root_url, cards))
    monkeypatch.setattr(threads_reader, "_collect", collect)
    response = TestClient(app).post("/api/convert/url", json={
        "url": "https://www.threads.com/share/_public_12",
        "crawl_subpages": True,
    })
    result = response.json()
    assert response.status_code == 200 and result["success"]
    assert result["md_filename"].endswith(".md")
    assert result["parser_used"] == "Threads"
    markdown = result["markdown"]
    assert "Root post" in markdown and "First continuation" in markdown and "Second continuation" in markdown
    assert "Unrelated quote" not in markdown and "Other people's comment" not in markdown and "Duplicate" not in markdown
    assert f"[Threads에서 보기]({root_url})" in markdown
    assert "\n1\n/\n3" not in markdown
    collect.assert_called_once_with("https://www.threads.com/share/_public_12")


def test_threads_markdown_uses_full_link_from_post_body(monkeypatch):
    original = "https://www.threads.com/@author/post/Root_12"
    full_url = "https://claude.com/product/claude-duet"
    fixture = [
        {"author": "author", "id": "Root_12", "text": "Root post"},
        {
            "author": "author",
            "id": "Reply_1",
            "text": "주소 :\nclaude.com/produ…\n가이드 보기\n실행",
            "authorReply": True,
            "links": [
                {"label": "claude.com/produ…", "href": "https://l.threads.net/?u=" + full_url},
                {"label": "가이드 보기", "href": "https://example.com/guide"},
                {"label": "실행", "href": "javascript:alert(1)"},
            ],
        },
    ]
    monkeypatch.setattr(threads_reader, "_collect", lambda _: (original, fixture))
    result = TestClient(app).post("/api/convert/url", json={"url": original}).json()
    assert result["success"]
    assert f"<{full_url}>" in result["markdown"]
    assert "claude.com/produ…" not in result["markdown"]
    assert "[가이드 보기](<https://example.com/guide>)" in result["markdown"]
    assert "javascript:" not in result["markdown"]


def test_public_web_redirect_checks_destination_before_connecting(monkeypatch):
    from socket import AF_INET, SOCK_STREAM

    def resolve(host, port, **_):
        address = "8.8.8.8" if host == "example.test" else "127.0.0.1"
        return [(AF_INET, SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(web.socket, "getaddrinfo", resolve)
    with patch.object(web.urllib3, "HTTPSConnectionPool") as connect:
        reply = connect.return_value.request.return_value
        reply.status = 302
        reply.headers = {"Location": "https://private.test/"}
        try:
            web.fetch_public_page("https://example.test/")
        except ValueError as exc:
            assert "공개" in str(exc)
        else:
            raise AssertionError("the redirect destination must be validated")
        connect.assert_called_once()
        assert connect.call_args.args == ("8.8.8.8", 443)
        assert connect.call_args.kwargs["assert_hostname"] == "example.test"

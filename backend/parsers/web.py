"""Fetch public web content with bounded, DNS-pinned connections."""

from dataclasses import dataclass
import ipaddress
import socket
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

import urllib3


_MAX_BYTES = 12 * 1024 * 1024
_MAX_REDIRECTS = 4
_REDIRECTS = {301, 302, 303, 307, 308}


@dataclass(frozen=True)
class PublicPage:
    url: str
    content: bytes
    content_type: str


def _public_address(host: str, port: int) -> str:
    addresses = [
        entry[4][0] for entry in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ]
    if not addresses:
        raise ValueError("웹페이지 주소를 찾을 수 없습니다.")
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError("인터넷에 공개된 웹 주소만 변환할 수 있습니다.")
    return next((address for address in addresses if ":" not in address), addresses[0])


def fetch_public_page(url: str) -> PublicPage:
    """Connect to a validated public IP for every hop and validate TLS for the host."""
    deadline = time.monotonic() + 16
    for _ in range(_MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or "\\" in parts.netloc
            or "%" in parts.hostname
            or len(url) > 4096
        ):
            raise ValueError("인터넷에 공개된 HTTP 또는 HTTPS 주소를 입력해 주세요.")
        port = 443 if parts.scheme == "https" else 80
        if parts.port not in (None, port):
            raise ValueError("표준 웹 포트의 주소만 변환할 수 있습니다.")

        host = parts.hostname.encode("idna").decode("ascii")
        address = _public_address(host, port)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("웹페이지 응답 시간이 초과되었습니다.")
        options = {"timeout": urllib3.Timeout(connect=min(4, remaining), read=min(5, remaining))}
        if parts.scheme == "https":
            pool = urllib3.HTTPSConnectionPool(address, port, server_hostname=host, assert_hostname=host, **options)
        else:
            pool = urllib3.HTTPConnectionPool(address, port, **options)
        try:
            response = pool.request(
                "GET", urlunsplit(("", "", parts.path or "/", parts.query, "")),
                headers={
                    "Host": f"[{host}]" if ":" in host else host,
                    "User-Agent": "Mozilla/5.0",
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.7",
                    "Accept-Encoding": "identity",
                },
                redirect=False, retries=False, preload_content=False,
            )
            try:
                if response.status in _REDIRECTS and response.headers.get("Location"):
                    url = urljoin(url, response.headers["Location"])
                    continue
                if not 200 <= response.status < 300:
                    raise ValueError(f"웹페이지가 HTTP {response.status} 응답을 반환했습니다.")
                body = bytearray()
                for chunk in response.stream(65536, decode_content=True):
                    if len(body) + len(chunk) > _MAX_BYTES:
                        raise ValueError("웹페이지의 최대 변환 크기는 12MB입니다.")
                    if time.monotonic() > deadline:
                        raise ValueError("웹페이지 응답 시간이 초과되었습니다.")
                    body.extend(chunk)
                return PublicPage(url, bytes(body), response.headers.get("Content-Type", ""))
            finally:
                response.close()
        finally:
            pool.close()
    raise ValueError("웹페이지 주소의 이동 횟수가 너무 많습니다.")

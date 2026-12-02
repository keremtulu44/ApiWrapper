"""SSRF korumalı hafif web sayfası / doküman metni çıkarıcısı (`/oku`)."""

from __future__ import annotations

import html
import ipaddress
import re
import socket
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

DEFAULT_MAX_CHARS = 16_000
DEFAULT_MAX_BYTES = 1_500_000
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_NOISE_BLOCK_RE = re.compile(
    r"<(script|style|noscript|svg|iframe|header|footer|nav)\b[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_BLOCK_TAG_RE = re.compile(
    r"</?(?:p|div|section|article|h[1-6]|li|tr|br|hr|blockquote|pre)[^>]*>",
    re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


class UrlReadError(ValueError):
    """URL doğrulama veya indirme hatası."""


@dataclass(slots=True)
class ExtractedPage:
    url: str
    title: str
    text: str
    truncated: bool = False


def _is_forbidden_ip(ip_text: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_text)
    except ValueError:
        return True
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_public_url(raw_url: str, *, resolve_dns: bool = True) -> str:
    """URL'nin yalnız herkese açık `http/https` adresi olduğunu doğrular."""
    url = raw_url.strip()
    if not url:
        raise UrlReadError("URL boş olamaz.")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise UrlReadError("Yalnız http:// veya https:// adresleri okunabilir.")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise UrlReadError("Geçerli bir alan adı bulunamadı.")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise UrlReadError("Yerel/özel ağ adresleri güvenlik nedeniyle engellendi.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if resolve_dns:
            try:
                infos = socket.getaddrinfo(host, None)
            except OSError as exc:
                raise UrlReadError(f"Alan adı çözümlenemedi: {host}") from exc
            for info in infos:
                addr = str(info[4][0]).split("%", 1)[0]
                if _is_forbidden_ip(addr):
                    raise UrlReadError(
                        "Özel/iç ağ IP adresleri güvenlik nedeniyle engellendi."
                    ) from None
    else:
        if _is_forbidden_ip(host):
            raise UrlReadError("Özel/iç ağ IP adresleri güvenlik nedeniyle engellendi.")
    return url


def extract_readable_text(
    raw_body: str,
    *,
    content_type: str = "text/html",
    max_chars: int = DEFAULT_MAX_CHARS,
) -> tuple[str, str, bool]:
    """HTML veya düz metinden başlık ve temiz metin çıkarır."""
    ctype = content_type.lower()
    if "html" not in ctype and "<html" not in raw_body[:500].lower():
        clean = raw_body.strip()
        truncated = len(clean) > max_chars
        return "", clean[:max_chars], truncated

    title_match = _TITLE_RE.search(raw_body)
    title = (
        " ".join(html.unescape(_TAG_RE.sub("", title_match.group(1))).split())
        if title_match
        else ""
    )
    cleaned = _COMMENT_RE.sub(" ", raw_body)
    cleaned = _NOISE_BLOCK_RE.sub("\n", cleaned)
    cleaned = _BLOCK_TAG_RE.sub("\n", cleaned)
    cleaned = _TAG_RE.sub(" ", cleaned)
    cleaned = html.unescape(cleaned)
    lines = [_MULTI_SPACE_RE.sub(" ", ln).strip() for ln in cleaned.splitlines()]
    text = _MULTI_NEWLINE_RE.sub("\n\n", "\n".join(ln for ln in lines if ln)).strip()
    truncated = len(text) > max_chars
    return title, text[:max_chars], truncated


async def fetch_url_text(
    raw_url: str,
    *,
    timeout: float = 15.0,
    max_chars: int = DEFAULT_MAX_CHARS,
    client: httpx.AsyncClient | None = None,
    resolve_dns: bool | None = None,
) -> ExtractedPage:
    """Genel URL'yi güvenli biçimde indirir ve okunabilir metnini döndürür."""
    should_resolve = client is None if resolve_dns is None else resolve_dns
    url = validate_public_url(raw_url, resolve_dns=should_resolve)

    own_client = client is None
    http = client or httpx.AsyncClient(
        timeout=httpx.Timeout(timeout),
        follow_redirects=False,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (compatible; ApiWrapperReader/1.0; +https://github.com)"
            ),
            "Accept": "text/html,application/xhtml+xml,text/plain,text/markdown,*/*;q=0.8",
        },
    )
    try:
        current_url = url
        response: httpx.Response | None = None
        for _ in range(4):
            response = await http.get(current_url)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location", "").strip()
                if not location:
                    break
                if location.startswith("/"):
                    parsed = urlparse(current_url)
                    location = f"{parsed.scheme}://{parsed.netloc}{location}"
                current_url = validate_public_url(location, resolve_dns=should_resolve)
                continue
            break

        if response is None:
            raise UrlReadError("Sayfa yanıtı alınamadı.")
        if response.status_code >= 400:
            raise UrlReadError(f"Sayfa HTTP {response.status_code} döndürdü.")

        ctype = response.headers.get("content-type", "text/html")
        if not any(
            token in ctype.lower()
            for token in ("text/", "html", "json", "xml", "javascript")
        ):
            raise UrlReadError(f"Metin dışı içerik türü okunamıyor: {ctype}")

        raw_bytes = response.content[:DEFAULT_MAX_BYTES]
        raw_text = raw_bytes.decode(response.encoding or "utf-8", errors="replace")
        title, text, truncated = extract_readable_text(
            raw_text, content_type=ctype, max_chars=max_chars
        )
        if not text:
            raise UrlReadError("Sayfada okunabilir metin bulunamadı.")
        return ExtractedPage(
            url=current_url,
            title=title,
            text=text,
            truncated=truncated,
        )
    except httpx.HTTPError as exc:
        raise UrlReadError(f"Sayfaya ulaşılamadı: {type(exc).__name__}") from exc
    finally:
        if own_client:
            await http.aclose()

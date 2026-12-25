"""SSRF URL validation guard for remote image fetching in visual_media."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_BLOCKED_HOSTS = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "169.254.169.254",
    "100.100.100.200",
    "fd00:ec2::254",
})
_BLOCKED_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home.arpa")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_BENCHMARK_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")
_OBFUSCATED_IP_RE = re.compile(r"^(?:0x[0-9a-f]+|0[0-7]+|\d+)(?:\.(?:0x[0-9a-f]+|0[0-7]+|\d+)){0,3}$", re.I)


class UnsafeImageURLError(ValueError):
    """Raised when a remote image URL fails SSRF validation."""


class ImageTooLargeError(ValueError):
    """An explicitly requested image exceeded the download limit."""


def _is_forbidden_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_benchmark_fake_ip: bool = False,
) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if str(ip_obj) in _BLOCKED_HOSTS:
        return True
    if ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_link_local or ip_obj.is_loopback:
        return True
    if allow_benchmark_fake_ip and isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _BENCHMARK_FAKE_IP_NET:
        return False
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return True
    return bool(ip_obj.is_private or ip_obj.is_reserved or not ip_obj.is_global)


def validate_image_url_syntax(raw_url: str) -> str:
    """Synchronously validate scheme, credentials, hostname, and literal IP against SSRF."""
    url = str(raw_url or "").strip()
    if not url or len(url) > 2048:
        raise UnsafeImageURLError("invalid_url_length")
    if any(ch in url for ch in ("\r", "\n", "\x00")):
        raise UnsafeImageURLError("invalid_url_control_chars")
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise UnsafeImageURLError(f"unsupported_scheme:{scheme or 'empty'}")
    if parts.username or parts.password:
        raise UnsafeImageURLError("url_credentials_forbidden")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise UnsafeImageURLError("missing_hostname")
    if host in _BLOCKED_HOSTS or any(host.endswith(sfx) for sfx in _BLOCKED_SUFFIXES):
        raise UnsafeImageURLError(f"blocked_host:{host}")
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if _is_forbidden_ip(ip_obj, allow_benchmark_fake_ip=False):
            raise UnsafeImageURLError(f"blocked_ip:{ip_obj}")
        return url
    if _OBFUSCATED_IP_RE.match(host):
        raise UnsafeImageURLError(f"obfuscated_ip:{host}")
    return url


async def _resolve_host_ips(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(
        loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
        timeout=3.0,
    )
    out: list[str] = []
    for info in infos or ():
        addr = str(info[4][0]).split("%", 1)[0]
        if addr and addr not in out:
            out.append(addr)
    return out


async def validate_remote_image_url(raw_url: str, *, resolve_dns: bool = True) -> str:
    """Validate an image URL against SSRF, including DNS resolution of hostnames to public IPs."""
    url = validate_image_url_syntax(raw_url)
    parts = urlsplit(url)
    host = (parts.hostname or "").strip().lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return url
    except ValueError:
        pass
    if not resolve_dns:
        return url
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    try:
        addrs = await _resolve_host_ips(host, port)
    except Exception as exc:
        raise UnsafeImageURLError(f"dns_resolution_failed:{host}") from exc
    if not addrs:
        raise UnsafeImageURLError(f"dns_no_records:{host}")
    for addr_str in addrs:
        try:
            ip_obj = ipaddress.ip_address(addr_str)
        except ValueError as exc:
            raise UnsafeImageURLError(f"invalid_resolved_ip:{addr_str}") from exc
        if _is_forbidden_ip(ip_obj, allow_benchmark_fake_ip=True):
            raise UnsafeImageURLError(f"blocked_resolved_ip:{ip_obj}")
    return url


async def fetch_safe_image_bytes(
    raw_url: str,
    *,
    proxy: str = "",
    max_bytes: int = 20 * 1024 * 1024,
    timeout: float = 15.0,
    max_redirects: int = 3,
    resolve_dns: bool = True,
    raise_on_oversize: bool = False,
) -> bytes | None:
    """Fetch remote image bytes with SSRF validation on the initial URL and every redirect hop."""
    import aiohttp

    current_url = await validate_remote_image_url(raw_url, resolve_dns=resolve_dns)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as sess:
        for _ in range(max_redirects + 1):
            async with sess.get(current_url, proxy=proxy or None, allow_redirects=False) as resp:
                if resp.status in {301, 302, 303, 307, 308}:
                    loc = str(resp.headers.get("Location") or "").strip()
                    if not loc:
                        return None
                    next_url = urljoin(current_url, loc)
                    current_url = await validate_remote_image_url(next_url, resolve_dns=resolve_dns)
                    continue
                if resp.status >= 400:
                    return None
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        if raise_on_oversize:
                            raise ImageTooLargeError("image_too_large")
                        return None
                return bytes(buf) if buf else None
    return None

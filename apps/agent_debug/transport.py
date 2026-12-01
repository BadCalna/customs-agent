"""Bounded HTTP transport for approved model endpoints."""
from __future__ import annotations

import asyncio
from ipaddress import IPv6Address, ip_address
import json
import math
import socket
import ssl
from dataclasses import dataclass
from typing import Any
from urllib import request

import httpx

from .access import setting
from .errors import DebugError
from .security import Endpoint, serialize_request

_MAX_RESPONSE = 64 * 1024
_DEFAULT_TIMEOUT = 30.0


@dataclass(frozen=True, slots=True)
class TransportResult:
    text: str
    http_status: int
    model: str | None = None
    provider_request_id: str | None = None
    usage: dict[str, int] | None = None


def probe_timeout() -> float:
    try:
        value = float(setting("OPS_DEBUG_TIMEOUT_SECONDS", _DEFAULT_TIMEOUT))
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT
    return max(0.1, min(value, _DEFAULT_TIMEOUT)) if math.isfinite(value) else _DEFAULT_TIMEOUT


def _safe_usage(value: Any) -> dict[str, int] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, int] = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        item = value.get(key)
        if isinstance(item, int) and not isinstance(item, bool) and 0 <= item <= 10**12:
            result[key] = item
    return result or None


def _decode_envelope(raw: bytes, *, expected_model: str, http_status: int) -> tuple[str, str, dict[str, int] | None]:
    def unique_pairs(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError
        return result

    try:
        envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs)
    except (ValueError, TypeError, RecursionError):
        raise DebugError("OUTPUT_SCHEMA_INVALID", 502, http_status=http_status, received=True) from None
    if not isinstance(envelope, dict):
        raise DebugError("OUTPUT_SCHEMA_INVALID", 502, http_status=http_status, received=True) from None
    response_model = envelope.get("model")
    if response_model != expected_model:
        raise DebugError("OUTPUT_SCHEMA_INVALID", 502, http_status=http_status, received=True) from None
    choices = envelope.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise DebugError("OUTPUT_SCHEMA_INVALID", 502, http_status=http_status, received=True) from None
    message = choices[0].get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise DebugError("OUTPUT_SCHEMA_INVALID", 502, http_status=http_status, received=True) from None
    return message["content"], response_model, _safe_usage(envelope.get("usage"))


def send(endpoint: Endpoint, body: bytes, key: str | None = None, *,
         timeout: float | None = None, use_proxy: bool = False) -> TransportResult:
    """Send one canonical debug request and check the response model."""
    if not isinstance(endpoint, Endpoint) or not isinstance(body, bytes):
        raise DebugError("INVALID_INPUT", 422) from None
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        raise DebugError("INVALID_INPUT", 422) from None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("model"), str):
        raise DebugError("INVALID_INPUT", 422) from None
    if parsed["model"] not in endpoint.models:
        raise DebugError("ENDPOINT_NOT_ALLOWED", 409) from None
    # Re-run canonical serialization to ensure callers cannot inject a mutable packet.
    canonical = serialize_request(parsed["model"], parsed)
    if canonical != body:
        raise DebugError("INVALID_INPUT", 422) from None
    raw, status = post_completion(endpoint, body, key, timeout=timeout, use_proxy=use_proxy)
    text, model, usage = _decode_envelope(raw, expected_model=parsed["model"], http_status=status)
    # Provider headers can echo credentials and are excluded from the result.
    return TransportResult(text=text, http_status=status, model=model, usage=usage)


def post_completion(endpoint: Endpoint, body: bytes, key: str | None, *,
                    timeout: float | None = None, use_proxy: bool = False) -> tuple[bytes, int]:
    """Send one bounded request to an already approved Endpoint."""
    if endpoint.auth_mode == "bearer" and (not isinstance(key, str) or not key):
        raise DebugError("SECRET_UNAVAILABLE", 409) from None
    if endpoint.auth_mode == "none" and key is not None:
        raise DebugError("ENDPOINT_NOT_ALLOWED", 409) from None

    headers = {"Content-Type": "application/json", "Accept": "application/json", "Accept-Encoding": "identity"}
    if endpoint.auth_mode == "bearer":
        headers["Authorization"] = "Bearer " + key  # key never returned or logged
    return asyncio.run(_send_once(endpoint, body, headers, probe_timeout() if timeout is None else timeout, use_proxy))


async def _public_address(host: str, port: int) -> str:
    records = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not records:
        raise DebugError("ENDPOINT_UNREACHABLE", 502)
    addresses = [ip_address(record[4][0]) for record in records]
    for address in addresses:
        if isinstance(address, IPv6Address):
            if address.is_site_local or address.scope_id:
                raise DebugError("ENDPOINT_NOT_ALLOWED", 409)
            address = address.ipv4_mapped or address
        if not address.is_global or address.is_multicast or address.is_reserved:
            raise DebugError("ENDPOINT_NOT_ALLOWED", 409)
    return addresses[0].compressed


class _ProviderTLSContext(ssl.SSLContext):
    """Keep the provider's certificate hostname when HTTP CONNECT uses its pinned IP."""

    provider_hostname: str

    def __new__(cls, hostname: str):
        context = super().__new__(cls, ssl.PROTOCOL_TLS_CLIENT)
        context.provider_hostname = hostname
        context.load_default_certs()
        return context

    def wrap_bio(self, incoming, outgoing, server_side=False, server_hostname=None, session=None):
        return super().wrap_bio(incoming, outgoing, server_side=server_side,
                                server_hostname=self.provider_hostname, session=session)


async def _send_once(endpoint, body, headers, timeout, use_proxy):
    status = None
    try:
        # A wall-clock deadline bounds connect, headers and slow streaming
        # together; a per-read timeout alone lets a trickling peer hold a slot.
        async with asyncio.timeout(timeout):
            url = httpx.URL(endpoint.url)
            proxy, verify, extensions = None, True, {}
            if endpoint.target == "external":
                host = url.raw_host.decode("ascii")
                authority = url.netloc.decode("ascii")
                address = await _public_address(host, url.port or 443)
                # TCP and HTTP CONNECT both use the checked address. TLS and
                # the HTTP Host header use the original approved hostname.
                if use_proxy and not request.proxy_bypass(authority):
                    proxy = request.getproxies().get("https")
                if proxy:
                    verify = _ProviderTLSContext(host)
                headers["Host"] = authority
                extensions["sni_hostname"] = host
                url = url.copy_with(host=address)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False, http2=False,
                                         proxy=proxy, verify=verify) as client:
                async with client.stream("POST", url, content=body, headers=headers, extensions=extensions) as response:
                    status = response.status_code
                    if status in (401, 403):
                        raise DebugError("AUTH_REJECTED", 502, http_status=status, received=True)
                    if status == 429:
                        raise DebugError("PROVIDER_LIMIT", 429, http_status=status, received=True)
                    if not 200 <= status < 300:
                        raise DebugError("PROVIDER_REJECTED", 502, http_status=status, received=True)
                    encoding = response.headers.get("content-encoding")
                    if encoding and encoding.lower() != "identity":
                        raise DebugError("PROVIDER_REJECTED", 502, http_status=status, received=True)
                    raw = bytearray()
                    async for chunk in response.aiter_raw():
                        if len(raw) + len(chunk) > _MAX_RESPONSE:
                            raise DebugError("RESPONSE_TOO_LARGE", 502, http_status=status, received=True, truncated=True)
                        raw.extend(chunk)
        return bytes(raw), status
    except (httpx.TimeoutException, TimeoutError):
        raise DebugError("TIMEOUT", 504, http_status=status, received=status is not None) from None
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        raise DebugError("ENDPOINT_UNREACHABLE", 502, http_status=status, received=status is not None) from None

#!/usr/bin/env python3

"""Generic HTTP transport helpers without a logging category dependency"""

import gzip
import urllib.parse
from collections.abc import Mapping
from typing import Any, Dict, Optional

import requests
from requests.structures import CaseInsensitiveDict

from constant.system import DEFAULT_HEADERS
from core.exceptions import NetworkError, ValidationError
from tools.resources import managed_network
from tools.retry import network_retry
from tools.utils import encoding_url, isblank, trim

_HTTP_SESSION = requests.Session()
_HTTP_SESSION.trust_env = False
_HTTP_PROXY = ""


def merge_headers(*header_sets: Optional[Mapping[str, Any]]) -> CaseInsensitiveDict:
    """Merge header mappings case-insensitively with later values taking precedence."""
    headers = CaseInsensitiveDict()
    for values in header_sets:
        if isinstance(values, Mapping):
            headers.update(values)

    return headers


def _new_session(proxy: str = "") -> requests.Session:
    session = requests.Session()
    session.trust_env = False
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})
    return session


def http_error_status(error: requests.exceptions.HTTPError) -> int:
    response = getattr(error, "response", None)
    return response.status_code if response is not None else 0


def http_error_message(error: requests.exceptions.HTTPError) -> str:
    response = getattr(error, "response", None)
    if response is None:
        return str(error)

    try:
        message = response.text.removeprefix("\n").removesuffix("\n")
        if len(message) > 300:
            message = message[:300]
    except Exception:
        message = ""

    return message or response.reason or str(error)


def configure_proxy(proxy: Optional[str]) -> str:
    """Configure the shared HTTP session and return a sanitized proxy label"""
    global _HTTP_SESSION, _HTTP_PROXY

    proxy = trim(proxy)
    if not proxy:
        _HTTP_PROXY = ""
        _HTTP_SESSION = _new_session()
        return ""

    parsed = urllib.parse.urlparse(proxy)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https", "socks5"}:
        raise ValueError("proxy scheme must be one of: http, https, socks5")
    if not parsed.hostname:
        raise ValueError("proxy must include a host")

    try:
        parsed.port
    except ValueError as e:
        raise ValueError(f"invalid proxy port: {e}") from e

    _HTTP_SESSION = _new_session(proxy)
    _HTTP_PROXY = proxy
    return f"{scheme}://{parsed.hostname}:{parsed.port or ''}"


def request(method: str, url: str, timeout: float = 10, **kwargs: Any) -> requests.Response:
    """Send a request through the configured shared session"""
    response = _HTTP_SESSION.request(method=method, url=url, timeout=max(1, timeout), **kwargs)
    response.raise_for_status()
    return response


@network_retry
def http_get(
    url: str,
    headers: Optional[Dict] = None,
    params: Optional[Dict] = None,
    retries: int = 3,
    interval: float = 1.0,
    timeout: float = 10,
) -> str:
    """Perform an HTTP GET with retry classification"""
    if isblank(url):
        raise ValidationError("URL cannot be empty", field="url")

    headers = headers or DEFAULT_HEADERS.copy()
    timeout = max(1, timeout)

    try:
        encoded_url = encoding_url(url)
        if params and isinstance(params, dict):
            data = urllib.parse.urlencode(params)
            separator = "&" if "?" in encoded_url else "?"
            encoded_url += f"{separator}{data}"

        with managed_network(
            request("GET", encoded_url, headers=headers, timeout=timeout), "http_connection"
        ) as response:
            content = response.content
            status_code = response.status_code

            if status_code != 200:
                raise NetworkError(f"HTTP {status_code} error for URL: {url}")

            try:
                return content.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    return gzip.decompress(content).decode("utf-8")
                except Exception:
                    raise NetworkError("Failed to decode response content")

    except requests.exceptions.HTTPError as e:
        code = http_error_status(e)
        reason = http_error_message(e)
        if code == 429:
            raise ConnectionError(f"Rate limit exceeded (HTTP {code})")
        elif code == 404:
            raise FileNotFoundError(f"File not found (HTTP {code}), url: {url}")
        elif code in (401, 403):
            raise NetworkError(f"Authentication failed (HTTP {code})")
        elif code >= 500:
            raise ConnectionError(f"Server error (HTTP {code}): {reason}")
        else:
            raise NetworkError(f"HTTP {code} error: {reason}")
    except requests.exceptions.Timeout as e:
        raise TimeoutError(f"Request timeout: {e}")
    except requests.exceptions.RequestException as e:
        raise ConnectionError(f"Request error: {e}")
    except Exception as e:
        if "timeout" in str(e).lower():
            raise TimeoutError(f"Request timeout: {e}")
        raise NetworkError(f"Unexpected error: {e}")

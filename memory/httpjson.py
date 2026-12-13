"""One small JSON-over-HTTP helper built on urllib.

Every network call in the package goes through :func:`request_json`, so tests can
swap in a fake transport and so error messages never carry headers or keys.

Rules it enforces:

* Only http and https URLs (no ``file:`` URLs), and never a URL with a user name or password in
  it: credentials go in headers, and error messages name the host only.
* Proxy settings from the environment (``HTTP_PROXY``, ``HTTPS_PROXY``) are ignored, so a
  proxy nobody chose cannot see the requests or the keys in their headers.
* Redirects are refused, not followed. A redirect could send the API key in the
  headers on to another host, so the call stops with an error that names the status.
* Credentials (``Authorization``, ``Api-Key``, ``X-Api-Key``) are sent over plain
  ``http://`` only to the machine itself (``localhost``, ``127.0.0.1``, ``::1``) or to a
  host named in ``MEMORY_HTTP_TRUSTED_HOSTS`` (a comma-separated list, meant for a
  private network such as the one Docker Compose creates). Anywhere else needs https.
* The response is read up to a size cap (50 MB by default; ``MEMORY_HTTP_MAX_MB`` or
  the ``max_bytes`` argument change it). A larger answer is an error, not a memory spike.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .errors import ConfigError, NetworkError
from .redact import clean_cut

# transport(method, url, body, headers, timeout) -> (http_status, parsed_json_or_None)
Transport = Callable[[str, str, "dict | None", "dict[str, str]", float], "tuple[int, Any]"]

DEFAULT_MAX_MB = 50
CREDENTIAL_HEADERS = frozenset({"authorization", "api-key", "x-api-key"})
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class RedirectRefused(NetworkError):
    """The server answered with a redirect, which is never followed."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102 - urllib hook
        host = _host(urllib.parse.urlsplit(req.full_url))
        raise RedirectRefused(f"{host} answered with a redirect (HTTP {code}); redirects are not followed. "
                              "Point the URL at the final address.")


# An empty ProxyHandler replaces the default one, which would pick up proxies from the environment.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirects())


def _host(parts: urllib.parse.SplitResult) -> str:
    """The host (and port) of a URL for messages: never the user name or password."""
    host = parts.hostname or "an empty host"
    try:
        port = parts.port
    except ValueError:
        port = None
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{port}" if port else host


def max_response_bytes() -> int:
    raw = os.environ.get("MEMORY_HTTP_MAX_MB", "").strip()
    try:
        mb = float(raw) if raw else DEFAULT_MAX_MB
    except ValueError:
        raise ConfigError("MEMORY_HTTP_MAX_MB must be a number of megabytes") from None
    if mb <= 0:
        raise ConfigError("MEMORY_HTTP_MAX_MB must be more than 0")
    return int(mb * 1024 * 1024)


def _trusted_http_hosts() -> set[str]:
    extra = os.environ.get("MEMORY_HTTP_TRUSTED_HOSTS", "")
    return set(LOCAL_HOSTS) | {h.strip().lower() for h in extra.split(",") if h.strip()}


def check_credentials_transport(parts: urllib.parse.SplitResult, headers: dict[str, str]) -> None:
    """Refuse to send a credential header over plain http to a host that is not local or trusted."""
    if parts.scheme != "http":
        return
    if not any(k.lower() in CREDENTIAL_HEADERS and v for k, v in headers.items()):
        return
    if (parts.hostname or "").lower() not in _trusted_http_hosts():
        raise ConfigError(f"refusing to send a credential to {parts.hostname} over plain http: use https "
                          "(or list a private host in MEMORY_HTTP_TRUSTED_HOSTS)")


def _read_capped(resp, limit: int, host: str) -> bytes:
    raw = resp.read(limit + 1)
    if len(raw) > limit:
        raise NetworkError(f"{host} sent more than the {limit}-byte cap (MEMORY_HTTP_MAX_MB); the answer was not read")
    return raw


def request_json(method: str, url: str, body: dict | None = None,
                 headers: dict[str, str] | None = None, timeout: float = 30.0,
                 max_bytes: int | None = None) -> tuple[int, Any]:
    """Send one request and return ``(status, parsed JSON or None)``.

    A connection problem raises :class:`NetworkError` that names the host, never the headers.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"unsupported URL scheme for {_host(parts)}: use http or https")
    if "@" in parts.netloc:
        raise ConfigError(f"refusing a URL with a user name or password for {_host(parts)}: "
                          "put the credential in its setting (it is sent as a header), not in the URL")
    host = _host(parts)
    hdrs = {"Accept": "application/json", **(headers or {})}
    check_credentials_transport(parts, hdrs)
    limit = max_bytes if max_bytes is not None else max_response_bytes()
    data = None if body is None else json.dumps(body).encode("utf-8")
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:  # scheme checked above
            raw, status = _read_capped(resp, limit, host), resp.status
    except urllib.error.HTTPError as err:
        if 300 <= err.code < 400:
            raise RedirectRefused(f"{host} answered with a redirect (HTTP {err.code}); redirects are not "
                                  "followed. Point the URL at the final address.") from None
        raw, status = _read_capped(err, limit, host), err.code
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        reason = getattr(err, "reason", None) or err.__class__.__name__
        raise NetworkError(f"cannot reach {host}: {clean_cut(str(reason), 200)}") from None
    if not raw:
        return status, None
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, {"_raw": clean_cut(raw[:4000].decode("utf-8", "replace"), 200)}

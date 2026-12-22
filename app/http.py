"""Shared HTTP request helpers for the ADO and GitHub clients."""

from __future__ import annotations

import time

import requests

from .logging_config import log


def _request(session: requests.Session, method: str, url: str, **kwargs) -> requests.Response:
    """HTTP request with retries for rate limiting and transient errors."""
    for attempt in range(6):
        resp = session.request(method, url, timeout=60, **kwargs)
        if resp.status_code in (429, 500, 502, 503, 504) or (
            resp.status_code == 403 and "rate limit" in resp.text.lower()
        ):
            wait = int(resp.headers.get("Retry-After", 2 ** attempt))
            log.warning("HTTP %s from %s, retrying in %ss", resp.status_code, url, wait)
            time.sleep(wait)
            continue
        return resp
    return resp


class ApiError(RuntimeError):
    pass


def _check(resp: requests.Response) -> requests.Response:
    if not resp.ok:
        raise ApiError(f"{resp.request.method} {resp.url} -> {resp.status_code}: {resp.text[:500]}")
    return resp



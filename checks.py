"""Autonomous verification checks run when a ticket is created.

Currently: saga site reachability (cached for 60 seconds so bursts of
tickets do not hammer the site). Results are recorded on the ticket
and shown to admins; users only see a plain-language summary.
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request

SITE_URL = "https://saga.slayyou.cv/"
_CACHE: dict = {"ts": 0.0, "result": None}
_CACHE_TTL = 60.0


def _probe(url: str, timeout: float) -> dict:
    started = time.time()
    result = {"url": url, "ok": False, "status_code": 0, "latency_ms": 0, "error": ""}
    request = urllib.request.Request(
        url, headers={"User-Agent": "csx-ticket-check/1.0"}, method="GET"
    )
    try:
        with urllib.request.build_opener().open(request, timeout=timeout) as response:
            result["status_code"] = int(response.status)
            result["ok"] = 200 <= result["status_code"] < 400
            response.read(2048)
    except urllib.error.HTTPError as exc:
        result["status_code"] = int(exc.code)
        result["ok"] = 200 <= result["status_code"] < 400
        result["error"] = f"HTTP {exc.code}"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:200]
    result["latency_ms"] = int((time.time() - started) * 1000)
    return result


def check_site(url: str = SITE_URL, timeout: float = 4.0) -> dict:
    now = time.time()
    if _CACHE["result"] is not None and now - _CACHE["ts"] < _CACHE_TTL:
        return dict(_CACHE["result"])
    result = _probe(url, timeout)
    if not result["ok"] and result["status_code"] == 0:
        # One retry on network-level failure: a single timeout through
        # the egress proxy must not declare the site down (false P0).
        result = _probe(url, timeout)
    _CACHE["ts"] = now
    _CACHE["result"] = dict(result)
    return result


def site_summary(check: dict) -> str:
    if check.get("ok"):
        return f"站点核查：saga.slayyou.cv 可达（HTTP {check['status_code']}，{check['latency_ms']}ms）"
    if check.get("status_code"):
        return f"站点核查：saga.slayyou.cv 返回 HTTP {check['status_code']}，疑似站点侧异常"
    return f"站点核查：saga.slayyou.cv 未能连通（{check.get('error', 'unknown')}），疑似站点或线路异常"

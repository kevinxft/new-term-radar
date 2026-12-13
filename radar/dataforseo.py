"""Direct DataForSEO v3 API backend: first choice for all DataForSEO calls when DATAFORSEO_API_KEY
(or DATAFORSEO_LOGIN + DATAFORSEO_PASSWORD) is set.

Accepts the same credential convention as self-hosted OpenSEO:
- DATAFORSEO_API_KEY: Base64(login:password), raw "login:password", or "Basic <base64>"
- DATAFORSEO_LOGIN + DATAFORSEO_PASSWORD: encoded to HTTP Basic automatically

Security & cost guardrails:
- Refuses redirects so Basic credentials never leave api.dataforseo.com (or DATAFORSEO_BASE_URL).
- Optional DATAFORSEO_MAX_RUN_USD caps cumulative direct DataForSEO spend per process run.
- Supports Google search operators (site:, inurl:, etc.) directly without proxy refusal.
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

from . import UA
from .aisa import AisaError

BASE = os.environ.get("DATAFORSEO_BASE_URL", "https://api.dataforseo.com").rstrip("/")
TIMEOUT = 120
RETRY_WAIT_MAX = 20
OK = 20000
FATAL = (401, 402, 403, 404)

# Router tool name -> DataForSEO v3 live endpoint path.
ENDPOINTS: dict[str, str] = {
    "post_dataforseo_serp_google_organic_live": "/v3/serp/google/organic/live/advanced",
    "post_dataforseo_serp_google_organic_live_regular": "/v3/serp/google/organic/live/regular",
    "post_dataforseo_labs_google_keyword_overview_live": "/v3/dataforseo_labs/google/keyword_overview/live",
    "post_dataforseo_keywords_gads_search_volume_live": "/v3/keywords_data/google_ads/search_volume/live",
    "post_dataforseo_keywords_trends_explore_live": "/v3/keywords_data/dataforseo_trends/explore/live",
    "post_dataforseo_keywords_trends_subregion_interests_live": "/v3/keywords_data/dataforseo_trends/subregion_interests/live",
    "post_dataforseo_backlinks_backlinks_live": "/v3/backlinks/backlinks/live",
    "post_dataforseo_backlinks_referring_domains_live": "/v3/backlinks/referring_domains/live",
}

_RUN_SPENT_MICROS = 0


class DataForSeoError(AisaError):
    """A direct DataForSEO call that failed or exceeded the run budget guardrail."""


class _Refused(DataForSeoError):
    def __init__(self, message: str, status: int, retry_after: float = 0.0):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise DataForSeoError("DataForSEO redirect refused: credentials stay on the configured host")


_OPENER = urllib.request.build_opener(_NoRedirect())


def auth_header() -> str:
    """Resolve HTTP Basic Authorization header from DATAFORSEO_API_KEY or LOGIN+PASSWORD."""
    raw = os.environ.get("DATAFORSEO_API_KEY", "").strip()
    if raw:
        if raw.lower().startswith("basic "):
            return "Basic " + raw[6:].strip()
        if ":" in raw:
            token = base64.b64encode(raw.encode("utf-8")).decode("ascii")
            return f"Basic {token}"
        return f"Basic {raw}"
    login = os.environ.get("DATAFORSEO_LOGIN", "").strip()
    password = os.environ.get("DATAFORSEO_PASSWORD", "").strip()
    if login and password:
        token = base64.b64encode(f"{login}:{password}".encode("utf-8")).decode("ascii")
        return f"Basic {token}"
    return ""


def key() -> str:
    """Non-empty when direct DataForSEO credentials are configured."""
    return auth_header()


def sells(tool: str, args: dict | None = None) -> bool:
    """Direct DataForSEO handles every mapped DataForSEO tool, including search operators."""
    return tool in ENDPOINTS


def reset_run_spend() -> None:
    """Reset the in-process cumulative spend counter (mainly for tests)."""
    global _RUN_SPENT_MICROS
    _RUN_SPENT_MICROS = 0


def run_spent_micros() -> int:
    return _RUN_SPENT_MICROS


def _budget_cap_micros() -> int | None:
    raw = os.environ.get("DATAFORSEO_MAX_RUN_USD", "").strip()
    if not raw:
        return None
    try:
        cap = int((Decimal(raw) * 1_000_000).to_integral_value())
        return cap if cap > 0 else None
    except InvalidOperation:
        return None


def _check_budget() -> None:
    cap = _budget_cap_micros()
    if cap is not None and _RUN_SPENT_MICROS >= cap:
        raise DataForSeoError(
            f"DataForSEO run budget cap reached: spent ${_RUN_SPENT_MICROS / 1_000_000:.4f} "
            f">= limit ${cap / 1_000_000:.4f} (DATAFORSEO_MAX_RUN_USD)"
        )


def _cost_micros(body: dict) -> int:
    raw = body.get("cost")
    if raw is None:
        t = (body.get("tasks") or [{}])[0] or {}
        raw = t.get("cost")
    if raw is None:
        return 0
    try:
        return int((Decimal(str(raw)) * 1_000_000).to_integral_value())
    except InvalidOperation:
        return 0


def _post_once(endpoint: str, tasks: list[dict]) -> dict:
    hdr = auth_header()
    if not hdr:
        raise DataForSeoError("no DataForSEO credentials: set DATAFORSEO_API_KEY or DATAFORSEO_LOGIN + DATAFORSEO_PASSWORD")
    url = BASE + ("/" + endpoint.lstrip("/"))
    req = urllib.request.Request(
        url,
        data=json.dumps(tasks).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": hdr,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": UA,
        },
    )
    try:
        with _OPENER.open(req, timeout=TIMEOUT) as res:
            answer = json.load(res)
    except urllib.error.HTTPError as exc:
        wait = 0.0
        try:
            wait = float(exc.headers.get("Retry-After") or 0) if exc.headers else 0.0
        except (TypeError, ValueError):
            pass
        try:
            detail = " ".join(exc.read().decode("utf-8", "replace").split())[:200]
        except OSError:
            detail = "no detail"
        raise _Refused(f"DataForSEO HTTP {exc.code}: {detail}", exc.code, wait) from None
    except (OSError, ValueError) as exc:
        raise _Refused(f"DataForSEO {type(exc).__name__}: {exc}", 0) from None
    if not isinstance(answer, dict):
        raise DataForSeoError("DataForSEO returned a non-object JSON payload")
    return answer


def _post(endpoint: str, tasks: list[dict]) -> tuple[dict, int]:
    """POST one live batch with one retry on transient 429/5xx/network errors."""
    global _RUN_SPENT_MICROS
    _check_budget()
    try:
        body = _post_once(endpoint, tasks)
    except _Refused as exc:
        if exc.status in FATAL or (exc.status not in (0, 429) and exc.status < 500):
            raise
        time.sleep(min(exc.retry_after or 2.0, RETRY_WAIT_MAX))
        body = _post_once(endpoint, tasks)
    cost = _cost_micros(body)
    _RUN_SPENT_MICROS += cost
    return body, cost


def call(calls: list[dict]) -> tuple[dict[str, dict], int]:
    """Direct equivalent of aisa.call() / glasser.call() for mapped DataForSEO tools."""
    out: dict[str, dict] = {}
    cost = 0
    errors: list[str] = []
    for c in calls:
        tool = c["tool"]
        endpoint = ENDPOINTS[tool]
        args = c.get("arguments") or {}
        tasks = args.get("body") if isinstance(args.get("body"), list) and args.get("body") else [args]
        try:
            body, spent = _post(endpoint, tasks)
            out[c["call_id"]] = body
            cost += spent
        except _Refused as exc:
            if exc.status in FATAL or exc.status == 429 or exc.status >= 500 or exc.status == 0:
                raise
            errors.append(f"{tool}: {exc}")
        except DataForSeoError as exc:
            if "budget cap reached" in str(exc):
                raise
            errors.append(f"{tool}: {exc}")
    if errors and not out:
        raise DataForSeoError(errors[0][:300])
    return out, cost


def rest(path: str, task: dict) -> tuple[dict, int]:
    """Direct DataForSEO v3 live task: (its first result, cost in micro-USD)."""
    clean = path.lstrip("/")
    endpoint = clean if clean.startswith("v3/") else f"v3/{clean}"
    body, cost = _post(endpoint, [task])
    t = (body.get("tasks") or [{}])[0] or {}
    if body.get("status_code") != OK or t.get("status_code") != OK:
        msg = t.get("status_message") or body.get("status_message") or body or "no answer"
        raise DataForSeoError(str(msg)[:200])
    return (t.get("result") or [{}])[0] or {}, cost

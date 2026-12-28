#!/usr/bin/env python3
"""
Fase A1: Cliente de cuenta, membresía Priority y telemetría de colas de GarlicSaves.

Endpoints verificados:
  - GET /api/v1/stats    -> workers online, colas Free/Priority, cooldown y tasas por operación
  - GET /api/v1/account  -> estado de cuenta, plan Priority, expiración y cupos

GPL-3.0-or-later
"""

from __future__ import annotations

import email.utils
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional

from .oracle_relay import DEFAULT_SERVER_URL, USER_AGENT

DAY_MS = 86_400_000.0

MSG_SUSPENDED = (
    "GarlicSaves cerró temporalmente la cola gratuita. "
    "Las operaciones requieren Priority Queue o un oráculo local (PS5 con JB)."
)
MSG_DAILY_LIMIT = (
    "Alcanzaste el límite diario gratuito de GarlicSaves (50 trabajos/día). "
    "Inténtalo mañana, usa Priority Queue o un oráculo local."
)

PLAN_LABELS = {
    "monthly": "Priority Mensual",
    "oneTime": "Priority (Pago único 30d)",
    "dayPass": "Pase 24 horas",
    "supporter": "Supporter (65d)",
    "singleUse": "Pack de trabajos",
    "unknown": "Plan personalizado",
}

_DAILY_LIMIT_RE = re.compile(
    r"\b(?:daily|per[- ]day|today|24 ?h(?:ours)?)\b[^\n]{0,60}\b(?:limit|quota|jobs?)\b"
    r"|\b(?:limit|quota)\b[^\n]{0,60}\b(?:daily|per[- ]day|today|24 ?h(?:ours)?)\b",
    re.IGNORECASE,
)
_FULL_RE = re.compile(
    r"\b(?:full|cool[- ]?down|re-?opens?|at capacity|try again in)\b",
    re.IGNORECASE,
)
_SUSPENDED_RE = re.compile(
    r"\bsuspend(?:ed|s)?\b|until further notice"
    r"|free (?:queue|tier|jobs|submissions)[^.]{0,40}\b(?:paused|disabled|unavailable|not available|stopped)\b"
    r"|(?:priority|supporters?|paid|subscribers?)(?: members)? only"
    r"|only (?:for )?(?:priority|supporters?|paid|subscribers?)",
    re.IGNORECASE,
)


def is_daily_limit_error(text: str) -> bool:
    return bool(_DAILY_LIMIT_RE.search(text or ""))


def is_suspended_error(text: str) -> bool:
    msg = text or ""
    return (not _FULL_RE.search(msg)) and bool(_SUSPENDED_RE.search(msg))


def https_origin(server_url: str) -> str:
    raw = (server_url or "").strip()
    try:
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme == "https" and parsed.netloc:
            return f"https://{parsed.netloc}"
    except ValueError:
        pass
    return DEFAULT_SERVER_URL


def priority_pages(server_url: str = DEFAULT_SERVER_URL) -> dict[str, str]:
    origin = https_origin(server_url)
    return {
        "get": f"{origin}/donate/priority",
        "manage": f"{origin}/account",
    }


def _build_opener(proxy_url: str) -> urllib.request.OpenerDirector:
    proxy = (proxy_url or "").strip()
    if proxy:
        if "://" not in proxy:
            proxy = f"http://{proxy}"
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        )
    return urllib.request.build_opener()


def _get_json(
    url: str,
    headers: dict[str, str],
    *,
    proxy_url: str = "",
    timeout: int = 15,
    max_bytes: int = 2 * 1024 * 1024,
) -> tuple[int, Any]:
    opener = _build_opener(proxy_url)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json", **headers},
        method="GET",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.status
            raw = resp.read(max_bytes).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        status = err.code
        raw = err.read(max_bytes).decode("utf-8", errors="replace")
    except TimeoutError as err:
        raise TimeoutError("GarlicSaves no respondió a tiempo.") from err
    except (urllib.error.URLError, OSError) as err:
        raise RuntimeError(f"Error de conexión con GarlicSaves: {err}") from err

    try:
        data = json.loads(raw) if raw else {}
    except ValueError as err:
        raise RuntimeError(
            f"GarlicSaves devolvió una respuesta inválida (HTTP {status})."
        ) from err
    return status, data


# ---------------------------------------------------------------------------
# Parseo de fechas, plan y membresía (fiel a garlic.rs)
# ---------------------------------------------------------------------------


def _as_uint(val: Any) -> Optional[int]:
    if isinstance(val, bool):
        return None
    if isinstance(val, int) and 0 <= val < (1 << 53):
        return val
    return None


def _as_total(val: Any) -> Optional[int]:
    if isinstance(val, str) and 1 <= len(val) <= 15 and val.isdigit():
        return int(val)
    return _as_uint(val)


def _as_rate(val: Any) -> str:
    if not isinstance(val, str) or not val.endswith("%"):
        return ""
    num = val[:-1]
    try:
        f = float(num)
        return val if 0.0 <= f <= 100.0 else ""
    except ValueError:
        return ""


def _parse_date_ms(value: Any) -> Optional[float]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 64:
        return None
    # ISO 8601 / RFC 3339
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.timestamp() * 1000.0
    except ValueError:
        pass
    # RFC 2822
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() * 1000.0
    except (TypeError, ValueError):
        return None


def _iso_from_ms(ms: Optional[float]) -> Optional[str]:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).isoformat(
        timespec="seconds"
    )


def _normalize_plan(raw: Any) -> str:
    kind = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    mapping = {
        "monthly": "monthly",
        "one_time": "oneTime",
        "onetime": "oneTime",
        "one_off": "oneTime",
        "oneoff": "oneTime",
        "day_pass": "dayPass",
        "daypass": "dayPass",
        "24h": "dayPass",
        "24_hour": "dayPass",
        "24_hour_pass": "dayPass",
        "pass_24h": "dayPass",
        "supporter": "supporter",
        "supporter_65": "supporter",
        "supporter_65_days": "supporter",
        "single": "singleUse",
        "single_use": "singleUse",
        "pack": "singleUse",
        "job_pack": "singleUse",
        "jobs_pack": "singleUse",
    }
    if kind in mapping:
        return mapping[kind]
    for suffix in ("_jobs", "_job"):
        if kind.endswith(suffix):
            head = kind[: -len(suffix)]
            if head.isdigit():
                return "singleUse"
    return "unknown"


def _parse_allowance(limits: Any) -> Optional[dict[str, int]]:
    if not isinstance(limits, dict):
        return None
    lim = _as_uint(limits.get("single_use_job_limit"))
    used = _as_uint(limits.get("single_use_jobs_used"))
    left = _as_uint(limits.get("single_use_jobs_remaining"))
    if (
        lim is not None
        and used is not None
        and left is not None
        and lim > 0
        and (used + left == lim)
    ):
        return {"limit": lim, "used": used, "remaining": left}
    return None


def parse_account_response(data: dict, now_ms: Optional[float] = None) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Respuesta de cuenta inválida.")
    username = str(data.get("username") or "").strip()
    supporter = data.get("supporter")
    if not username or len(username) > 512 or not isinstance(supporter, bool):
        raise ValueError("GarlicSaves envió detalles de cuenta no reconocidos.")

    now = time.time() * 1000.0 if now_ms is None else now_ms
    plan = _normalize_plan(data.get("subscription_type"))
    exp_ms = _parse_date_ms(data.get("supporter_until"))
    renew_ms = _parse_date_ms(data.get("next_renewal"))
    auto_renew = (
        data.get("auto_renew") if isinstance(data.get("auto_renew"), bool) else None
    )

    raw_allowance = _parse_allowance(data.get("limits"))
    allowance = raw_allowance if plan in ("singleUse", "dayPass") else None
    used_up = bool(allowance is not None and allowance["remaining"] == 0)
    active = bool(supporter and (exp_ms is None or exp_ms > now) and not used_up)

    if not active and not used_up and (exp_ms is None or exp_ms > now):
        membership: dict[str, Any] = {
            "state": "none",
            "plan": plan,
            "planLabel": "Gratis (Free)",
        }
    else:
        left_ms = max(0.0, exp_ms - now) if exp_ms is not None else None
        span_days = {
            "monthly": 30.0,
            "oneTime": 30.0,
            "dayPass": 1.0,
            "supporter": 65.0,
        }.get(plan, 0.0)
        span_ms = span_days * DAY_MS
        one_payment = plan in ("oneTime", "singleUse", "dayPass", "supporter")

        days_left = int(-(-left_ms // DAY_MS)) if left_ms is not None else None
        hours_left = int(-(-left_ms // 3_600_000.0)) if left_ms is not None else None
        time_frac = (
            max(0.0, min(1.0, left_ms / span_ms))
            if (left_ms is not None and span_ms > 0.0 and active)
            else None
        )
        membership = {
            "state": "active" if active else "expired",
            "plan": plan,
            "planLabel": PLAN_LABELS.get(plan, "Priority"),
            "expiresAt": _iso_from_ms(exp_ms),
            "daysLeft": days_left,
            "hoursLeft": hours_left,
            "timeFraction": round(time_frac, 4) if time_frac is not None else None,
            "allowance": allowance,
            "usedUp": used_up,
            "autoRenew": False if one_payment else auto_renew,
            "nextRenewal": (
                _iso_from_ms(renew_ms) if (active and auto_renew is True) else None
            ),
        }

    return {
        "state": "ok",
        "username": username,
        "priorityActive": active,
        "membership": membership,
        "checked": _iso_from_ms(now),
    }


def parse_stats_response(data: dict, now_ms: Optional[float] = None) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Estadísticas inválidas.")
    queued = _as_uint(data.get("queued"))
    workers = _as_uint(data.get("workers_online"))
    if queued is None or workers is None:
        raise ValueError("GarlicSaves envió estadísticas con formato desconocido.")

    now = time.time() * 1000.0 if now_ms is None else now_ms
    ts = data.get("timestamp")
    updated_ms = float(ts) * 1000.0 if isinstance(ts, (int, float)) and ts > 0 else now

    limit = None
    for key in (
        "free_queue_limit",
        "free_queue_max",
        "free_queue_capacity",
        "free_queue_size",
    ):
        cand = _as_total(data.get(key))
        if cand is not None and 1 <= cand <= 100_000:
            limit = cand
            break

    level = "down" if workers == 0 else ("busy" if (queued / workers) >= 0.5 else "ok")
    free_queued = _as_uint(data.get("free_queued")) or 0
    free_closed = data.get("free_queue_closed") is True
    free_cooldown = data.get("free_queue_cooldown") is True
    free_reopen = _as_uint(data.get("free_queue_reopen_in")) or 0
    free_suspended = bool(
        free_closed and free_queued == 0 and not free_cooldown and free_reopen == 0
    )

    stats_block = data.get("stats") if isinstance(data.get("stats"), dict) else {}
    operations: list[dict] = []
    seen_ops: set[str] = set()
    raw_ops = data.get("op_stats") if isinstance(data.get("op_stats"), list) else []
    for item in raw_ops[:100]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("operation") or "").strip()
        done = _as_total(item.get("done"))
        failed = _as_total(item.get("failed"))
        total = _as_total(item.get("total"))
        if (
            not name
            or len(name) > 80
            or done is None
            or failed is None
            or total is None
        ):
            continue
        if done > total or failed > total or name in seen_ops:
            continue
        seen_ops.add(name)
        operations.append(
            {
                "operation": name,
                "done": done,
                "failed": failed,
                "total": total,
                "rate": _as_rate(item.get("rate")),
            }
        )
    operations.sort(key=lambda x: -x["total"])

    return {
        "state": "ok",
        "queued": queued,
        "workersOnline": workers,
        "onlineNow": _as_uint(data.get("online_now")),
        "freeQueued": free_queued,
        "freeQueueLimit": limit,
        "freeRunning": _as_uint(data.get("free_running")),
        "freeQueueClosed": free_closed,
        "freeQueueCooldown": free_cooldown,
        "freeQueueReopenIn": free_reopen,
        "freeQueueSuspended": free_suspended,
        "priorityQueued": _as_uint(data.get("priority_queued")) or 0,
        "priorityRunning": _as_uint(data.get("priority_running")) or 0,
        "successRate": _as_rate(stats_block.get("rate")),
        "jobsPerMinute": (
            stats_block.get("spm")
            if isinstance(stats_block.get("spm"), (int, float))
            else None
        ),
        "pprPerMinute": stats_block.get("ppr_submissions_per_min"),
        "savesPerMinute": stats_block.get("save_submissions_per_min"),
        "updated": _iso_from_ms(updated_ms),
        "fresh": (-60_000.0 <= (now - updated_ms) <= 600_000.0),
        "level": level,
        "operations": operations,
    }


# ---------------------------------------------------------------------------
# Cliente con caché ligera (TTL 4s para stats, TTL 15s para account)
# ---------------------------------------------------------------------------


class GarlicSavesClient:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stats_cache: Optional[tuple[float, str, dict]] = None
        self._account_cache: Optional[tuple[float, str, dict]] = None

    def invalidate_account(self) -> None:
        with self._lock:
            self._account_cache = None

    def read_stats(
        self,
        server_url: str = DEFAULT_SERVER_URL,
        proxy_url: str = "",
        force: bool = False,
    ) -> dict:
        origin = https_origin(server_url)
        with self._lock:
            if not force and self._stats_cache is not None:
                at, cached_origin, val = self._stats_cache
                if cached_origin == origin and (time.monotonic() - at) < 4.0:
                    return val
        try:
            status, data = _get_json(
                f"{origin}/api/v1/stats", {}, proxy_url=proxy_url, timeout=15
            )
            if not (200 <= status < 300):
                raise RuntimeError(f"Estadísticas no disponibles (HTTP {status}).")
            parsed = parse_stats_response(data)
            with self._lock:
                self._stats_cache = (time.monotonic(), origin, parsed)
            return parsed
        except Exception as exc:  # noqa: BLE001
            return {"state": "unavailable", "error": str(exc)}

    def read_account(
        self,
        *,
        server_url: str = DEFAULT_SERVER_URL,
        worker_key: str = "",
        installation_id: str = "",
        proxy_url: str = "",
        force: bool = False,
    ) -> dict:
        key = (worker_key or "").strip()
        if not key:
            return {"state": "unauthorized", "priorityActive": False}

        origin = https_origin(server_url)
        cache_key = f"{origin}|{key[:12]}|{installation_id.strip()}"
        with self._lock:
            if not force and self._account_cache is not None:
                at, ckey, val = self._account_cache
                if ckey == cache_key and (time.monotonic() - at) < 15.0:
                    return val

        headers = {
            "X-Worker-Key": key,
            "Cache-Control": "no-store",
        }
        if installation_id.strip():
            headers["X-Installation-Id"] = installation_id.strip()

        try:
            status, data = _get_json(
                f"{origin}/api/v1/account",
                headers,
                proxy_url=proxy_url,
                timeout=12,
                max_bytes=64 * 1024,
            )
            if status in (401, 403):
                return {"state": "rejected", "priorityActive": False}
            if not (200 <= status < 300):
                raise RuntimeError(f"Estado de cuenta no disponible (HTTP {status}).")
            parsed = parse_account_response(data)
            with self._lock:
                self._account_cache = (time.monotonic(), cache_key, parsed)
            return parsed
        except Exception as exc:  # noqa: BLE001
            return {"state": "unavailable", "priorityActive": False, "error": str(exc)}

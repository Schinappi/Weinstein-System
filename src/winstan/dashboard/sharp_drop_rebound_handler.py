"""Sharp-drop / common-support rebound scan/backtest endpoint.

镜像 crash_rebound_handler：独立按需扫描 + 单股回测，不写入 phase1 快照。
"""
from __future__ import annotations

import threading
import time
import uuid

import pandas as pd

from winstan.calendar.trading_calendar import clean_daily_bars
from winstan.config import AppConfig
from winstan.rules.sharp_drop_rebound import (
    analyze_sharp_drop_rebound,
    load_sharp_drop_rebound_params,
    sharp_drop_rebound_config_signature,
)


_sdr_scan_jobs: dict[str, dict] = {}
_sdr_scan_jobs_by_date: dict[str, str] = {}
_sdr_scan_result_cache: dict[str, dict] = {}
_sdr_scan_lock = threading.Lock()
SDR_SCAN_TOP_N = 100
SDR_SCAN_RESULT_VERSION = 6


def _is_current_sdr_scan_result(payload: dict | None) -> bool:
    return (
        isinstance(payload, dict)
        and int(payload.get("sdr_scan_result_version") or 0) == SDR_SCAN_RESULT_VERSION
        and str(payload.get("sdr_config_signature") or "") == sharp_drop_rebound_config_signature()
    )


def run_sharp_drop_rebound_for_symbols(
    store,
    config: AppConfig,
    symbols_str: str,
    target_date: str,
    reuse_scan: bool = False,
    force_refresh: bool = False,
    name_lookup=None,
    snapshot_loader=None,
    snapshot_saver=None,
) -> dict:
    lines = [line.strip() for line in symbols_str.replace("\r\n", "\n").split("\n") if line.strip()]
    sym_date_pairs: list[tuple[str, str]] = []
    for line in lines:
        parts = line.replace(",", " ").split()
        if len(parts) >= 2:
            symbol = parts[0].strip().upper()
            dt = parts[1].strip()
        elif target_date:
            symbol = parts[0].strip().upper() if parts else ""
            dt = target_date
        else:
            continue
        if symbol:
            sym_date_pairs.append((_normalize_symbol(symbol), dt))

    resolved_target_date = _resolve_display_target_date(sym_date_pairs, fallback=target_date)
    if not sym_date_pairs:
        if target_date:
            if reuse_scan:
                return _get_or_start_sdr_scan_job(
                    store,
                    config,
                    target_date,
                    force_refresh=force_refresh,
                    name_lookup=name_lookup,
                    snapshot_loader=snapshot_loader,
                    snapshot_saver=snapshot_saver,
                )
            return _start_sdr_scan_job(
                store,
                config,
                target_date,
                name_lookup=name_lookup,
                snapshot_saver=snapshot_saver,
            )
        return {"items": [], "error": "请输入代码和日期", "count": 0}

    items = [
        _evaluate_symbol(store, config, symbol, dt_str, name_lookup=name_lookup, include_non_candidate=True)
        for symbol, dt_str in sym_date_pairs
    ]
    items.sort(key=lambda item: item.get("sharp_drop_rebound_score") or 0, reverse=True)
    return {
        "items": items,
        "count": len(items),
        "target_date": resolved_target_date,
        "mode": "manual",
        "error": "",
        "sdr_scan_result_version": SDR_SCAN_RESULT_VERSION,
        "sdr_config_signature": sharp_drop_rebound_config_signature(),
    }


def run_sharp_drop_rebound_scan(
    store,
    config: AppConfig,
    target_date: str,
    name_lookup=None,
    job_id: str | None = None,
) -> dict:
    cutoff = pd.Timestamp(target_date)
    if pd.isna(cutoff):
        return {"items": [], "error": f"无效日期: {target_date}", "count": 0}

    all_symbols = [symbol for symbol in store.list_cached_symbols("daily_bars") if _is_scan_symbol_allowed(symbol, config)]
    params = load_sharp_drop_rebound_params()
    candidates: list[dict[str, object]] = []
    _update_sdr_scan_job_progress(job_id, processed=0, total=len(all_symbols), candidates_total=0)
    started_at = time.perf_counter()

    for processed, symbol in enumerate(all_symbols, start=1):
        try:
            item = _evaluate_symbol(
                store,
                config,
                symbol,
                target_date,
                name_lookup=name_lookup,
                include_non_candidate=False,
                params=params,
            )
            if item.get("sharp_drop_rebound_candidate"):
                candidates.append(item)
        except Exception:
            pass
        finally:
            _update_sdr_scan_job_progress(
                job_id,
                processed=processed,
                total=len(all_symbols),
                candidates_total=len(candidates),
            )

    candidates.sort(
        key=lambda item: (
            float(item.get("sharp_drop_rebound_score") or 0),
            int(item.get("sharp_drop_rebound_touch_count") or 0),
            float(item.get("sharp_drop_rebound_avg_rebound_pct") or 0),
        ),
        reverse=True,
    )
    top_candidates = candidates[:SDR_SCAN_TOP_N]
    return {
        "items": top_candidates,
        "count": len(top_candidates),
        "target_date": target_date,
        "scanned": len(all_symbols),
        "mode": "scan",
        "elapsed": round(time.perf_counter() - started_at, 1),
        "candidates_total": len(candidates),
        "error": "",
        "sdr_scan_result_version": SDR_SCAN_RESULT_VERSION,
        "sdr_config_signature": sharp_drop_rebound_config_signature(),
    }


def get_sharp_drop_rebound_scan_status(job_id: str) -> dict:
    with _sdr_scan_lock:
        job = _sdr_scan_jobs.get(job_id)
    if job is None:
        return {"status": "not_found"}
    if job.get("status") == "done":
        return job["result"]
    if job.get("status") == "error":
        return {
            "status": "error",
            "job_id": job_id,
            "target_date": job.get("target_date"),
            "error": str(job.get("error") or "sharp drop rebound scan failed"),
        }
    started_at = float(job.get("started_at") or time.time())
    return {
        "status": job.get("status", "running"),
        "job_id": job_id,
        "target_date": job.get("target_date"),
        "started_at": started_at,
        "elapsed_seconds": round(max(0.0, time.time() - started_at), 1),
        "processed": int(job.get("processed") or 0),
        "total": int(job.get("total") or 0),
        "candidates_total": int(job.get("candidates_total") or 0),
    }


def _evaluate_symbol(
    store,
    config: AppConfig,
    symbol: str,
    target_date: str,
    *,
    name_lookup=None,
    include_non_candidate: bool,
    params: dict[str, object] | None = None,
) -> dict[str, object]:
    cutoff = pd.Timestamp(target_date)
    if pd.isna(cutoff):
        return {"symbol": symbol, "error": f"无效日期: {target_date}"}

    daily = clean_daily_bars(store.read_symbol_frame("daily_bars", symbol))
    if daily.empty:
        return {"symbol": symbol, "name": _lookup_name(symbol, name_lookup=name_lookup), "error": "无数据"}
    daily["trade_date"] = pd.to_datetime(daily["trade_date"], errors="coerce")
    daily = daily[daily["trade_date"] <= cutoff].copy()
    if len(daily) < 60:
        return {
            "symbol": symbol,
            "name": _lookup_name(symbol, name_lookup=name_lookup),
            "error": f"仅{len(daily)}根日线",
            "available_days": len(daily),
        }

    if params is None:
        params = load_sharp_drop_rebound_params()
    result = analyze_sharp_drop_rebound(daily, params)
    candidate = bool(result.get("sharp_drop_rebound_candidate"))
    if not include_non_candidate and not candidate:
        return {"symbol": symbol, "sharp_drop_rebound_candidate": False}

    latest = daily.sort_values("trade_date").iloc[-1]
    return {
        "symbol": symbol,
        "name": _lookup_name(symbol, name_lookup=name_lookup),
        "latest_date": str(pd.Timestamp(latest.get("trade_date")).date()),
        "available_days": len(daily),
        "close": _optional_float(latest.get("close")),
        "error": "",
        **_serialize_sdr_result(result),
    }


def _serialize_sdr_result(result: dict[str, object]) -> dict[str, object]:
    trend = result.get("trend_context") if isinstance(result.get("trend_context"), dict) else {}
    return {
        "sharp_drop_rebound_candidate": bool(result.get("sharp_drop_rebound_candidate")),
        "sharp_drop_rebound_score": _optional_float(result.get("sharp_drop_rebound_score")) or 0.0,
        "sharp_drop_rebound_grade": str(result.get("sharp_drop_rebound_grade") or "C"),
        "sharp_drop_rebound_reason": str(result.get("reason") or ""),
        "sharp_drop_rebound_support_price": _optional_float(result.get("common_support_price")),
        "sharp_drop_rebound_support_upper": _optional_float(result.get("support_zone_upper")),
        "sharp_drop_rebound_support_lower": _optional_float(result.get("support_zone_lower")),
        "sharp_drop_rebound_touch_count": int(result.get("support_touch_count") or 0),
        "sharp_drop_rebound_deviation_pct": _optional_float(result.get("support_deviation_pct")),
        "sharp_drop_rebound_span_days": int(result.get("support_span_days") or 0),
        "sharp_drop_rebound_first_touch_date": str(result.get("support_first_touch_date") or ""),
        "sharp_drop_rebound_last_touch_date": str(result.get("support_last_touch_date") or ""),
        "sharp_drop_rebound_drop_count": int(result.get("sharp_drop_count") or 0),
        "sharp_drop_rebound_strong_rebound_count": int(result.get("strong_rebound_count") or 0),
        "sharp_drop_rebound_avg_rebound_pct": _optional_float(result.get("avg_rebound_pct")),
        "sharp_drop_rebound_avg_rebound_days": _optional_float(result.get("avg_rebound_days")),
        "sharp_drop_rebound_avg_rebound_speed": _optional_float(result.get("avg_rebound_speed")),
        "sharp_drop_rebound_success_rate": _optional_float(result.get("rebound_success_rate")),
        "sharp_drop_rebound_weakest_rebound_pct": _optional_float(result.get("weakest_rebound_pct")),
        "sharp_drop_rebound_current_distance_pct": _optional_float(result.get("current_distance_pct")),
        "sharp_drop_rebound_score_support": _optional_float(result.get("support_consistency_score")),
        "sharp_drop_rebound_score_rebound": _optional_float(result.get("rebound_strength_score")),
        "sharp_drop_rebound_score_distance": _optional_float(result.get("current_distance_score")),
        "sharp_drop_rebound_trend_quality": _optional_float(trend.get("trend_quality_score")),
        "sharp_drop_rebound_lower_low_count": int(trend.get("lower_low_count") or 0),
        "sharp_drop_rebound_rebound_weakening": bool(trend.get("rebound_weakening")),
    }


def _start_sdr_scan_job(store, config: AppConfig, target_date: str, name_lookup=None, snapshot_saver=None) -> dict:
    job_id = str(uuid.uuid4())[:8]
    with _sdr_scan_lock:
        _sdr_scan_jobs[job_id] = {
            "status": "running",
            "started_at": time.time(),
            "result": None,
            "target_date": target_date,
            "name_lookup": name_lookup,
            "snapshot_saver": snapshot_saver,
            "processed": 0,
            "total": 0,
            "candidates_total": 0,
        }
        _sdr_scan_jobs_by_date[target_date] = job_id
    thread = threading.Thread(target=_run_sdr_scan_async, args=(job_id, store, config, target_date), daemon=True)
    thread.start()
    return {"mode": "scan", "job_id": job_id, "status": "started", "count": 0, "target_date": target_date, "error": ""}


def _get_or_start_sdr_scan_job(
    store,
    config: AppConfig,
    target_date: str,
    force_refresh: bool = False,
    name_lookup=None,
    snapshot_loader=None,
    snapshot_saver=None,
) -> dict:
    with _sdr_scan_lock:
        if not force_refresh:
            cached = _sdr_scan_result_cache.get(target_date)
            if _is_current_sdr_scan_result(cached):
                _fill_names(cached.get("items", []), name_lookup=name_lookup)
                return cached
            existing_job_id = _sdr_scan_jobs_by_date.get(target_date)
            if existing_job_id:
                existing_job = _sdr_scan_jobs.get(existing_job_id, {})
                if existing_job.get("status") in {"running", "started"}:
                    return {
                        "mode": "scan",
                        "job_id": existing_job_id,
                        "status": existing_job.get("status", "running"),
                        "count": 0,
                        "target_date": target_date,
                        "started_at": existing_job.get("started_at"),
                        "elapsed_seconds": round(max(0.0, time.time() - float(existing_job.get("started_at") or time.time())), 1),
                        "processed": int(existing_job.get("processed") or 0),
                        "total": int(existing_job.get("total") or 0),
                        "candidates_total": int(existing_job.get("candidates_total") or 0),
                        "error": "",
                    }
                if existing_job.get("status") == "done" and _is_current_sdr_scan_result(existing_job.get("result")):
                    _fill_names(existing_job["result"].get("items", []), name_lookup=name_lookup)
                    return existing_job["result"]
        if not force_refresh and callable(snapshot_loader):
            persisted = snapshot_loader(target_date)
            if _is_current_sdr_scan_result(persisted) and persisted.get("items"):
                _fill_names(persisted.get("items", []), name_lookup=name_lookup)
                _sdr_scan_result_cache[target_date] = persisted
                return persisted

    return _start_sdr_scan_job(
        store,
        config,
        target_date,
        name_lookup=name_lookup,
        snapshot_saver=snapshot_saver,
    )


def _run_sdr_scan_async(job_id: str, store, config: AppConfig, target_date: str) -> None:
    try:
        with _sdr_scan_lock:
            job = _sdr_scan_jobs.get(job_id, {})
            name_lookup = job.get("name_lookup")
            snapshot_saver = job.get("snapshot_saver")
        result = run_sharp_drop_rebound_scan(store, config, target_date, name_lookup=name_lookup, job_id=job_id)
        _fill_names(result.get("items", []), name_lookup=name_lookup)
        if callable(snapshot_saver):
            try:
                snapshot_saver(target_date, result)
            except Exception:
                pass
        with _sdr_scan_lock:
            _sdr_scan_jobs[job_id] = {"status": "done", "result": result, "elapsed": result.get("elapsed", 0)}
            _sdr_scan_jobs_by_date[target_date] = job_id
            _sdr_scan_result_cache[target_date] = result
    except Exception as exc:
        with _sdr_scan_lock:
            _sdr_scan_jobs[job_id] = {"status": "error", "error": str(exc)}
            if _sdr_scan_jobs_by_date.get(target_date) == job_id:
                _sdr_scan_jobs_by_date.pop(target_date, None)


def _normalize_symbol(symbol: str) -> str:
    normalized = symbol.strip().upper()
    if "." in normalized:
        return normalized
    if normalized.startswith("6"):
        return f"{normalized}.SH"
    if normalized.startswith(("0", "3")):
        return f"{normalized}.SZ"
    return f"{normalized}.BJ"


def _is_scan_symbol_allowed(symbol: str, config: AppConfig) -> bool:
    code = str(symbol or "").split(".", 1)[0]
    excluded = tuple(str(prefix) for prefix in getattr(config.universe, "excluded_symbol_prefixes", []) or ())
    return not (excluded and code.startswith(excluded))


def _lookup_name(symbol: str, name_lookup=None) -> str:
    try:
        if callable(name_lookup):
            return str(name_lookup(symbol) or "")
    except Exception:
        pass
    return ""


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
        return float(value)
    except Exception:
        return None


def _resolve_display_target_date(sym_date_pairs: list[tuple[str, str]], fallback: str) -> str:
    dates = [str(item[1] or "").strip() for item in sym_date_pairs if str(item[1] or "").strip()]
    if not dates:
        return fallback
    unique_dates = list(dict.fromkeys(dates))
    return unique_dates[0] if len(unique_dates) == 1 else "多日期"


def _update_sdr_scan_job_progress(
    job_id: str | None,
    *,
    processed: int | None = None,
    total: int | None = None,
    candidates_total: int | None = None,
) -> None:
    if not job_id:
        return
    with _sdr_scan_lock:
        job = _sdr_scan_jobs.get(job_id)
        if not job or job.get("status") == "done":
            return
        if processed is not None:
            job["processed"] = int(processed)
        if total is not None:
            job["total"] = int(total)
        if candidates_total is not None:
            job["candidates_total"] = int(candidates_total)


def _fill_names(items: list[dict[str, object]], name_lookup=None) -> None:
    for item in items:
        if not item.get("name"):
            item["name"] = _lookup_name(str(item.get("symbol") or ""), name_lookup=name_lookup)

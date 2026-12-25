"""Repeated sharp-drop / common-support rebound structure scoring.

识别「多次急跌 + 相同底部支撑区域 + 强力反弹」的底部需求区结构。

与 demand_support.py 的区别：本模块专门检测「急跌→强反弹」事件，并验证多个
急跌低点是否集中在同一需求区；不把普通的支撑触碰次数当成急跌事件次数。

因果性约束（重要）：所有检测只使用「当日及之前」的数据。ATR 使用急跌起点
时点已经可知的 ATR14；事件的实际低点日期与系统确认日期分开记录。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import threading
from collections.abc import Mapping
from pathlib import Path

import numpy as np
import pandas as pd

# --------------------------------------------------------------------------- #
# 参数配置：默认值 + 可由 config/sharp_drop_rebound.json 覆盖
# --------------------------------------------------------------------------- #
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[3] / "config" / "sharp_drop_rebound.json"

DEFAULT_PARAMS: dict[str, object] = {
    # --- 急跌事件检测 ---
    "min_drop_days": 3,
    "max_drop_days": 15,
    "min_drop_pct": 6.0,
    "min_drop_atr": 2.5,
    "atr_period": 14,
    "peak_lookback": 10,
    # --- 强反弹检测 ---
    "rebound_min_days": 3,
    "rebound_max_days": 15,
    "min_rebound_pct": 6.0,
    "min_rebound_atr": 2.0,
    # --- 共同支撑聚类 ---
    "min_event_separation_days": 10,
    "support_tolerance_min_pct": 1.5,
    "support_tolerance_max_pct": 5.0,
    "support_tolerance_atr_factor": 0.8,
    "min_valid_touches": 2,
    # 最新收盘跌破支撑价超过该幅度（%）时，认为该支撑已失效，切换到下一个支撑位
    "support_break_tolerance_pct": 2.0,
    # --- 评分权重与阈值 ---
    "support_consistency_weight": 40.0,
    "rebound_strength_weight": 35.0,
    "current_distance_weight": 25.0,
    "candidate_min_score": 60.0,
    "grade_s_min_score": 85.0,
    "grade_a_min_score": 70.0,
    "grade_b_min_score": 55.0,
    # --- 跌破支撑扣分 ---
    # 支撑位形成（第 2 次触碰）之后，收盘跌破支撑区下沿的独立次数，每次扣分
    "breakdown_penalty_per_event": 4.0,
    "breakdown_penalty_max": 20.0,
    # --- 回溯窗口 ---
    "lookback_bars": 500,
}

_INT_KEYS = {
    "min_drop_days",
    "max_drop_days",
    "atr_period",
    "peak_lookback",
    "rebound_min_days",
    "rebound_max_days",
    "min_event_separation_days",
    "min_valid_touches",
    "lookback_bars",
}
_FLOAT_KEYS = set(DEFAULT_PARAMS) - _INT_KEYS

_config_cache: dict[str, object] = {"path": "", "signature": None, "params": None}
_config_lock = threading.Lock()


def _resolve_config_path(config_path: str | Path | None = None) -> Path:
    if config_path is not None and str(config_path).strip():
        return Path(config_path)
    env_path = os.environ.get("WINSTAN_SHARP_DROP_REBOUND_CONFIG", "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_CONFIG_PATH


def _normalize_params(raw: Mapping | None) -> dict[str, object]:
    params: dict[str, object] = dict(DEFAULT_PARAMS)
    if isinstance(raw, Mapping):
        for key in DEFAULT_PARAMS:
            if key not in raw or raw[key] is None:
                continue
            try:
                params[key] = int(raw[key]) if key in _INT_KEYS else float(raw[key])
            except (TypeError, ValueError):
                continue

    def _reset(key: str) -> None:
        params[key] = DEFAULT_PARAMS[key]

    # 非法值回退默认值，避免配置写错导致检测/评分异常
    if int(params["min_drop_days"]) < 1:
        _reset("min_drop_days")
    if int(params["max_drop_days"]) < int(params["min_drop_days"]):
        _reset("max_drop_days")
    if int(params["atr_period"]) < 1:
        _reset("atr_period")
    if int(params["peak_lookback"]) < 0:
        _reset("peak_lookback")
    if int(params["rebound_min_days"]) < 0:
        _reset("rebound_min_days")
    if int(params["rebound_max_days"]) < int(params["rebound_min_days"]):
        _reset("rebound_max_days")
    if int(params["min_event_separation_days"]) < 1:
        _reset("min_event_separation_days")
    if int(params["min_valid_touches"]) < 1:
        _reset("min_valid_touches")
    if int(params["lookback_bars"]) < int(params["min_drop_days"]) + 2:
        _reset("lookback_bars")
    for key in (
        "min_drop_pct",
        "min_drop_atr",
        "min_rebound_pct",
        "min_rebound_atr",
        "support_tolerance_atr_factor",
        "support_break_tolerance_pct",
        "breakdown_penalty_per_event",
        "breakdown_penalty_max",
        "support_consistency_weight",
        "rebound_strength_weight",
        "current_distance_weight",
    ):
        if float(params[key]) < 0:
            _reset(key)
    if float(params["support_tolerance_min_pct"]) <= 0:
        _reset("support_tolerance_min_pct")
    if float(params["support_tolerance_max_pct"]) < float(params["support_tolerance_min_pct"]):
        _reset("support_tolerance_max_pct")
    if not 0.0 <= float(params["candidate_min_score"]) <= 100.0:
        _reset("candidate_min_score")
    for key in ("grade_s_min_score", "grade_a_min_score", "grade_b_min_score"):
        if not 0.0 <= float(params[key]) <= 100.0:
            _reset(key)
    if not (
        float(params["grade_s_min_score"])
        >= float(params["grade_a_min_score"])
        >= float(params["grade_b_min_score"])
    ):
        _reset("grade_s_min_score")
        _reset("grade_a_min_score")
        _reset("grade_b_min_score")
    return params


def load_sharp_drop_rebound_params(config_path: str | Path | None = None) -> dict[str, object]:
    """读取检测参数 JSON（带 mtime 缓存，文件修改后下次调用自动生效）。

    以 "_comment_" 开头的说明字段会被忽略；JSON 中缺失的键使用内置默认值；
    文件不存在或解析失败时回退默认值。
    """
    path = _resolve_config_path(config_path)
    try:
        stat = path.stat()
        signature = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return _normalize_params(None)

    with _config_lock:
        cache = _config_cache
        if cache["path"] == str(path) and cache["signature"] == signature and cache["params"] is not None:
            return dict(cache["params"])
        raw: Mapping | None = None
        error = ""
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, Mapping):
                raw = loaded
            else:
                error = "JSON 顶层必须是对象"
        except Exception as exc:
            error = str(exc)
        params = _normalize_params(raw)
        cache["path"] = str(path)
        cache["signature"] = signature
        cache["params"] = params
        if error:
            print(f"[sharp_drop_rebound] 配置读取失败，使用默认参数: {path}: {error}", file=sys.stderr)
        return dict(params)


def sharp_drop_rebound_config_signature() -> str:
    """当前生效参数的短签名，用于判断缓存/快照是否需要按新参数重算。"""
    params = load_sharp_drop_rebound_params()
    payload = json.dumps(params, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.md5(payload.encode("utf-8")).hexdigest()[:12]


def _resolve_params(config=None) -> dict[str, object]:
    """解析传入配置：
    - Mapping：在默认值基础上覆盖（便于测试/回测临时调参）
    - str / Path：读取指定 JSON 文件
    - None 或其它对象（例如 AppConfig）：读取默认 JSON 文件
    """
    if isinstance(config, Mapping):
        return _normalize_params(config)
    if isinstance(config, (str, os.PathLike)):
        return load_sharp_drop_rebound_params(config)
    return load_sharp_drop_rebound_params()


def analyze_sharp_drop_rebound(
    daily_df: pd.DataFrame,
    config=None,
) -> dict[str, object]:
    """模块统一入口。

    ``config`` 可为参数覆盖 dict、JSON 文件路径或 None（读取 config/sharp_drop_rebound.json）。
    无效或数据不足时返回结构完整的结果，不抛出异常。
    """
    params = _resolve_params(config)
    result: dict[str, object] = _empty_result("数据不足")
    frame = _prepare_daily_bars(daily_df)
    if frame.empty:
        return result
    frame = frame.tail(int(params["lookback_bars"])).reset_index(drop=True)
    if len(frame) < int(params["min_drop_days"]) + 1:
        return result

    atr = _compute_atr(frame, int(params["atr_period"]))
    drop_events = _detect_sharp_drop_events(frame, atr, params)
    if len(drop_events) < 2:
        result["reason"] = f"有效急跌事件不足（仅 {len(drop_events)} 次）"
        result["sharp_drop_count"] = len(drop_events)
        result["drop_events"] = drop_events
        return result

    rebounds = _detect_rebounds(frame, atr, drop_events, params)
    clusters = _cluster_common_support(frame, drop_events, rebounds, params)
    current_close = float(frame.iloc[-1]["close"])
    break_tol_pct = float(params["support_break_tolerance_pct"])
    valid_clusters = [c for c in clusters if not _is_cluster_broken(c, current_close, params)]
    broken_clusters = [c for c in clusters if _is_cluster_broken(c, current_close, params)]

    support_cluster = _select_best_cluster(valid_clusters, frame, params)
    min_valid_touches = int(params["min_valid_touches"])
    if not support_cluster or support_cluster.get("touch_count", 0) < min_valid_touches:
        if clusters and not valid_clusters:
            result["reason"] = (
                f"最新收盘 {current_close:.2f} 已跌破所有候选支撑区超过 {break_tol_pct:g}%，无下一支撑位"
            )
        else:
            result["reason"] = "未形成共同支撑区（有效触碰不足）"
        result["sharp_drop_count"] = len(drop_events)
        result["strong_rebound_count"] = sum(1 for r in rebounds if r.get("rebound_confirmed"))
        result["drop_events"] = drop_events
        return result

    scores = _calculate_score(frame, atr, support_cluster, params)
    trend_context = _build_trend_context(frame, support_cluster)

    is_valid = bool(support_cluster.get("touch_count", 0) >= min_valid_touches)
    candidate = is_valid and scores["sharp_drop_rebound_score"] >= float(params["candidate_min_score"])

    support_price = float(support_cluster["support_price"])
    current_distance_pct = (current_close / support_price - 1.0) * 100.0

    result = {
        "is_valid": is_valid,
        "sharp_drop_count": len(drop_events),
        "strong_rebound_count": int(support_cluster.get("strong_rebound_count", 0)),
        "common_support_price": round(support_price, 4),
        "support_zone_upper": round(float(support_cluster["zone_upper"]), 4),
        "support_zone_lower": round(float(support_cluster["zone_lower"]), 4),
        "support_touch_count": int(support_cluster["touch_count"]),
        "support_deviation_pct": round(float(support_cluster["deviation_pct"]), 2),
        "support_span_days": int(support_cluster["span_days"]),
        "support_first_touch_date": support_cluster["first_touch_date"],
        "support_last_touch_date": support_cluster["last_touch_date"],
        "avg_rebound_pct": round(float(support_cluster["avg_rebound_pct"]), 2),
        "avg_rebound_days": round(float(support_cluster["avg_rebound_days"]), 2),
        "avg_rebound_speed": round(float(support_cluster["avg_rebound_speed"]), 3),
        "rebound_success_rate": round(float(support_cluster["rebound_success_rate"]), 1),
        "weakest_rebound_pct": round(float(support_cluster["weakest_rebound_pct"]), 2),
        "current_distance_pct": round(current_distance_pct, 2),
        "support_consistency_score": round(scores["support_consistency_score"], 1),
        "rebound_strength_score": round(scores["rebound_strength_score"], 1),
        "current_distance_score": round(scores["current_distance_score"], 1),
        "sharp_drop_rebound_score": round(scores["sharp_drop_rebound_score"], 1),
        "sharp_drop_rebound_grade": _score_grade(scores["sharp_drop_rebound_score"], params),
        "sharp_drop_rebound_candidate": candidate,
        "trend_context": trend_context,
        "drop_events": drop_events,
        "support_cluster": support_cluster,
        "data_sufficient": True,
        "reason": _build_reason(scores, support_cluster, trend_context, current_distance_pct, params),
    }
    # 旧支撑被跌破超过容差：已切换到下一支撑位，在理由中标注
    if broken_clusters:
        broken_prices = "、".join(f"{float(c['support_price']):.2f}" for c in sorted(broken_clusters, key=lambda c: -float(c["support_price"])))
        result["reason"] = (
            f"原支撑 {broken_prices} 已跌破超过 {break_tol_pct:g}%，切换至下一支撑 {support_price:.2f} | "
            + result["reason"]
        )
    return result


# --------------------------------------------------------------------------- #
# 第一步：急跌事件检测
# --------------------------------------------------------------------------- #
def detect_sharp_drop_events(daily_df, config=None) -> list[dict[str, object]]:
    """检测历史有效急跌事件（独立函数，便于单独调用/测试）。"""
    params = _resolve_params(config)
    frame = _prepare_daily_bars(daily_df)
    if frame.empty:
        return []
    frame = frame.tail(int(params["lookback_bars"])).reset_index(drop=True)
    atr = _compute_atr(frame, int(params["atr_period"]))
    return _detect_sharp_drop_events(frame, atr, params)


def _detect_sharp_drop_events(
    frame: pd.DataFrame,
    atr: pd.Series,
    params: dict[str, object],
) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    n = len(frame)
    highs = frame["high"].to_numpy(dtype=float)
    lows = frame["low"].to_numpy(dtype=float)
    min_drop_days = int(params["min_drop_days"])
    max_drop_days = int(params["max_drop_days"])
    min_drop_pct = float(params["min_drop_pct"])
    min_drop_atr = float(params["min_drop_atr"])
    peak_lookback = int(params["peak_lookback"])

    for trough_idx in range(min_drop_days, n):
        low = float(lows[trough_idx])
        if not np.isfinite(low) or low <= 0:
            continue
        best: dict[str, object] | None = None
        best_drop = -1.0
        for peak_idx in range(trough_idx - max_drop_days, trough_idx - min_drop_days + 1):
            if peak_idx < 0:
                continue
            peak = float(highs[peak_idx])
            if not np.isfinite(peak) or peak <= 0 or peak <= low:
                continue
            if not _is_backward_local_peak(highs, peak_idx, peak_lookback):
                continue
            # 低谷必须是起跌峰到低谷区间内的最低点：若中间还有更低的低点，
            # 说明下跌途中已被更深的低点/反弹打断，不能算作一次完整的急跌。
            leg_lows = lows[peak_idx : trough_idx + 1]
            leg_lows = leg_lows[np.isfinite(leg_lows)]
            if leg_lows.size and float(np.min(leg_lows)) < low - 1e-9:
                continue
            drop_pct = (peak - low) / peak * 100.0
            peak_atr = float(atr.iloc[peak_idx]) if peak_idx < len(atr) else float("nan")
            drop_atr = (peak - low) / peak_atr if peak_atr and np.isfinite(peak_atr) and peak_atr > 0 else float("nan")
            if drop_pct < min_drop_pct:
                continue
            if not np.isfinite(drop_atr) or drop_atr < min_drop_atr:
                continue
            if drop_pct > best_drop:
                best_drop = drop_pct
                best = {
                    "peak_date": _format_date(frame.at[peak_idx, "trade_date"]),
                    "peak_price": round(peak, 4),
                    "trough_date": _format_date(frame.at[trough_idx, "trade_date"]),
                    "trough_price": round(low, 4),
                    "drop_pct": round(drop_pct, 2),
                    "drop_atr": round(drop_atr, 2),
                    "drop_days": int(trough_idx - peak_idx),
                    "atr_at_peak": round(float(peak_atr), 4) if np.isfinite(peak_atr) else None,
                    "event_confirm_date": _format_date(frame.at[trough_idx, "trade_date"]),
                    "rebound_confirmed": False,
                }
        if best is not None:
            events.append(best)

    return _dedupe_events(events)


def _dedupe_events(events: list[dict[str, object]]) -> list[dict[str, object]]:
    """同一低谷只保留跌幅最大的一个急跌事件，避免重复计数。"""
    by_trough: dict[str, dict[str, object]] = {}
    order: list[str] = []
    for event in events:
        key = str(event.get("trough_date") or "")
        if key not in by_trough:
            by_trough[key] = event
            order.append(key)
        elif float(event["drop_pct"]) > float(by_trough[key]["drop_pct"]):
            by_trough[key] = event
    return [by_trough[key] for key in order]


def _is_backward_local_peak(highs: np.ndarray, index: int, peak_lookback: int = 10) -> bool:
    start = max(0, index - peak_lookback)
    window = highs[start : index + 1]
    return bool(float(highs[index]) >= float(np.nanmax(window)))


# --------------------------------------------------------------------------- #
# 第二步：急跌后的强力反弹检测
# --------------------------------------------------------------------------- #
def detect_rebounds(daily_df, drop_events, config=None) -> list[dict[str, object]]:
    """检测每次急跌后的反弹（独立函数）。"""
    params = _resolve_params(config)
    frame = _prepare_daily_bars(daily_df)
    if frame.empty or not drop_events:
        return []
    frame = frame.tail(int(params["lookback_bars"])).reset_index(drop=True)
    atr = _compute_atr(frame, int(params["atr_period"]))
    return _detect_rebounds(frame, atr, drop_events, params)


def _detect_rebounds(
    frame: pd.DataFrame,
    atr: pd.Series,
    drop_events: list[dict[str, object]],
    params: dict[str, object],
) -> list[dict[str, object]]:
    date_to_idx = {_format_date(frame.at[i, "trade_date"]): i for i in range(len(frame))}
    highs = frame["high"].to_numpy(dtype=float)
    lows = frame["low"].to_numpy(dtype=float)
    rebound_min_days = int(params["rebound_min_days"])
    rebound_max_days = int(params["rebound_max_days"])
    min_rebound_pct = float(params["min_rebound_pct"])
    min_rebound_atr = float(params["min_rebound_atr"])
    rebounds: list[dict[str, object]] = []
    for event in drop_events:
        trough_idx = date_to_idx.get(str(event.get("trough_date")))
        if trough_idx is None:
            rebounds.append(_empty_rebound(event))
            continue
        trough_price = float(event["trough_price"])
        if trough_price <= 0:
            rebounds.append(_empty_rebound(event))
            continue

        start = trough_idx + rebound_min_days
        end = min(len(frame) - 1, trough_idx + rebound_max_days)
        if start > end:
            rebounds.append(_empty_rebound(event))
            continue

        segment_highs = highs[start : end + 1]
        rebound_idx = start + int(np.argmax(segment_highs))
        rebound_high = float(highs[rebound_idx])
        if not np.isfinite(rebound_high) or rebound_high <= trough_price:
            rebounds.append(_empty_rebound(event))
            continue

        rebound_pct = (rebound_high - trough_price) / trough_price * 100.0
        trough_atr = float(atr.iloc[trough_idx]) if trough_idx < len(atr) else float("nan")
        rebound_atr = (rebound_high - trough_price) / trough_atr if trough_atr and np.isfinite(trough_atr) and trough_atr > 0 else float("nan")
        rebound_days = rebound_idx - trough_idx
        rebound_speed = rebound_pct / rebound_days if rebound_days > 0 else 0.0
        confirmed = bool(
            rebound_pct >= min_rebound_pct
            and np.isfinite(rebound_atr)
            and rebound_atr >= min_rebound_atr
        )

        event["rebound_confirmed"] = confirmed
        rebounds.append({
            "trough_date": event.get("trough_date"),
            "trough_price": trough_price,
            "rebound_date": _format_date(frame.at[rebound_idx, "trade_date"]),
            "rebound_high": round(rebound_high, 4),
            "rebound_pct": round(rebound_pct, 2),
            "rebound_atr": round(rebound_atr, 2) if np.isfinite(rebound_atr) else None,
            "rebound_days": int(rebound_days),
            "rebound_speed": round(rebound_speed, 3),
            "rebound_confirm_date": _format_date(frame.at[rebound_idx, "trade_date"]),
            "rebound_confirmed": confirmed,
        })
    return rebounds


def _empty_rebound(event: dict[str, object]) -> dict[str, object]:
    return {
        "trough_date": event.get("trough_date"),
        "trough_price": event.get("trough_price"),
        "rebound_date": "",
        "rebound_high": None,
        "rebound_pct": 0.0,
        "rebound_atr": None,
        "rebound_days": 0,
        "rebound_speed": 0.0,
        "rebound_confirm_date": "",
        "rebound_confirmed": False,
    }


# --------------------------------------------------------------------------- #
# 第三步：共同支撑聚类
# --------------------------------------------------------------------------- #
def cluster_common_support(drop_events, config=None) -> list[dict[str, object]]:
    """对多个急跌低点聚类（独立函数）。"""
    params = _resolve_params(config)
    frame = pd.DataFrame()
    return _cluster_common_support(frame, drop_events, [], params)


def _resolve_support_tolerance_pct(frame: pd.DataFrame, params: dict[str, object]) -> float:
    """用最近一段 ATR 估算当前波动率，决定聚类容忍度（百分比）。"""
    tolerance_min_pct = float(params["support_tolerance_min_pct"])
    tolerance_max_pct = float(params["support_tolerance_max_pct"])
    tolerance_atr_factor = float(params["support_tolerance_atr_factor"])
    atr_period = int(params["atr_period"])
    tolerance_pct = tolerance_min_pct
    if frame is not None and not frame.empty and "close" in frame.columns:
        recent = frame.tail(atr_period)
        atr_val = _compute_atr(recent, atr_period).iloc[-1] if len(recent) >= 2 else float("nan")
        close_val = float(recent.iloc[-1]["close"]) if not recent.empty else float("nan")
        if np.isfinite(atr_val) and np.isfinite(close_val) and close_val > 0:
            atr_pct = atr_val / close_val * 100.0
            tolerance_pct = min(max(tolerance_min_pct, tolerance_atr_factor * atr_pct), tolerance_max_pct)
    return tolerance_pct


def _merge_same_wave_points(points: list[dict[str, object]]) -> list[dict[str, object]]:
    """同一波急跌反弹的多个低点只保留一个。

    同一波下跌（急跌起点峰相同）或同一波反弹（反弹高点日期与价格相同）中的
    多个探底低点属于同一次支撑测试（如双底、W 底），只保留低点更低的一次，
    避免同一波段被重复计数或重复抬高支撑价权重。
    """

    def wave_keys(point: dict[str, object]) -> tuple[str, tuple[str, float] | None]:
        rebound = point.get("rebound") or {}
        peak_date = str(point.get("peak_date") or "")
        rebound_date = str(rebound.get("rebound_date") or "")
        rebound_high_raw = rebound.get("rebound_high")
        rebound_high = float(rebound_high_raw) if rebound_high_raw is not None else 0.0
        rebound_key = (rebound_date, rebound_high) if rebound_date and rebound_high > 0 else None
        return peak_date, rebound_key

    def strength(point: dict[str, object]) -> tuple[float, float]:
        rebound = point.get("rebound") or {}
        # 低点更低者优先；低点相同则反弹更强者优先
        return (-float(point["price"]), float(rebound.get("rebound_pct") or 0.0))

    merged: list[dict[str, object]] = []
    for point in points:
        peak_date, rebound_key = wave_keys(point)
        matched = [
            i
            for i, kept in enumerate(merged)
            if (peak_date and wave_keys(kept)[0] == peak_date)
            or (rebound_key is not None and wave_keys(kept)[1] == rebound_key)
        ]
        if not matched:
            merged.append(point)
            continue
        candidates = [merged[i] for i in matched] + [point]
        best = max(candidates, key=strength)
        for i in reversed(matched):
            merged.pop(i)
        merged.append(best)
    return merged


def _cluster_common_support(
    frame: pd.DataFrame,
    drop_events: list[dict[str, object]],
    rebounds: list[dict[str, object]],
    params: dict[str, object],
) -> list[dict[str, object]]:
    rebound_by_trough = {str(r.get("trough_date")): r for r in rebounds}
    min_rebound_pct = float(params["min_rebound_pct"])
    separation_days = int(params["min_event_separation_days"])
    min_valid_touches = int(params["min_valid_touches"])
    tolerance_pct = _resolve_support_tolerance_pct(frame, params)

    has_frame = frame is not None and not frame.empty
    if has_frame:
        dates = [_format_date(frame.at[i, "trade_date"]) for i in range(len(frame))]
        date_to_idx = {d: i for i, d in enumerate(dates)}
        lows = frame["low"].to_numpy(dtype=float) if "low" in frame.columns else np.array([])
    else:
        date_to_idx = {}
        lows = np.array([])

    # 事件按低点日期排序，同时附上动态容忍度所需的价格参考。
    # 没有像样反弹的急跌不算「有效支撑测试」，避免把一路阴跌的低点当成触底。
    # 触底必须在反弹前不被明显跌破：若反弹前最低点已低于该低点超过容忍度，
    # 说明这里不是真正的波段低点（支撑在数日内即失守），不能计为支撑触碰。
    points: list[dict[str, object]] = []
    for event in drop_events:
        rebound = rebound_by_trough.get(str(event.get("trough_date")), _empty_rebound(event))
        if float(rebound.get("rebound_pct") or 0) < min_rebound_pct:
            continue
        trough_date = str(event.get("trough_date") or "")
        price = float(event["trough_price"])
        trough_idx = date_to_idx.get(trough_date)
        rebound_idx = date_to_idx.get(str(rebound.get("rebound_date") or ""))
        if trough_idx is not None and rebound_idx is not None and rebound_idx > trough_idx and lows.size:
            between = lows[trough_idx + 1 : rebound_idx + 1]
            between = between[np.isfinite(between)]
            if between.size and float(np.min(between)) < price * (1.0 - tolerance_pct / 100.0):
                continue
        points.append({
            "date": trough_date,
            "price": price,
            "peak_date": str(event.get("peak_date") or ""),
            "rebound": rebound,
        })
    points.sort(key=lambda p: float(p["price"]))

    clusters: list[list[dict[str, object]]] = []
    for point in points:
        placed = False
        for cluster in clusters:
            center = float(np.median([float(p["price"]) for p in cluster]))
            if center > 0 and abs(float(point["price"]) / center - 1.0) * 100.0 <= tolerance_pct:
                cluster.append(point)
                placed = True
                break
        if not placed:
            clusters.append([point])

    result: list[dict[str, object]] = []
    for raw_cluster in clusters:
        # 同一波段（同一起跌峰 / 同一反弹高点）在同一支撑位的多次探底只保留一个低点，
        # 避免双底被重复计数，也避免同一波在支撑价中位数里占多份权重。
        # 历史上同一价位的支撑触碰即使后来被跌破也保留计数（按最贴近当前价的支撑区排序选优）。
        cluster = _merge_same_wave_points(sorted(raw_cluster, key=lambda p: str(p["date"])))

        prices = [float(p["price"]) for p in cluster]
        support_price = float(np.median(prices))
        deviation = max(abs(p - support_price) / support_price * 100.0 for p in prices)
        # 独立触碰：按日期排序后，间隔 >= min_event_separation_days 才算独立
        ordered = sorted(cluster, key=lambda p: str(p["date"]))
        separated: list[dict[str, object]] = []
        prev_date = None
        for p in ordered:
            d = str(p["date"])
            if prev_date is None or _day_distance(prev_date, d) >= separation_days:
                separated.append(p)
                prev_date = d
            else:
                # 与上一次触碰过近：保留反弹更强的一次
                if float(p["rebound"].get("rebound_pct") or 0) > float(separated[-1]["rebound"].get("rebound_pct") or 0):
                    separated[-1] = p
                    prev_date = d
        if len(separated) < min_valid_touches:
            continue

        rebound_pcts = [float(p["rebound"].get("rebound_pct") or 0) for p in separated]
        rebound_days = [float(p["rebound"].get("rebound_days") or 0) for p in separated]
        rebound_speeds = [float(p["rebound"].get("rebound_speed") or 0) for p in separated]
        confirmed_count = sum(1 for p in separated if p["rebound"].get("rebound_confirmed"))
        first_date = min(str(p["date"]) for p in separated)
        last_date = max(str(p["date"]) for p in separated)
        zone_lower = min(prices)
        breakdown_count = _count_support_breakdowns(frame, separated, zone_lower)

        result.append({
            "support_price": round(support_price, 4),
            "zone_upper": round(max(prices), 4),
            "zone_lower": round(zone_lower, 4),
            "touch_count": len(separated),
            "deviation_pct": round(deviation, 2),
            "span_days": _day_distance(first_date, last_date) + 1,
            "first_touch_date": first_date,
            "last_touch_date": last_date,
            "breakdown_count": breakdown_count,
            "avg_rebound_pct": _mean(rebound_pcts) or 0.0,
            "avg_rebound_days": _mean(rebound_days) or 0.0,
            "avg_rebound_speed": _mean(rebound_speeds) or 0.0,
            "rebound_success_rate": (confirmed_count / len(separated) * 100.0) if separated else 0.0,
            "strong_rebound_count": confirmed_count,
            "weakest_rebound_pct": min(rebound_pcts) if rebound_pcts else 0.0,
            "touches": separated,
        })
    return result


def _is_cluster_broken(
    cluster: dict[str, object],
    current_close: float,
    params: dict[str, object],
) -> bool:
    """最新收盘跌破支撑价超过 support_break_tolerance_pct 时，该支撑位已失效。"""
    support_price = float(cluster.get("support_price") or 0.0)
    if support_price <= 0 or not np.isfinite(current_close):
        return False
    tolerance_pct = float(params["support_break_tolerance_pct"])
    return current_close < support_price * (1.0 - tolerance_pct / 100.0)


def _latest_close(frame: pd.DataFrame) -> float:
    if frame is None or frame.empty or "close" not in frame.columns:
        return float("nan")
    try:
        return float(frame.iloc[-1]["close"])
    except (TypeError, ValueError, IndexError):
        return float("nan")


def _select_best_cluster(
    clusters: list[dict[str, object]],
    frame: pd.DataFrame,
    params: dict[str, object],
) -> dict[str, object] | None:
    if not clusters:
        return None
    current_close = _latest_close(frame)
    # 跌破超过容差的支撑位不再作为当前支撑，改为在尚未失效的支撑位里选优
    usable = [c for c in clusters if not _is_cluster_broken(c, current_close, params)]
    if not usable:
        return None

    # 优先选「触碰多 + 低点集中 + 贴近当前价」的支撑区，避免选中远古大底。
    # 支撑位本身的选优不参考跌破扣分（扣分只影响最终评分），避免一次扣分就把支撑位换掉。
    def key(cluster: dict[str, object]) -> float:
        return _support_consistency_base(cluster, params) + _score_current_distance(frame, cluster, params)

    return max(usable, key=key)


# --------------------------------------------------------------------------- #
# 第四步：评分
# --------------------------------------------------------------------------- #
def calculate_sharp_drop_rebound_score(daily_df, drop_events, support_cluster, config=None) -> dict[str, float]:
    """计算形态综合评分（独立函数）。"""
    params = _resolve_params(config)
    frame = _prepare_daily_bars(daily_df)
    if frame.empty or not support_cluster:
        return _zero_scores()
    frame = frame.tail(int(params["lookback_bars"])).reset_index(drop=True)
    atr = _compute_atr(frame, int(params["atr_period"]))
    return _calculate_score(frame, atr, support_cluster, params)


def _calculate_score(
    frame: pd.DataFrame,
    atr: pd.Series,
    cluster: dict[str, object],
    params: dict[str, object],
) -> dict[str, float]:
    support_consistency = _score_support_consistency(frame, cluster, params)
    rebound_strength = _score_rebound_strength(cluster, params)
    current_distance = _score_current_distance(frame, cluster, params)

    total = support_consistency + rebound_strength + current_distance
    return {
        "support_consistency_score": support_consistency,
        "rebound_strength_score": rebound_strength,
        "current_distance_score": current_distance,
        "sharp_drop_rebound_score": min(100.0, max(0.0, total)),
    }


def _score_support_consistency(
    frame: pd.DataFrame,
    cluster: dict[str, object],
    params: dict[str, object],
) -> float:
    support_weight = float(params["support_consistency_weight"])
    base = _support_consistency_base(cluster, params)
    penalty = _breakdown_penalty(cluster, params)
    return min(support_weight, max(0.0, base - penalty))


def _support_consistency_base(
    cluster: dict[str, object],
    params: dict[str, object],
) -> float:
    """支撑一致性基础分（触碰次数 + 低点集中度 + 支撑跨度），不含跌破扣分。"""
    touch_count = int(cluster["touch_count"])
    deviation = float(cluster["deviation_pct"])
    span_days = int(cluster["span_days"])

    # 触碰次数（边际递减）
    touch_score = min(100.0, 30.0 + touch_count * 18.0)
    # 低点集中程度
    if deviation <= 1.0:
        cluster_score = 100.0
    elif deviation <= 2.0:
        cluster_score = 88.0
    elif deviation <= 3.0:
        cluster_score = 72.0
    elif deviation <= 5.0:
        cluster_score = 55.0
    else:
        cluster_score = max(0.0, 55.0 - (deviation - 5.0) * 6.0)
    # 支撑维持时间
    if span_days >= 250:
        duration_score = 100.0
    elif span_days >= 180:
        duration_score = 85.0
    elif span_days >= 120:
        duration_score = 70.0
    elif span_days >= 60:
        duration_score = 55.0
    elif span_days >= 30:
        duration_score = 40.0
    else:
        duration_score = max(0.0, span_days / 30.0 * 40.0)

    weighted = (0.40 * touch_score + 0.35 * cluster_score + 0.25 * duration_score)
    support_weight = float(params["support_consistency_weight"])
    return weighted / 100.0 * support_weight


def _count_support_breakdowns(
    frame: pd.DataFrame,
    touches: list[dict[str, object]],
    zone_lower: float,
) -> int:
    """支撑位形成（第 2 次触碰）之后，收盘跌破支撑区下沿的独立次数。

    连续多日收在支撑区下沿之下只算一次跌破；重新收回到下沿之上后再次跌破才算下一次。
    """
    if frame is None or frame.empty or "close" not in frame.columns or "trade_date" not in frame.columns:
        return 0
    touch_dates = sorted(str(t.get("date") or "") for t in touches if str(t.get("date") or ""))
    if len(touch_dates) < 2 or zone_lower <= 0:
        return 0
    formation_date = pd.Timestamp(touch_dates[1])
    if pd.isna(formation_date):
        return 0
    trade_dates = pd.to_datetime(frame["trade_date"], errors="coerce")
    closes = pd.to_numeric(frame["close"], errors="coerce")
    post = closes[trade_dates > formation_date].dropna().to_numpy(dtype=float)
    breakdown_count = 0
    in_breakdown = False
    for value in post:
        if value < zone_lower:
            if not in_breakdown:
                breakdown_count += 1
                in_breakdown = True
        else:
            in_breakdown = False
    return breakdown_count


def _breakdown_penalty(
    cluster: dict[str, object],
    params: dict[str, object],
) -> float:
    """支撑形成后跌破次数越多，支撑质量扣分越多（每次扣固定分，设上限）。"""
    count = int(cluster.get("breakdown_count") or 0)
    if count <= 0:
        return 0.0
    per_event = float(params["breakdown_penalty_per_event"])
    max_penalty = float(params["breakdown_penalty_max"])
    return min(max_penalty, count * per_event)


def _score_rebound_strength(cluster: dict[str, object], params: dict[str, object]) -> float:
    avg_rebound = float(cluster["avg_rebound_pct"])
    avg_speed = float(cluster["avg_rebound_speed"])
    success_rate = float(cluster["rebound_success_rate"])
    weakest = float(cluster["weakest_rebound_pct"])

    avg_score = min(100.0, max(0.0, (avg_rebound / 20.0) * 100.0))
    speed_score = min(100.0, max(0.0, (avg_speed / 3.0) * 100.0))
    success_score = min(100.0, max(0.0, success_rate))
    weakest_score = min(100.0, max(0.0, (weakest / 20.0) * 100.0))

    weighted = 0.35 * avg_score + 0.20 * speed_score + 0.25 * success_score + 0.20 * weakest_score
    rebound_weight = float(params["rebound_strength_weight"])
    return min(rebound_weight, weighted / 100.0 * rebound_weight)


def _score_current_distance(
    frame: pd.DataFrame,
    cluster: dict[str, object],
    params: dict[str, object],
) -> float:
    support_price = float(cluster["support_price"])
    if support_price <= 0:
        return 0.0
    current_close = _latest_close(frame)
    if not np.isfinite(current_close):
        return 0.0
    distance_pct = (current_close / support_price - 1.0) * 100.0

    # 连续衰减，避免区间边界跳变；曲线按权重缩放（默认权重 25 时与原曲线一致）
    distance_weight = float(params["current_distance_weight"])
    scale = distance_weight / 25.0
    if distance_pct < 0:
        # 已跌破支撑：离支撑越远扣得越多，在 -support_break_tolerance_pct 处降为 0
        break_tol_pct = float(params["support_break_tolerance_pct"])
        if break_tol_pct <= 0:
            return 0.0
        score = distance_weight * max(0.0, 1.0 + distance_pct / break_tol_pct)
        return min(distance_weight, max(0.0, score))

    base_points = [(0.0, 25.0), (2.0, 25.0), (4.0, 20.0), (6.0, 15.0), (10.0, 8.0), (15.0, 0.0)]
    points = [(x, y * scale) for x, y in base_points]
    score = _piecewise(distance_pct, points)
    return min(distance_weight, max(0.0, score))


def _piecewise(value: float, points: list[tuple[float, float]]) -> float:
    if value <= points[0][0]:
        return points[0][1]
    for i in range(1, len(points)):
        x0, y0 = points[i - 1]
        x1, y1 = points[i]
        if value <= x1:
            ratio = (value - x0) / (x1 - x0) if x1 != x0 else 0.0
            return y0 + (y1 - y0) * ratio
    return points[-1][1]


# --------------------------------------------------------------------------- #
# 趋势环境辅助（不计入总分）
# --------------------------------------------------------------------------- #
def _build_trend_context(frame: pd.DataFrame, cluster: dict[str, object]) -> dict[str, object]:
    closes = pd.to_numeric(frame["close"], errors="coerce").dropna().astype(float)
    ema30_slope = _ema_slope(closes, 30)
    ema144_slope = _ema_slope(closes, 144)

    touches = cluster.get("touches") or []
    trough_prices = [float(t["price"]) for t in touches]
    lower_low_count = 0
    for i in range(1, len(trough_prices)):
        if trough_prices[i] < trough_prices[i - 1] - 1e-9:
            lower_low_count += 1

    rebound_pcts = [float(t["rebound"].get("rebound_pct") or 0) for t in touches]
    rebound_weakening = bool(
        len(rebound_pcts) >= 3
        and rebound_pcts[-1] < rebound_pcts[0]
        and rebound_pcts[-1] < _mean(rebound_pcts[:-1])
    )

    # 简单启发式：趋势质量 0~100
    trend_quality = 50.0
    if ema30_slope is not None:
        trend_quality += min(20.0, max(-20.0, ema30_slope * 2.0))
    if lower_low_count == 0:
        trend_quality += 15.0
    elif lower_low_count >= 2:
        trend_quality -= 15.0
    if rebound_weakening:
        trend_quality -= 10.0

    return {
        "ema30_slope": round(float(ema30_slope), 3) if ema30_slope is not None else None,
        "ema144_slope": round(float(ema144_slope), 3) if ema144_slope is not None else None,
        "lower_low_count": int(lower_low_count),
        "rebound_weakening": bool(rebound_weakening),
        "trend_quality_score": round(float(min(100.0, max(0.0, trend_quality))), 1),
    }


def _ema_slope(closes: pd.Series, span: int) -> float | None:
    if len(closes) < span + 5:
        return None
    ema = closes.ewm(span=span, adjust=False).mean()
    if len(ema) < 5:
        return None
    recent = ema.iloc[-1]
    past = ema.iloc[-6]
    if past <= 0:
        return None
    return float((recent / past - 1.0) * 100.0)


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _compute_atr(frame: pd.DataFrame, atr_period: int = 14) -> pd.Series:
    high = pd.to_numeric(frame["high"], errors="coerce")
    low = pd.to_numeric(frame["low"], errors="coerce")
    close = pd.to_numeric(frame["close"], errors="coerce")
    prev_close = close.shift(1)
    tr = pd.concat([
        (high - low),
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)
    # 简单移动平均即可满足因果要求：每根 ATR 只用到当日及之前的数据
    atr = tr.rolling(window=max(1, int(atr_period)), min_periods=1).mean()
    return atr


def _prepare_daily_bars(daily_df: pd.DataFrame) -> pd.DataFrame:
    if daily_df is None or daily_df.empty:
        return pd.DataFrame(columns=["trade_date", "high", "low", "close"])
    required = {"trade_date", "high", "low", "close"}
    if not required.issubset(daily_df.columns):
        return pd.DataFrame(columns=["trade_date", "high", "low", "close"])
    frame = daily_df[["trade_date", "high", "low", "close"]].copy()
    frame["trade_date"] = pd.to_datetime(frame["trade_date"], errors="coerce")
    for column in ["high", "low", "close"]:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame.dropna(subset=["trade_date", "high", "low", "close"]).sort_values("trade_date").reset_index(drop=True)


def _format_date(value: object) -> str:
    parsed = pd.to_datetime(value, errors="coerce")
    return "" if pd.isna(parsed) else parsed.strftime("%Y-%m-%d")


def _day_distance(a: str, b: str) -> int:
    ta = pd.to_datetime(a, errors="coerce")
    tb = pd.to_datetime(b, errors="coerce")
    if pd.isna(ta) or pd.isna(tb):
        return 0
    return int(abs((tb - ta).days))


def _mean(values: list[float]) -> float | None:
    clean = [float(v) for v in values if np.isfinite(float(v))]
    if not clean:
        return None
    return float(np.mean(clean))


def _score_grade(score: float, params: dict[str, object] | None = None) -> str:
    if params is None:
        params = DEFAULT_PARAMS
    if score >= float(params["grade_s_min_score"]):
        return "S"
    if score >= float(params["grade_a_min_score"]):
        return "A"
    if score >= float(params["grade_b_min_score"]):
        return "B"
    return "C"


def _build_reason(
    scores: dict[str, float],
    cluster: dict[str, object],
    trend_context: dict[str, object],
    current_distance_pct: float,
    params: dict[str, object],
) -> str:
    parts = [
        f"急跌 {cluster['touch_count']} 次共同支撑",
        f"支撑价 {cluster['support_price']}",
        f"支撑一致性 {scores['support_consistency_score']:.0f}/{float(params['support_consistency_weight']):.0f}",
        f"反弹力度 {scores['rebound_strength_score']:.0f}/{float(params['rebound_strength_weight']):.0f}",
        f"当前距离 {scores['current_distance_score']:.0f}/{float(params['current_distance_weight']):.0f}（距支撑 {current_distance_pct:.1f}%）",
    ]
    parts.append(f"平均反弹 {cluster['avg_rebound_pct']:.1f}%")
    parts.append(f"反弹成功率 {cluster['rebound_success_rate']:.0f}%")
    parts.append(f"跨度 {cluster['span_days']} 天")
    breakdown_count = int(cluster.get("breakdown_count") or 0)
    if breakdown_count > 0:
        parts.append(f"形成后跌破 {breakdown_count} 次")
    if trend_context.get("rebound_weakening"):
        parts.append("反弹衰减")
    if trend_context.get("lower_low_count", 0) > 0:
        parts.append(f"低点下移 {trend_context['lower_low_count']} 次")
    return " / ".join(parts)


def _zero_scores() -> dict[str, float]:
    return {
        "support_consistency_score": 0.0,
        "rebound_strength_score": 0.0,
        "current_distance_score": 0.0,
        "sharp_drop_rebound_score": 0.0,
    }


def _empty_result(reason: str) -> dict[str, object]:
    return {
        "is_valid": False,
        "sharp_drop_count": 0,
        "strong_rebound_count": 0,
        "common_support_price": None,
        "support_zone_upper": None,
        "support_zone_lower": None,
        "support_touch_count": 0,
        "support_deviation_pct": None,
        "support_span_days": 0,
        "support_first_touch_date": "",
        "support_last_touch_date": "",
        "avg_rebound_pct": None,
        "avg_rebound_days": None,
        "avg_rebound_speed": None,
        "rebound_success_rate": None,
        "weakest_rebound_pct": None,
        "current_distance_pct": None,
        "support_consistency_score": 0.0,
        "rebound_strength_score": 0.0,
        "current_distance_score": 0.0,
        "sharp_drop_rebound_score": 0.0,
        "sharp_drop_rebound_grade": "C",
        "sharp_drop_rebound_candidate": False,
        "trend_context": {},
        "drop_events": [],
        "support_cluster": {},
        "data_sufficient": False,
        "reason": reason,
    }

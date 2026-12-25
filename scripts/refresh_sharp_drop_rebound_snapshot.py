"""强制重建「多次急跌反弹」排行榜快照（全市场并行扫描）。

数据源修复（前复权重拉）后，旧快照基于错误数据，需要重建。为加速全市场
扫描，按股票分块用多进程并行调用 ``_evaluate_symbol``，结果与
``run_sharp_drop_rebound_scan`` 一致：取候选按分数排序取前 100，写入
``logs/sharp_drop_rebound_rankings/<date>.json``（带 is_new_hit 标注）。

用法：
    python scripts/refresh_sharp_drop_rebound_snapshot.py                     # 最新缓存交易日
    python scripts/refresh_sharp_drop_rebound_snapshot.py --dates 2026-12-22,2026-12-23,2026-12-24
    python scripts/refresh_sharp_drop_rebound_snapshot.py --workers 8
"""
from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC_ROOT))

from winstan.config import load_config
from winstan.dashboard.service import DashboardService
from winstan.dashboard.sharp_drop_rebound_handler import (
    SDR_SCAN_RESULT_VERSION,
    SDR_SCAN_TOP_N,
    _evaluate_symbol,
    _is_scan_symbol_allowed,
)
from winstan.rules.sharp_drop_rebound import (
    load_sharp_drop_rebound_params,
    sharp_drop_rebound_config_signature,
)
from winstan.storage.parquet_store import ParquetStore


def _eval_chunk(task: tuple[list[str], str, str, dict]) -> list[dict]:
    symbols, config_path, target_date, params = task
    cfg = load_config(config_path)
    store = ParquetStore(cfg.parquet_root)
    out: list[dict] = []
    for sym in symbols:
        try:
            item = _evaluate_symbol(
                store, cfg, sym, target_date, include_non_candidate=False, params=params
            )
            if item.get("sharp_drop_rebound_candidate"):
                out.append(item)
        except Exception:
            pass
    return out


def scan_date(config_path: str, target_date: str, workers: int, symbols: list[str], params: dict) -> dict:
    t0 = time.perf_counter()
    chunk_size = max(20, len(symbols) // (workers * 8) or 20)
    chunks = [symbols[i : i + chunk_size] for i in range(0, len(symbols), chunk_size)]
    candidates: list[dict] = []
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futures = [
            ex.submit(_eval_chunk, (chunk, config_path, target_date, params)) for chunk in chunks
        ]
        for fut in as_completed(futures):
            candidates.extend(fut.result())

    candidates.sort(
        key=lambda item: (
            float(item.get("sharp_drop_rebound_score") or 0),
            int(item.get("sharp_drop_rebound_touch_count") or 0),
            float(item.get("sharp_drop_rebound_avg_rebound_pct") or 0),
        ),
        reverse=True,
    )
    top = candidates[:SDR_SCAN_TOP_N]
    return {
        "items": top,
        "count": len(top),
        "target_date": target_date,
        "scanned": len(symbols),
        "mode": "scan",
        "elapsed": round(time.perf_counter() - t0, 1),
        "candidates_total": len(candidates),
        "error": "",
        "sdr_scan_result_version": SDR_SCAN_RESULT_VERSION,
        "sdr_config_signature": sharp_drop_rebound_config_signature(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="强制重建多次急跌反弹排行榜快照")
    parser.add_argument("--config", default="config/strategy.yaml")
    parser.add_argument("--dates", default=None, help="逗号分隔；默认最新缓存交易日")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    config_path = str((PROJECT_ROOT / args.config).resolve())
    svc = DashboardService(config_path)
    store = ParquetStore(svc.config.parquet_root)
    params = load_sharp_drop_rebound_params()

    symbols = [
        s
        for s in store.list_cached_symbols("daily_bars")
        if s != "__today__" and _is_scan_symbol_allowed(s, svc.config)
    ]
    if args.dates:
        dates = [d.strip() for d in args.dates.split(",") if d.strip()]
    else:
        dates = [svc._latest_cached_daily_trade_date()]

    print(f"股票 {len(symbols)} 只，日期 {dates}，进程 {args.workers}，参数签名 {sharp_drop_rebound_config_signature()}")
    for d in dates:
        payload = scan_date(config_path, d, args.workers, symbols, params)
        for item in payload["items"]:
            if not item.get("name"):
                item["name"] = svc._lookup_stock_name(str(item.get("symbol") or ""))
        payload = svc.annotate_sharp_drop_rebound_scan_payload(payload, d)
        print(
            f"[{d}] 扫描 {payload['scanned']} 只，候选 {payload['candidates_total']}，"
            f"取前 {payload['count']}，耗时 {payload['elapsed']}s，新增 {payload.get('new_hit_count')} "
            f"(对比 {payload.get('comparison_date') or '无'})"
        )
        for it in payload["items"][:5]:
            print(
                "   ",
                it.get("symbol"),
                it.get("name"),
                it.get("sharp_drop_rebound_score"),
                it.get("sharp_drop_rebound_grade"),
                "支撑", it.get("sharp_drop_rebound_support_price"),
                "次数", it.get("sharp_drop_rebound_touch_count"),
            )


if __name__ == "__main__":
    main()

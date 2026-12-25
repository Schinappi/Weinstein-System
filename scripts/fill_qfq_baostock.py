"""用 baostock 前复权补齐新浪源无数据的股票（退市/长期停牌/CDR 等）。

新浪源失败清单见 logs/qfq_failed_symbols.csv。baostock adjustflag="2"
与新浪 qfq 口径一致（603042 验证：8.47836392 / 7.7635064）。
单位换算：volume 股->手（÷100），amount 元->千元（÷1000）。

用法：
    python scripts/fill_qfq_baostock.py               # 全部失败清单
    python scripts/fill_qfq_baostock.py --symbols 689009.SH
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC_ROOT))

from winstan.config import load_config
from winstan.storage.parquet_store import ParquetStore

FAILED_CSV = PROJECT_ROOT / "logs" / "qfq_failed_symbols.csv"


def to_baostock_symbol(symbol: str) -> str:
    code, market = symbol.split(".", 1)
    return f"{market.lower()}.{code}"


def fetch_baostock_qfq(symbol: str, start: str = "2018-01-01", end: str = "2026-12-31") -> pd.DataFrame | None:
    import baostock as bs

    bs.login()
    try:
        rs = bs.query_history_k_data_plus(
            to_baostock_symbol(symbol),
            "date,open,high,low,close,volume,amount",
            start_date=start,
            end_date=end,
            frequency="d",
            adjustflag="2",
        )
        if rs.error_code != "0":
            return None
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
    finally:
        bs.logout()
    if not rows:
        return None
    raw = pd.DataFrame(rows, columns=["trade_date", "open", "high", "low", "close", "volume", "amount"])
    raw["symbol"] = symbol
    raw["source"] = "baostock"
    for col in ["open", "high", "low", "close", "volume", "amount"]:
        raw[col] = pd.to_numeric(raw[col], errors="coerce")
    # 单位换算：股->手，元->千元
    raw["volume"] = raw["volume"] / 100.0
    raw["amount"] = raw["amount"] / 1000.0
    raw["trade_date"] = pd.to_datetime(raw["trade_date"], errors="coerce")
    raw = raw.dropna(subset=["symbol", "trade_date", "close"]).sort_values("trade_date")
    raw = raw.drop_duplicates(subset=["trade_date"], keep="last")
    return raw


def _process_chunk(task: tuple[list[str], str]) -> list[tuple[str, int, str]]:
    symbols, parquet_root = task
    store = ParquetStore(Path(parquet_root))
    results: list[tuple[str, int, str]] = []
    for sym in symbols:
        try:
            frame = fetch_baostock_qfq(sym)
            if frame is None or frame.empty:
                results.append((sym, 0, "nodata"))
                continue
            store.write_symbol_frame("daily_bars", sym, frame)
            results.append((sym, len(frame), "ok"))
        except Exception as exc:
            results.append((sym, 0, f"fail:{str(exc)[:80]}"))
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="用 baostock qfq 补齐新浪失败清单")
    parser.add_argument("--symbols", default=None, help="逗号分隔；默认读取 logs/qfq_failed_symbols.csv")
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()

    config = load_config("config/strategy.yaml")

    if args.symbols:
        target = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    else:
        df = pd.read_csv(FAILED_CSV, dtype={"sym": str})
        target = [s for s in df["sym"].tolist() if s != "__today__"]

    print(f"待补齐 {len(target)} 只，进程 {args.workers}")
    chunk_size = max(1, len(target) // (args.workers * 3) or 1)
    chunks = [target[i : i + chunk_size] for i in range(0, len(target), chunk_size)]

    ok = nodata = fail = 0
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futures = {
            ex.submit(_process_chunk, (chunk, str(config.parquet_root))): chunk for chunk in chunks
        }
        for fut in as_completed(futures):
            for sym, n, status in fut.result():
                if status == "ok":
                    ok += 1
                elif status == "nodata":
                    nodata += 1
                else:
                    fail += 1
                    print(f"  {sym} {status}")

    print(f"=== 完成 === 成功 {ok}，无数据 {nodata}，失败 {fail}")


if __name__ == "__main__":
    main()

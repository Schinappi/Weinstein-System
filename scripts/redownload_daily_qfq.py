"""全量重拉前复权（qfq）日线，覆盖库内数据，统一复权口径。

背景：用户图表（同花顺/东财等）默认显示前复权（qfq）。此前库内历史数据
混入前复权/不复权两种口径，后用 ``pro.daily`` 全量重拉成了**不复权**，与
用户图表仍对不上。本脚本改用新浪源（akshare ``stock_zh_a_daily``, adjust="qfq"）
重拉前复权，覆盖 parquet。

单位换算：新浪 volume 为「股」、amount 为「元」，换算成 tushare 口径的
「手」/「千元」后写入，保证与既有数据一致。

用法：
    python scripts/redownload_daily_qfq.py --limit 5          # 小批量验证
    python scripts/redownload_daily_qfq.py                     # 全量（断点续跑）
    python scripts/redownload_daily_qfq.py --resume            # 断点续跑
    python scripts/redownload_daily_qfq.py --symbols 603042.SH,600678.SH
"""
from __future__ import annotations

import argparse
import gc
import json
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC_ROOT))

from winstan.calendar.trading_calendar import clean_daily_bars
from winstan.config import load_config
from winstan.storage.parquet_store import ParquetStore

DONE_FILE = PROJECT_ROOT / "logs" / "redownload_daily_qfq_done.txt"

# 新浪 -> 标准列，及单位换算（股->手，元->千元）
SINA_RENAME = {
    "date": "trade_date",
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "close",
    "volume": "volume",
    "amount": "amount",
}


def to_sina_symbol(symbol: str) -> str:
    code, market = symbol.split(".", 1)
    return f"{market.lower()}{code}"


def fetch_qfq(symbol: str, start: str, end: str) -> pd.DataFrame | None:
    import akshare as ak

    sina = to_sina_symbol(symbol)
    raw = None
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            raw = ak.stock_zh_a_daily(symbol=sina, start_date=start, end_date=end, adjust="qfq")
            last_err = None
            break
        except json.JSONDecodeError as exc:
            # 新浪对该代码无数据（退市/长期停牌），重试无意义
            return None
        except Exception as exc:  # 网络抖动等，短暂重试
            last_err = exc
            time.sleep(1.5 * (attempt + 1))
    if last_err is not None:
        raise last_err
    if raw is None or raw.empty:
        return None
    raw = raw.rename(columns=SINA_RENAME)
    raw["symbol"] = symbol
    raw["source"] = "sina"
    keep = ["symbol", "trade_date", "open", "high", "low", "close", "volume", "amount", "source"]
    raw = raw[[c for c in keep if c in raw.columns]].copy()
    # 单位换算：股->手，元->千元
    if "volume" in raw.columns:
        raw["volume"] = pd.to_numeric(raw["volume"], errors="coerce") / 100.0
    if "amount" in raw.columns:
        raw["amount"] = pd.to_numeric(raw["amount"], errors="coerce") / 1000.0
    raw["trade_date"] = pd.to_datetime(raw["trade_date"], errors="coerce")
    for col in ["open", "high", "low", "close"]:
        raw[col] = pd.to_numeric(raw[col], errors="coerce")
    raw = raw.dropna(subset=["symbol", "trade_date", "close"]).sort_values("trade_date")
    raw = raw.drop_duplicates(subset=["trade_date"], keep="last")
    return raw


def _process_chunk(task: tuple[list[str], str, str, str]) -> list[tuple[str, int, str]]:
    """子进程入口：py_mini_racer 不支持多线程，必须多进程各持一个 V8。"""
    symbols, start, end, parquet_root = task
    store = ParquetStore(Path(parquet_root))
    results: list[tuple[str, int, str]] = []
    for sym in symbols:
        try:
            frame = fetch_qfq(sym, start, end)
            if frame is None or frame.empty:
                results.append((sym, 0, "skip"))
                continue
            store.write_symbol_frame("daily_bars", sym, frame)
            results.append((sym, len(frame), "ok"))
        except Exception as exc:
            results.append((sym, 0, f"fail:{str(exc)[:100]}"))
        finally:
            # 及时释放 MiniRacer 实例，避免内存累积
            gc.collect()
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="全量重拉前复权日线（新浪源）并覆盖")
    parser.add_argument("--start", default="20180101")
    parser.add_argument("--end", default=None)
    parser.add_argument("--symbols", default=None, help="逗号分隔或文件路径；默认全部缓存股票")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()

    config = load_config("config/strategy.yaml")
    store = ParquetStore(config.parquet_root)
    end = args.end or date.today().strftime("%Y%m%d")

    if args.symbols:
        text = args.symbols
        if Path(text).exists():
            target = [s.strip() for s in Path(text).read_text(encoding="utf-8").splitlines() if s.strip()]
        else:
            target = [s.strip().upper() for s in text.replace("\n", ",").split(",") if s.strip()]
    else:
        target = store.list_cached_symbols("daily_bars")

    if args.limit > 0:
        target = target[: args.limit]

    done = set()
    if args.resume and DONE_FILE.exists():
        done = {s.strip() for s in DONE_FILE.read_text(encoding="utf-8").splitlines() if s.strip()}

    pending = [s for s in target if s not in done]
    print(f"目标 {len(target)} 只，跳过已完成 {len(target)-len(pending)} 只，待处理 {len(pending)} 只，线程 {args.workers}")

    ok = fail = skip = 0
    rows_total = 0
    t0 = time.perf_counter()

    chunk_size = max(1, min(25, args.workers * 3))
    chunks = [pending[i : i + chunk_size] for i in range(0, len(pending), chunk_size)]

    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futures = {
            ex.submit(_process_chunk, (chunk, args.start, end, str(config.parquet_root))): chunk
            for chunk in chunks
        }
        processed = 0
        for i, fut in enumerate(as_completed(futures), start=1):
            chunk = futures[fut]
            processed += len(chunk)
            for sym, n, status in fut.result():
                if status == "ok":
                    ok += 1
                    rows_total += n
                    with DONE_FILE.open("a", encoding="utf-8") as fh:
                        fh.write(sym + "\n")
                elif status == "skip":
                    skip += 1
                    print(f"  {sym} 无数据，跳过")
                else:
                    fail += 1
                    print(f"  {sym} 失败: {status}")
            if i % 10 == 0 or i == len(chunks):
                el = time.perf_counter() - t0
                print(f"[{processed}/{len(pending)}] ok={ok} fail={fail} skip={skip} rows={rows_total} elapsed={el/60:.1f}min rate={processed/(el/60):.0f}/min")

    el = time.perf_counter() - t0
    print(f"\n=== 完成 ===\n成功 {ok}，失败 {fail}，无数据 {skip}，共写入 {rows_total} 行，耗时 {el/60:.1f} 分钟")


if __name__ == "__main__":
    main()

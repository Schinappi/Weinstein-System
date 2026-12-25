"""全量重拉不复权日线，覆盖被前复权污染的历史数据。

背景：库内历史日线混入了前复权价（带 15 位小数），近期增量更新又是
不复权价，导致回看窗口跨越复权断裂时，支撑/形态检测把两种口径的价格
混在一起算。本脚本用 ``pro.daily``（不复权）按股票全量重下历史并**覆盖**
受污染的 parquet，恢复口径一致。

用法：
    # 1) 只检测污染清单（不下载）
    python scripts/redownload_daily_raw.py --detect-only
    # 2) 先小批量验证
    python scripts/redownload_daily_raw.py --limit 5
    # 3) 全量执行（可断点续跑）
    python scripts/redownload_daily_raw.py
    # 4) 指定只修某几只
    python scripts/redownload_daily_raw.py --symbols 603042.SH,600678.SH
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
from collections import deque
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC_ROOT))

from winstan.calendar.trading_calendar import clean_daily_bars, STANDARD_DAILY_COLUMNS
from winstan.config import load_config
from winstan.storage.parquet_store import ParquetStore
from winstan.adapters.tushare_client import build_tushare_pro

DONE_FILE = PROJECT_ROOT / "logs" / "redownload_daily_raw_done.txt"
CONTAMINATED_FILE = PROJECT_ROOT / "logs" / "contaminated_symbols.txt"

FIELDS = "ts_code,trade_date,open,high,low,close,vol,amount"


class _Throttle:
    def __init__(self, calls_per_minute: int) -> None:
        self.calls_per_minute = max(1, min(calls_per_minute, 400))
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            while self._timestamps and now - self._timestamps[0] >= 60.0:
                self._timestamps.popleft()
            if len(self._timestamps) >= self.calls_per_minute:
                sleep_for = 60.0 - (now - self._timestamps[0]) + 0.2
                if sleep_for > 0:
                    time.sleep(sleep_for)
                now = time.monotonic()
                while self._timestamps and now - self._timestamps[0] >= 60.0:
                    self._timestamps.popleft()
            self._timestamps.append(now)


def is_contaminated(frame: pd.DataFrame) -> bool:
    """收盘价存在超过两位小数（前复权相乘痕迹）即视为被污染。"""
    if frame is None or frame.empty or "close" not in frame.columns:
        return False
    close = pd.to_numeric(frame["close"], errors="coerce").dropna()
    if close.empty:
        return False
    frac = np.abs(close.to_numpy(dtype=float) * 100 - np.round(close.to_numpy(dtype=float) * 100))
    return bool((frac > 1e-6).any())


def detect_contaminated(store: ParquetStore) -> list[str]:
    symbols = store.list_cached_symbols("daily_bars")
    affected: list[str] = []
    t0 = time.perf_counter()
    for i, sym in enumerate(symbols, start=1):
        try:
            if is_contaminated(store.read_symbol_frame("daily_bars", sym)):
                affected.append(sym)
        except Exception:
            continue
        if i % 1000 == 0:
            print(f"  [detect {i}/{len(symbols)}] affected={len(affected)} elapsed={time.perf_counter()-t0:.0f}s")
    return affected


def fetch_raw_history(pro, throttle: _Throttle, symbol: str, start: str, end: str) -> pd.DataFrame:
    """单只全历史不复权日线，返回按 trade_date 升序的标准列。"""
    for attempt in range(4):
        throttle.wait()
        try:
            raw = pro.daily(ts_code=symbol, start_date=start, end_date=end, fields=FIELDS)
        except Exception as exc:
            msg = str(exc).lower()
            if (
                "too many requests" in msg
                or "每分钟" in msg
                or "频率超限" in msg
                or "超限" in msg
                or "timeout" in msg
            ):
                time.sleep(5.0 * (attempt + 1))
                continue
            raise
        if raw is None or raw.empty:
            return pd.DataFrame(columns=STANDARD_DAILY_COLUMNS)
        raw = raw.rename(columns={"ts_code": "symbol", "vol": "volume"})
        raw["source"] = "tushare"
        cleaned = clean_daily_bars(raw)
        if "adj_factor" in cleaned.columns:
            cleaned = cleaned.drop(columns=["adj_factor"])
        return cleaned
    raise RuntimeError(f"{symbol}: 重试后仍失败")


def main() -> None:
    parser = argparse.ArgumentParser(description="全量重拉不复权日线并覆盖污染数据")
    parser.add_argument("--start", default="20180101")
    parser.add_argument("--end", default=None, help="默认今天 YYYYMMDD")
    parser.add_argument("--calls-per-minute", type=int, default=None)
    parser.add_argument("--symbols", default=None, help="逗号分隔或文件路径；默认自动检测污染")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 只（测试用）")
    parser.add_argument("--detect-only", action="store_true")
    parser.add_argument("--resume", action="store_true", help="跳过已完成清单里的股票")
    args = parser.parse_args()

    config = load_config("config/strategy.yaml")
    store = ParquetStore(config.parquet_root)
    _, pro = build_tushare_pro(config.data.tushare_token)

    end = args.end or date.today().strftime("%Y%m%d")
    cpm = args.calls_per_minute or config.data.tushare_calls_per_minute or 50
    throttle = _Throttle(cpm)

    # 确定目标清单
    if args.symbols:
        text = args.symbols
        if Path(text).exists():
            target = [s.strip() for s in Path(text).read_text(encoding="utf-8").splitlines() if s.strip()]
        else:
            target = [s.strip().upper() for s in text.replace("\n", ",").split(",") if s.strip()]
    else:
        print("检测受污染的股票…")
        target = detect_contaminated(store)
        CONTAMINATED_FILE.write_text("\n".join(target), encoding="utf-8")
        print(f"检测到 {len(target)} 只污染股票，已写入 {CONTAMINATED_FILE}")

    if args.detect_only:
        return

    if args.limit > 0:
        target = target[: args.limit]

    done = set()
    if args.resume and DONE_FILE.exists():
        done = {s.strip() for s in DONE_FILE.read_text(encoding="utf-8").splitlines() if s.strip()}

    pending = [s for s in target if s not in done]
    print(f"目标 {len(target)} 只，跳过已完成 {len(target) - len(pending)} 只，待处理 {len(pending)} 只，限速 {cpm}/min")

    t0 = time.perf_counter()
    ok = fail = skipped = 0
    rows_total = 0
    for i, sym in enumerate(pending, start=1):
        try:
            frame = fetch_raw_history(pro, throttle, sym, args.start, end)
            if frame.empty:
                skipped += 1
                print(f"[{i}/{len(pending)}] {sym} 无数据，跳过")
                continue
            # 防数据丢失：新拉行数明显少于现有缓存时告警（仍覆盖，因原始源为权威）
            existing = store.read_symbol_frame("daily_bars", sym)
            if not existing.empty and len(frame) < len(existing) * 0.7:
                print(f"  [WARN] {sym} 新拉 {len(frame)} 行 < 现有 {len(existing)} 行，请核对是否退市/改代码")
            store.write_symbol_frame("daily_bars", sym, frame)
            rows_total += len(frame)
            ok += 1
            with DONE_FILE.open("a", encoding="utf-8") as fh:
                fh.write(sym + "\n")
        except Exception as exc:
            fail += 1
            print(f"[{i}/{len(pending)}] {sym} 失败: {str(exc)[:120]}")

        if i % 50 == 0 or i == len(pending):
            elapsed = time.perf_counter() - t0
            rate = i / (elapsed / 60) if elapsed > 0 else 0
            print(f"[{i}/{len(pending)}] ok={ok} fail={fail} skip={skipped} rows={rows_total} elapsed={elapsed/60:.1f}min rate={rate:.0f}/min")

    elapsed = time.perf_counter() - t0
    print("\n=== 完成 ===")
    print(f"成功 {ok}，失败 {fail}，无数据 {skipped}，共写入 {rows_total} 行，耗时 {elapsed/60:.1f} 分钟")

    # 校验：重扫一遍污染情况
    print("\n重新校验剩余污染股票…")
    remaining = detect_contaminated(store)
    print(f"剩余污染股票 {len(remaining)} 只" + (f"：{remaining[:20]}" if remaining else ""))


if __name__ == "__main__":
    main()

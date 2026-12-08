#!/usr/bin/env python3
"""同步 PROD 的 K 线数据与两个回踩排行榜。

按顺序调用正在运行的 dashboard 的现成 HTTP 接口（和页面按钮走同一套逻辑）：

1. POST /api/data/update              → 轮询 /api/data/update-status
2. POST /api/demand-support/refresh   → 轮询 /api/demand-support/refresh-status
3. POST /api/low-base/refresh         → 轮询 /api/low-base/refresh-status

注意：Demand 与低位吸筹两个刷新接口内部跑的是同一个全市场筛选脚本
（scripts/run_batched_phase1.py，一次约 40~60 分钟），结果都写入
screening_results，所以第二次刷新会重复一遍同样的扫描。只想省时间时可用
`--skip-low-base-refresh`：两个榜单下一次请求都会读到同一份新结果。

用法示例：
    python scripts/sync_dashboard_rankings.py
    python scripts/sync_dashboard_rankings.py --base-url http://10.0.0.5:8765
    python scripts/sync_dashboard_rankings.py --skip-low-base-refresh

Windows 计划任务示例（收盘后 17:10 执行）：
    schtasks /Create /TN "WinstanSyncDashboard" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 17:10 ^
        /TR "\"C:\\path\\to\\python.exe\" \"C:\\path\\to\\scripts\\sync_dashboard_rankings.py\""

环境变量 WINSTAN_DASHBOARD_URL 可代替 --base-url。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE_URL = os.getenv("WINSTAN_DASHBOARD_URL", "http://127.0.0.1:8765")
DEFAULT_TIMEOUT_SECONDS = 4 * 60 * 60
DEFAULT_POLL_INTERVAL_SECONDS = 5.0
HTTP_TIMEOUT_SECONDS = 30.0
PROGRESS_REPORT_SECONDS = 60.0


def log(message: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def http_json(base_url: str, path: str, method: str = "GET") -> dict[str, object]:
    url = base_url.rstrip("/") + path
    request = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"{method} {url} 返回 HTTP {exc.code}: {body[:300]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"无法连接 dashboard {url}: {exc.reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{method} {url} 返回了非 JSON 响应: {exc}") from exc


def _format_extra(status: dict[str, object]) -> str:
    parts: list[str] = []
    count = status.get("count")
    if count is not None:
        parts.append(f"命中 {count} 只")
    processed = status.get("processed")
    total = status.get("total")
    if processed and total:
        parts.append(f"{processed}/{total}")
    elapsed = status.get("elapsed_seconds")
    if elapsed is not None:
        parts.append(f"耗时 {elapsed}s")
    return "，".join(parts)


def run_job(
    base_url: str,
    label: str,
    start_path: str,
    status_path: str,
    timeout_seconds: int,
    poll_interval: float,
) -> dict[str, object]:
    """调用一个后台任务接口并轮询到结束；失败或超时抛 RuntimeError。"""
    log(f"[{label}] 启动任务: POST {start_path}")
    started = http_json(base_url, start_path, method="POST")
    if not started.get("success"):
        if started.get("status") == "busy":
            log(f"[{label}] 已有任务在运行，改为等待当前任务结束: {started.get('message')}")
        else:
            raise RuntimeError(f"[{label}] 启动失败: {started.get('message') or started}")
    else:
        log(f"[{label}] {started.get('message') or '任务已启动'}")

    deadline = time.monotonic() + timeout_seconds
    last_report = 0.0
    while True:
        status = http_json(base_url, status_path)
        if not status.get("running"):
            extra = _format_extra(status)
            summary = f"{status.get('message') or ''}{'（' + extra + '）' if extra else ''}"
            if status.get("success"):
                log(f"[{label}] 完成: {summary or '成功'}")
                return status
            if status.get("status") == "idle":
                raise RuntimeError(f"[{label}] 状态回到 idle，dashboard 可能重启过: {status}")
            raise RuntimeError(f"[{label}] 失败: {summary or status}")

        now = time.monotonic()
        if now - last_report >= PROGRESS_REPORT_SECONDS:
            detail = status.get("message") or "运行中"
            elapsed = status.get("elapsed_seconds")
            suffix = f"（已用时 {elapsed}s）" if elapsed is not None else ""
            log(f"[{label}] {detail}{suffix}")
            last_report = now

        if now > deadline:
            raise RuntimeError(
                f"[{label}] 等待超时（{timeout_seconds}s），任务可能仍在后台运行: {status.get('message') or ''}"
            )
        time.sleep(poll_interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="调用 dashboard 接口同步 K 线数据并刷新 Demand / 低位吸筹回踩排行榜。",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"dashboard 地址（默认 {DEFAULT_BASE_URL}，也可用环境变量 WINSTAN_DASHBOARD_URL）",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"每个步骤的最长等待秒数（默认 {DEFAULT_TIMEOUT_SECONDS}）",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_SECONDS,
        help=f"状态轮询间隔秒数（默认 {DEFAULT_POLL_INTERVAL_SECONDS:g}）",
    )
    parser.add_argument("--skip-data-update", action="store_true", help="跳过 K 线数据更新")
    parser.add_argument("--skip-demand-refresh", action="store_true", help="跳过 Demand 回踩榜刷新")
    parser.add_argument("--skip-low-base-refresh", action="store_true", help="跳过低位吸筹回踩榜刷新")
    args = parser.parse_args(argv)

    steps: list[tuple[str, str, str]] = []
    if not args.skip_data_update:
        steps.append(("K线数据更新", "/api/data/update", "/api/data/update-status"))
    if not args.skip_demand_refresh:
        steps.append(("Demand回踩榜刷新", "/api/demand-support/refresh", "/api/demand-support/refresh-status"))
    if not args.skip_low_base_refresh:
        steps.append(("低位吸筹回踩榜刷新", "/api/low-base/refresh", "/api/low-base/refresh-status"))

    if not steps:
        log("所有步骤都被跳过，无需执行。")
        return 0

    log(f"目标 dashboard: {args.base_url}")
    started_at = time.monotonic()
    try:
        # 预检：确认 dashboard 可达，否则后续 POST 会直接报连接错误。
        http_json(args.base_url, "/api/data/update-status")
        for label, start_path, status_path in steps:
            run_job(
                args.base_url,
                label,
                start_path,
                status_path,
                timeout_seconds=max(1, args.timeout_seconds),
                poll_interval=max(0.5, args.poll_interval),
            )
    except KeyboardInterrupt:
        log("已手动中断；后台任务可能仍在 dashboard 中继续运行。")
        return 130
    except Exception as exc:  # noqa: BLE001 - 脚本入口需要把失败转成退出码
        log(f"同步失败: {exc}")
        return 1

    log(f"全部步骤完成，总耗时 {round(time.monotonic() - started_at)}s。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

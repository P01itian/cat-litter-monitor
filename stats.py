#!/usr/bin/env python3
"""Tiny local stats page for the cat litter-box monitor (stdlib only)."""
from __future__ import annotations

import argparse
import html
import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def collect_stats(db_path: Path) -> dict:
    stats = {
        "today_count": 0, "last_entry": None, "avg_duration_sec": None,
        "last_7_days": [], "longest_interval_sec": None,
        "offline_sec_7d": 0, "suspected_defecation_7d": 0,
    }
    if not db_path.exists():
        return stats
    conn = sqlite3.connect(db_path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        today = datetime.now().date()
        rows = conn.execute(
            "SELECT entry_time, duration_sec, suspected_defecation FROM visits "
            "WHERE exit_time IS NOT NULL ORDER BY entry_time").fetchall()
        entries = []
        for row in rows:
            try:
                entries.append((datetime.fromisoformat(row["entry_time"]), row))
            except ValueError:
                continue
        stats["today_count"] = sum(1 for ts, _ in entries if ts.date() == today)
        if entries:
            stats["last_entry"] = entries[-1][0].isoformat(timespec="seconds")
            durations = [r["duration_sec"] for _, r in entries if r["duration_sec"]]
            if durations:
                stats["avg_duration_sec"] = round(sum(durations) / len(durations), 1)
            if len(entries) > 1:
                stats["longest_interval_sec"] = round(max(
                    (entries[i + 1][0] - entries[i][0]).total_seconds()
                    for i in range(len(entries) - 1)), 1)
        for offset in range(6, -1, -1):
            day = today - timedelta(days=offset)
            day_rows = [r for ts, r in entries if ts.date() == day]
            stats["last_7_days"].append({"date": day.isoformat(),
                                         "count": len(day_rows)})
            stats["suspected_defecation_7d"] += sum(
                1 for r in day_rows if r["suspected_defecation"])
        since = (datetime.now() - timedelta(days=7)).isoformat()
        row = conn.execute(
            "SELECT COALESCE(SUM(duration_sec),0) AS s FROM offline_periods "
            "WHERE start_ts >= ?", (since,)).fetchone()
        stats["offline_sec_7d"] = round(row["s"], 1)
    finally:
        conn.close()
    return stats


def render_html(stats: dict) -> str:
    def fmt_duration(sec):
        if sec is None:
            return "-"
        sec = int(sec)
        if sec < 3600:
            return f"{sec // 60}分{sec % 60}秒"
        return f"{sec / 3600:.1f}小时"

    days = "".join(
        f"<tr><td>{html.escape(d['date'])}</td><td>{d['count']}</td></tr>"
        for d in stats["last_7_days"])
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>哒嘟上厕所统计</title>
<style>body{{font-family:system-ui,sans-serif;margin:2rem;color:#222}}
table{{border-collapse:collapse}}td,th{{border:1px solid #ccc;padding:.4rem .8rem}}
.big{{font-size:2rem;font-weight:700}}</style></head><body>
<h1>哒嘟上厕所统计</h1>
<h2>实时识别画面（黄框=监测区，绿框=猫，红框=人）</h2>
<img id="debug" src="/debug.jpg" style="max-width:100%;border:1px solid #ccc">
<p><a href="/debug.jpg" download="dadu-snapshot.jpg"><button style="font-size:1.1rem;padding:.5rem 1.2rem">截取当前画面</button></a></p>
<script>setInterval(()=>{{document.getElementById('debug').src='/debug.jpg?t='+Date.now()}},2000)</script>
<p>今日次数 <span class="big">{stats['today_count']}</span></p>
<p>最近一次：{html.escape(str(stats['last_entry'] or '-'))}</p>
<p>平均停留：{fmt_duration(stats['avg_duration_sec'])}</p>
<p>两次之间最长间隔：{fmt_duration(stats['longest_interval_sec'])}</p>
<p>近7天疑似拉屎：{stats['suspected_defecation_7d']} 次</p>
<p>近7天监控离线：{fmt_duration(stats['offline_sec_7d'])}</p>
<h2>近7天</h2><table><tr><th>日期</th><th>次数</th></tr>{days}</table>
</body></html>"""


def make_handler(db_path: Path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.startswith("/debug.jpg"):
                debug = db_path.parent / "debug_latest.jpg"
                if debug.exists():
                    body = debug.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()
                return
            stats = collect_stats(db_path)
            if self.path.startswith("/api/stats"):
                body = json.dumps(stats, ensure_ascii=False).encode("utf-8")
                content_type = "application/json; charset=utf-8"
            else:
                body = render_html(stats).encode("utf-8")
                content_type = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # keep console quiet
            pass

    return Handler


def serve_in_thread(db_path: Path, host: str, port: int,
                    log: logging.Logger) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(db_path))
    threading.Thread(target=server.serve_forever, daemon=True,
                     name="stats-web").start()
    log.info("stats web on http://%s:%s/", host, port)
    return server


def main() -> int:
    parser = argparse.ArgumentParser(description="Cat monitor stats page")
    parser.add_argument("--db", default=str(BASE_DIR / "data" / "events.db"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port),
                                 make_handler(Path(args.db)))
    print(f"stats web on http://{args.host}:{args.port}/")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

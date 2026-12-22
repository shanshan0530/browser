"""逛过的清单：一页只读的网页。

只听 127.0.0.1，由 nginx 的 /visits 转进来，nginx 那头用和画面一样的口令（Basic Auth）。
只用只读方式打开数据库；只答 GET/HEAD /visits，别的都拒。不用脚本、不加载外面的东西。
"""

from __future__ import annotations

import html
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from .ledger import ZONE_LABEL, Limits, clock_text, connect, day_key, load_history

CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"


def _t(ts: Optional[float]) -> str:
    return clock_text(ts) if ts else ""


def render(db_path: str, limits: Limits, *, now: Optional[float] = None, days: int = 30) -> str:
    esc = html.escape
    now = time.time() if now is None else now
    history = {"days": []}
    status_line = "还没有记录。"
    if os.path.exists(db_path):
        conn = None
        try:
            conn = connect(db_path, readonly=True)
            history = load_history(conn, limits, days=days, now=now)
            today = day_key(now)
            used = conn.execute(
                "SELECT COUNT(*) FROM visits WHERE day = ? AND kind = 'page'", (today,)
            ).fetchone()[0]
            row = conn.execute(
                "SELECT * FROM trips WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
            status_line = f"今天（{today}，{ZONE_LABEL}）已看 {used} / {limits.day_pages} 页。"
            if row is not None:
                idle_end = row["last_active_at"] + limits.idle_seconds
                time_end = row["started_at"] + limits.trip_seconds
                if now < min(idle_end, time_end):
                    status_line += (
                        f" 现在：{row['entry']} 那边在逛，这一趟 {row['pages']} / {limits.trip_pages} 页，"
                        f"{_t(row['started_at'])} 开始。"
                    )
                else:
                    status_line += " 现在没人在用。"
            else:
                status_line += " 现在没人在用。"
        except sqlite3.Error:
            status_line = "清单暂时读不出来。"
        finally:
            if conn is not None:
                conn.close()

    parts = [
        "<!doctype html><html lang='zh'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width, initial-scale=1'>",
        "<meta name='referrer' content='no-referrer'>",
        "<title>他逛过的地方</title>",
        "<style>body{font:15px/1.6 system-ui,sans-serif;margin:1.2em auto;max-width:980px;padding:0 1em;color:#222}"
        "h1{font-size:1.4em}h2{font-size:1.15em;margin-top:1.6em;border-bottom:1px solid #ddd}"
        "h3{font-size:1em;margin:1em 0 .3em;color:#444}table{border-collapse:collapse;width:100%}"
        "td,th{border-bottom:1px solid #eee;padding:.25em .4em;text-align:left;vertical-align:top}"
        "th{color:#666;font-weight:normal}.u{color:#666;word-break:break-all;font-size:.9em}"
        ".b{color:#a33}.s{color:#555}</style></head><body>",
        "<h1>他逛过的地方</h1>",
        f"<p class='s'>{esc(status_line)}</p>",
        f"<p class='s'>时间都是{esc(ZONE_LABEL)}。一趟最多 {limits.trip_pages} 页或 {limits.trip_minutes:g} 分钟，"
        f"{limits.idle_minutes:g} 分钟没动静算下一趟；一天最多 {limits.day_pages} 页。地址去掉了问号后面的部分，不存网页正文。</p>",
    ]
    if not history["days"]:
        parts.append("<p>还没有逛过。</p>")
    for day in history["days"]:
        parts.append(
            f"<h2>{esc(day['day'])} · {day['pages']} 页"
            + (f" · 被挡 {day['blocked']} 次" if day["blocked"] else "")
            + f" · {len(day['trips'])} 趟</h2>"
        )
        for trip in day["trips"]:
            end = trip["end_text"] or ("进行中" if trip["ended_at"] is None else "")
            span = _t(trip["started_at"]) + ("–" + _t(trip["ended_at"]) if trip["ended_at"] else "")
            parts.append(
                f"<h3>{esc(trip['entry'] or '')} · {esc(span)} · {trip['pages']} 页"
                + (f" · 停：{esc(end)}" if end else "")
                + "</h3>"
            )
            parts.append("<table><tr><th>时间</th><th>网站</th><th>标题</th><th>地址</th><th>备注</th></tr>")
            for visit in trip["visits"]:
                cls = " class='b'" if visit["kind"] == "blocked" else ""
                note = visit["note"] or ""
                if visit["kind"] == "page" and visit["status"] and visit["status"] not in ("200",):
                    note = (f"状态 {visit['status']}" + (f"；{note}" if note else ""))
                parts.append(
                    f"<tr{cls}><td>{_t(visit['ts'])}</td><td>{esc(visit['site'] or '')}</td>"
                    f"<td>{esc(visit['title'] or '')}</td><td class='u'>{esc(visit['url'] or '')}</td>"
                    f"<td>{esc(note)}</td></tr>"
                )
            parts.append("</table>")
    parts.append("</body></html>")
    return "".join(parts)


def serve(db_path: str, limits: Limits, host: str = "127.0.0.1", port: int = 8082) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "visits"
        sys_version = ""

        def log_message(self, fmt, *args):  # noqa: D401 - 不往日志里写地址
            return

        def _send(self, status: int, body: bytes, ctype: str = "text/plain; charset=utf-8", head: bool = False):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            if not head:
                self.wfile.write(body)

        def _page(self, head: bool):
            path = self.path.split("?", 1)[0]
            if path not in ("/visits", "/visits/"):
                self._send(404, "没有这一页".encode(), head=head)
                return
            try:
                body = render(db_path, limits).encode("utf-8")
            except Exception:  # noqa: BLE001
                self._send(500, "清单暂时读不出来".encode(), head=head)
                return
            self._send(200, body, "text/html; charset=utf-8", head=head)

        def do_GET(self):
            self._page(False)

        def do_HEAD(self):
            self._page(True)

        def _refuse(self):
            self._send(405, "只读".encode())

        do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, name="hands-visits", daemon=True)
    thread.start()
    return server

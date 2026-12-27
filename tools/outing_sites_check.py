"""清单上的站各打开一次：读不读得出字、多久、有没有拦人的页面，出一张表（K112）。

走的是自由活动真用的那条路：main.py 的临时窗口（outing_open -> outing_read -> outing_end），
同一个 Chrome、同一个过滤代理（内网、被挡的网站照样挡）、同一套只读和不放视频的规矩、同一套读页排版。
不一样的只有：账本、临时目录放在新建的临时目录里，跑完删掉。所以不占他一天的 24 页、不进 /visits、
不占着浏览器（聊天照常用）。不点、不填、不登录，只发 GET；每个站一个干净的临时窗口，读完就关。

用法（镜像里不带这个文件：拷进浏览器容器的 /tmp，用 browser 用户跑；步骤见 docs/r9上线.md）：
    BROWSER_APP_DIR=/app python /tmp/outing_sites_check.py 清单.json [--out 结果.json] [--headless]
清单就是网关仓 app/activity_lane/outing_sites.json 那种：[{"name": "...", "url": "https://..."}, ...]；写 - 就从标准输入读。
MCP_TOKEN、VNC_PASSWORD、VNC_USERNAME 一开头就从环境变量里拿掉，Chrome 拿不到（和 hands/launch.py 一样）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

# 读出这么多字（去掉链接编号）才算"读得出字"。首页常常字少，一两句话也算能读。
MIN_CHARS = 40
# 每个站最多读几段（一段约 3 千 token，和他一样只往下读）。
READ_PARTS = 3

# 看见这些就是拦人的页面，不管页上还有多少字。
_CLOUDFLARE = re.compile(r"challenge-platform|cf-chl|cf_chl_opt|challenges\.cloudflare\.com|/cdn-cgi/challenge|"
                         r"just a moment\.\.\.|checking your browser|attention required! \| cloudflare|"
                         r"正在检查您的浏览器|请稍候…", re.I)
# 这些只有在页上读不出字（或者是报错页）时才算拦人：好好的页上也常带验证码脚本、noscript 提示。
_CAPTCHA = re.compile(r"g-recaptcha|recaptcha/api|hcaptcha|h-captcha|geetest|tencentcaptcha|turing\.captcha|"
                      r"\bcaptcha\b|安全验证|人机验证|滑动验证|拖动滑块|请完成验证|输入验证码|验证码", re.I)
_RATE = re.compile(r"too many requests|访问过于频繁|请求过于频繁|访问太频繁", re.I)
_DENIED = re.compile(r"access denied|403 forbidden|request blocked|访问被拒绝|拒绝访问|访问受限|您的访问被阻断", re.I)
_SCRIPT = re.compile(r"enable javascript|javascript is (disabled|required)|启用\s*javascript|开启\s*javascript|"
                     r"打开\s*javascript|需要\s*javascript", re.I)
_CONSENT = re.compile(r"accept (all )?cookies|cookie (settings|preferences|consent)|we use cookies|"
                      r"接受所有|同意并继续|cookie 设置|使用 cookie", re.I)
_LINK_MARK = re.compile(r"\[\d+\]")


NEVER = ("MCP_TOKEN", "VNC_PASSWORD", "VNC_USERNAME")


def load_sites(path: str) -> list[dict]:
    """读清单。格式不对就整张不跑（和网关一样：一行写错整张不用）。"""
    if path == "-":
        data = json.load(sys.stdin)
    else:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    if not isinstance(data, list) or not data:
        raise ValueError("清单要是一个不空的列表：[{\"name\": ..., \"url\": ...}, ...]")
    sites = []
    for i, item in enumerate(data, 1):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
            raise ValueError(f"第 {i} 行没有名字")
        url = item.get("url")
        try:
            parts = urlsplit(url) if isinstance(url, str) else None
        except ValueError:
            parts = None
        if not parts or parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"第 {i} 行的地址不是 http/https 网址")
        sites.append({"name": item["name"].strip(), "url": url})
    return sites


def wall(title: str, html: str, status: int, chars: int = 0) -> str:
    """这一页是不是拦人的页面（验证、拒绝、太频繁、要脚本）。是就回名字，不是回空。"""
    text = f"{title or ''}\n{(html or '')[:400_000]}"
    if _CLOUDFLARE.search(text):
        return "Cloudflare 验证页"
    weak = chars < MIN_CHARS or status >= 400
    if _CAPTCHA.search(text) and weak:
        return "验证码"
    if status == 429 or (_RATE.search(text) and weak):
        return "访问太频繁"
    if status in (401, 403, 451) or (_DENIED.search(text) and weak):
        return "拒绝访问"
    if _SCRIPT.search(text) and chars < MIN_CHARS:
        return "要开 JavaScript"
    return ""


def prepare_env(work_dir: str | None = None, headless: bool | None = None) -> dict:
    """临时的账本和临时目录。TMPDIR 放短路径：Chrome 在里面建套接字，路径太长会起不来。"""
    work = os.path.abspath(work_dir or tempfile.mkdtemp(prefix="outing-sites-"))
    os.makedirs(work, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="os-", dir="/tmp" if os.path.isdir("/tmp") else work)
    env = {
        "DATA_DIR": os.path.join(work, "data"),
        "PROFILE_DIR": os.path.join(work, "data", "profile-unused"),
        "TMPDIR": tmp,
        "DAY_MAX_PAGES": "1000",
        "K112_WORK": work,
    }
    if headless or (headless is None and not os.environ.get("DISPLAY")):
        if headless is None and os.path.exists("/tmp/.X11-unix/X99"):
            env["DISPLAY"] = ":99"  # 容器里 start.sh 起的那块屏幕：和他真出门一样开着画面
        else:
            env["BROWSER_HEADLESS"] = "1"
    return env


def app_dir() -> str:
    """浏览器的代码在哪儿：BROWSER_APP_DIR，没写就看这个文件是不是在仓里的 tools/ 下，再不然就是容器里的 /app。"""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.environ.get("BROWSER_APP_DIR") or (here if os.path.exists(os.path.join(here, "main.py")) else "/app")


def load_app():
    where = app_dir()
    if where not in sys.path:
        sys.path.insert(0, where)
    import main  # noqa: PLC0415  (要先把 DATA_DIR 这些设好再导入)

    return main


class _Ctx:
    """假的 MCP 请求：只带自由活动那两个请求头。"""

    def __init__(self, token: str) -> None:
        headers = {"x-browser-entry": "free", "x-browser-outing": token}
        self.request_context = SimpleNamespace(request=SimpleNamespace(headers=headers))
        self.session = None


def _status_from(message: str) -> int:
    match = re.search(r"状态码 (\d{3})", message)
    return int(match.group(1)) if match else 0


async def _look(app) -> tuple[str, str]:
    outing = getattr(app, "_outing", None)
    page = getattr(outing, "page", None)
    if page is None:
        return "", ""
    try:
        return await asyncio.wait_for(page.title(), 3), await asyncio.wait_for(page.content(), 5)
    except Exception:
        return "", ""


async def check_one(app, n: int, site: dict, read_parts: int = READ_PARTS) -> dict:
    ctx = _Ctx(uuid4().hex)
    row = {"n": n, "name": site["name"], "url": site["url"], "status": 0, "readable": False, "chars": 0, "parts": 0,
           "open_s": 0.0, "read_s": None, "wall": "", "consent": False, "final": "", "error": "", "blocked": {},
           "partial": False}
    t0 = time.monotonic()
    opened = None
    try:
        opened = json.loads(await app.outing_open(ctx, site["url"]))
    except Exception as exc:  # noqa: BLE001  浏览器的 isError 原话照抄进表
        row["error"] = str(exc)[:300]
        row["status"] = _status_from(row["error"])
    row["open_s"] = round(time.monotonic() - t0, 2)
    try:
        if opened:
            row.update(status=int(opened.get("status") or 0), final=opened.get("url") or "",
                       partial=bool(opened.get("partial")), blocked=dict(opened.get("blocked") or {}))
            t1 = time.monotonic()
            text = []
            part, total = 1, 1
            while part <= min(total, read_parts):
                try:
                    data = json.loads(await app.outing_read(ctx, part))
                except Exception as exc:  # noqa: BLE001
                    row["error"] = str(exc)[:300]
                    break
                total = int(data.get("parts") or 1)
                text.extend(line for line in data.get("lines") or [] if isinstance(line, str))
                row["parts"] = part
                part += 1
            row["read_s"] = round(time.monotonic() - t1, 2)
            row["chars"] = len(_LINK_MARK.sub("", "".join(text)).replace(" ", ""))
        title, html = await _look(app)
        row["wall"] = wall(title, html, row["status"], row["chars"])
        if not row["wall"] and row["error"].startswith("被挡："):
            row["wall"] = "转去登录" if "登录" in row["error"] else "转去别处（被挡）"
        row["consent"] = bool(_CONSENT.search(html or ""))
        row["readable"] = bool(opened) and row["chars"] >= MIN_CHARS and not row["wall"]
    finally:
        try:
            await app.outing_end(ctx)
        except Exception as exc:  # noqa: BLE001
            row["error"] = (row["error"] + "；" if row["error"] else "") + f"收工报错：{exc}"[:200]
    return row


async def check(app, sites: list[dict], read_parts: int = READ_PARTS) -> list[dict]:
    rows = []
    for n, site in enumerate(sites, 1):
        rows.append(await check_one(app, n, site, read_parts))
    return rows


def _cell(value: str) -> str:
    return str(value).replace("|", "｜").replace("\n", " ")


def table(rows: list[dict]) -> str:
    lines = ["| 编号 | 名字 | 地址 | 读得出字 | 用时 | 拦人的页面 | 状态码 | 落地地址 | 备注 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for row in rows:
        read = f"能（约 {row['chars']} 字，{row['parts']} 段）" if row["readable"] else (
            f"不能（读到 {row['chars']} 字）" if row["chars"] else "不能")
        took = row["open_s"] + (row["read_s"] or 0)
        spent = f"{took:.1f} 秒（开 {row['open_s']:.1f}" + (f" + 读 {row['read_s']:.1f}）" if row["read_s"] is not None else "）")
        final = row["final"]
        landed = "同上" if final and final.rstrip("/") == row["url"].rstrip("/") else (final or "—")
        notes = [row["error"]] if row["error"] else []
        if row["partial"]:
            notes.append("15 秒内没加载完，停在加载了的那部分")
        if row["blocked"]:
            notes.append("拦了 " + "、".join(f"{k} {v} 个" for k, v in row["blocked"].items()))
        if row["consent"]:
            notes.append("有 cookie 提示（不挡字）")
        lines.append("| " + " | ".join(_cell(x) for x in (
            row["n"], row["name"], row["url"], read, spent, f"有：{row['wall']}" if row["wall"] else "没有",
            row["status"] or "—", landed, "；".join(notes) or "")) + " |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="清单上的站各打开一次，出一张表")
    parser.add_argument("sites", help="清单 JSON（网关仓 app/activity_lane/outing_sites.json 那种）")
    parser.add_argument("--out", help="结果 JSON 写到哪儿（默认当前目录 outing-sites-<时间>.json）")
    parser.add_argument("--headless", action="store_true", help="不开画面（默认：有屏幕 :99 就开着画面，和他真出门一样）")
    args = parser.parse_args(argv)
    for name in NEVER:
        os.environ.pop(name, None)
    out_path = os.path.abspath(args.out) if args.out else ""
    sites = load_sites(args.sites)
    env = prepare_env(headless=True if args.headless else None)
    os.environ.update(env)
    os.chdir(app_dir())
    started = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    try:
        app = load_app()
        rows = asyncio.run(check(app, sites))
    finally:
        shutil.rmtree(env["K112_WORK"], ignore_errors=True)
        shutil.rmtree(env["TMPDIR"], ignore_errors=True)
    out = out_path or os.path.join(tempfile.gettempdir(), f"outing-sites-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump({"started": started, "sites": len(sites), "rows": rows}, fh, ensure_ascii=False, indent=2)
    print(f"清单上的站各打开一次（{started}，{len(sites)} 个站；临时窗口、临时账本，不占他的页数）\n")
    print(table(rows))
    readable = sum(row["readable"] for row in rows)
    print(f"\n读得出字的 {readable}/{len(rows)} 个；结果也写在 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

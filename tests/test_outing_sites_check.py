"""K112：tools/outing_sites_check.py（清单上的站各打开一次，出一张表）。

不用浏览器的部分（读清单、认拦人的页面、排表）直接测；用浏览器的那条（真的 main.py 临时窗口 + 真 Chrome + 本地假网站）
要 Playwright 和 Chrome，没有就跳过。假网站的域名只在这个测试进程里指到 127.0.0.1。
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

from tools import outing_sites_check as check  # noqa: E402


def test_reads_the_gateway_list_and_refuses_a_bad_line(tmp_path):
    good = tmp_path / "sites.json"
    good.write_text(json.dumps([{"name": "故宫博物院", "url": "https://www.dpm.org.cn/"},
                                {"name": "NASA 每日一天文图", "url": "https://apod.nasa.gov/apod/astropix.html"}],
                               ensure_ascii=False), encoding="utf-8")
    assert [s["name"] for s in check.load_sites(str(good))] == ["故宫博物院", "NASA 每日一天文图"]
    for bad in ([{"name": "x", "url": "ftp://a.example/"}], [{"name": "x"}], {"name": "x", "url": "https://a.example/"}, []):
        path = tmp_path / "bad.json"
        path.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValueError):
            check.load_sites(str(path))


@pytest.mark.parametrize("title,html,status,want", [
    ("Just a moment...", "<div id=challenge-platform></div>", 403, "Cloudflare 验证页"),
    ("请稍候", "<script src='https://challenges.cloudflare.com/turnstile/v0/api.js'></script>", 200, "Cloudflare 验证页"),
    ("登录", "<div class='g-recaptcha' data-sitekey=x></div>", 200, "验证码"),
    ("安全验证", "<p>请完成安全验证后继续访问</p>", 200, "验证码"),
    ("403 Forbidden", "<h1>Access Denied</h1>", 403, "拒绝访问"),
    ("Too Many Requests", "<p>slow down</p>", 429, "访问太频繁"),
    ("App", "<noscript>You need to enable JavaScript to run this app.</noscript>", 200, "要开 JavaScript"),
    ("故宫博物院", "<p>紫禁城建成于明永乐十八年。</p>", 200, ""),
])
def test_names_the_page_that_stops_a_reader(title, html, status, want):
    assert check.wall(title, html, status) == want


def test_the_table_has_one_row_per_site_and_says_why():
    rows = [
        {"n": 1, "name": "好读的站", "url": "https://a.example/", "status": 200, "readable": True, "chars": 2480,
         "parts": 2, "open_s": 1.2, "read_s": 0.3, "wall": "", "consent": False, "final": "https://a.example/",
         "error": "", "blocked": {}, "partial": False},
        {"n": 2, "name": "拦人的站", "url": "https://b.example/", "status": 403, "readable": False, "chars": 0,
         "parts": 0, "open_s": 2.0, "read_s": None, "wall": "Cloudflare 验证页", "consent": False,
         "final": "https://b.example/", "error": "打开了，但这是报错页（状态码 403），不算看过。", "blocked": {}, "partial": False},
    ]
    table = check.table(rows)
    lines = table.splitlines()
    assert lines[0].startswith("| 编号 | 名字 |") and len(lines) == 2 + len(rows)
    assert "能（约 2480 字，2 段）" in lines[2] and "| 没有 |" in lines[2] and "1.5 秒" in lines[2]
    assert "不能" in lines[3] and "有：Cloudflare 验证页" in lines[3] and "403" in lines[3]


# ── 真的临时窗口 + 真 Chrome + 本地假网站 ──

WALLS = {
    "/k112-cf": (503, "Just a moment...", "<div id='challenge-platform'>Checking your browser before accessing.</div>"),
    "/k112-captcha": (200, "安全验证", "<p>请完成安全验证后继续访问。</p><div class='g-recaptcha'></div>"),
    "/k112-js": (200, "", "<noscript>You need to enable JavaScript to run this app.</noscript><div id=root></div>"),
}


def _browser_ready() -> bool:
    try:
        importlib.import_module("playwright.async_api")
        importlib.import_module("PIL")
        importlib.import_module("mcp.server.fastmcp")
    except Exception:
        return False
    return bool(os.environ.get("PLAYWRIGHT_BROWSERS_PATH"))


@pytest.mark.skipif(not _browser_ready(), reason="要 Playwright、Pillow、mcp 和 Chrome（PLAYWRIGHT_BROWSERS_PATH）")
def test_each_site_opened_once_in_a_throwaway_window(tmp_path):
    import fake_sites
    import launch_server

    # launch_server 一导入就把 mcp 替身放到最前面；这里要的是真库（_browser_ready 已经导入过）。
    sys.path[:] = [p for p in sys.path if not p.endswith("stub_mcp")]
    real = fake_sites.museum

    def museum(path, query):
        if path in WALLS:
            status, title, body = WALLS[path]
            return status, fake_sites.page(title, body)
        if path == "/k112-to-login":
            return 302, "http://garden.test/account/login"
        return real(path, query)

    fake_sites.museum = museum
    servers = fake_sites.start_all()
    sites = [{"name": "安静博物馆", "url": "http://museum.test/"},
             {"name": "假的五秒盾", "url": "http://museum.test/k112-cf"},
             {"name": "要验证码", "url": "http://museum.test/k112-captcha"},
             {"name": "只有脚本", "url": "http://museum.test/k112-js"},
             {"name": "转去登录", "url": "http://museum.test/k112-to-login"},
             {"name": "没有这一页", "url": "http://museum.test/missing"},
             {"name": "慢站", "url": "http://museum.test/slow"}]
    env = check.prepare_env(str(tmp_path / "work"), headless=True)
    os.environ.update(env)
    if os.environ.get("HANDS_TEST_SHELL") == "1":
        launch_server.use_headless_shell()
    try:
        app = check.load_app()
        hosts = json.loads(fake_sites.resolver_env()["HANDS_TEST_HOSTS"])
        resolver = launch_server.TestResolver(hosts, {})
        app.RESOLVER = resolver
        app.PROXY.resolver = resolver
        fake_sites.reset_log()
        rows = asyncio.run(check.check(app, sites))
    finally:
        for server in servers:
            server.shutdown()
    by = {row["name"]: row for row in rows}
    assert [row["n"] for row in rows] == list(range(1, len(sites) + 1))
    ok = by["安静博物馆"]
    assert ok["readable"] and ok["chars"] > 10 and ok["wall"] == "" and ok["status"] == 200, ok
    assert by["假的五秒盾"]["wall"] == "Cloudflare 验证页" and not by["假的五秒盾"]["readable"], by["假的五秒盾"]
    assert by["要验证码"]["wall"] == "验证码", by["要验证码"]
    assert by["只有脚本"]["wall"] == "要开 JavaScript" and not by["只有脚本"]["readable"], by["只有脚本"]
    assert by["转去登录"]["wall"] == "转去登录" and not by["转去登录"]["readable"], by["转去登录"]
    assert by["没有这一页"]["status"] == 404 and not by["没有这一页"]["readable"], by["没有这一页"]
    slow = by["慢站"]
    assert not slow["readable"] and "超时" in slow["error"] and slow["open_s"] < 20, slow
    # 只读：假站只收到 GET（服务器自己 302 过去的登录页 Chrome 会 GET 一下，落地再核时退回空白页，不读）；
    # 每站一个临时窗口，收完就关；账本在临时目录里。
    assert all(h["method"] in ("GET", "HEAD") for h in fake_sites.LOG), fake_sites.LOG
    assert app._outing is None
    assert str(app.HANDS_DIR).startswith(str(tmp_path)), app.HANDS_DIR
    table = check.table(rows)
    assert table.count("\n") == len(sites) + 1
    print("\n" + table)


def test_the_command_line_drops_the_secrets_before_chrome(tmp_path, monkeypatch):
    """命令行一开头就拿掉三样口令；清单可以从标准输入读。"""
    import io

    seen = {}

    async def fake_check(app, sites, read_parts=check.READ_PARTS):
        seen.update({name: os.environ.get(name) for name in check.NEVER}, sites=sites)
        return []

    for name in check.NEVER:
        monkeypatch.setenv(name, "k112-should-not-reach-chrome")
    monkeypatch.setattr(check, "check", fake_check)
    monkeypatch.setattr(check, "load_app", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps([{"name": "甲", "url": "https://a.example/"}])))
    monkeypatch.chdir(tmp_path)
    assert check.main(["-", "--out", str(tmp_path / "out.json"), "--headless"]) == 0
    assert all(seen[name] is None for name in check.NEVER) and seen["sites"][0]["name"] == "甲"
    assert json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))["sites"] == 1

"""不用浏览器的单元测试：地址规则、过滤代理、记账、链接分类、分段、视频判断、清单页。

python -m pytest tests/test_units.py -q
"""

import asyncio
import ipaddress
import os
import socket
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hands import ledger, media, netguard, pagetext, visits_page  # noqa: E402

# ── netguard ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1", "127.8.9.10", "10.0.0.5", "172.17.0.2", "192.168.1.1", "100.64.0.1",
        "169.254.169.254", "0.0.0.0", "224.0.0.1", "240.0.0.1", "255.255.255.255",
        "::1", "::", "fe80::1", "fc00::1", "fd12::1", "::ffff:10.0.0.1", "::ffff:127.0.0.1",
        "2002:0a00:0001::1", "64:ff9b::a00:1", "64:ff9b:1::1", "2001:db8::1",
    ],
)
def test_internal_addresses_blocked(ip):
    assert netguard.ip_block_reason(ip) is not None


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_addresses_allowed(ip):
    assert netguard.ip_block_reason(ip) is None


def test_nat64_is_blocked_conservatively():
    # 64:ff9b::/96 落在 Python 认定的保留段里，连外面的也一起挡；容器里用不到 NAT64。
    assert netguard.ip_block_reason("64:ff9b::808:808") is not None


def test_extra_networks_block_server_own_address():
    nets = netguard.parse_networks("203.0.114.7/32, 2001:4860::/32")
    assert netguard.ip_block_reason("8.8.8.8", nets) is None
    assert netguard.ip_block_reason("203.0.114.7", nets) == "服务器自己的地址"
    assert netguard.ip_block_reason("2001:4860::8888", nets) == "服务器自己的地址"
    with pytest.raises(ValueError):
        netguard.parse_networks("not-an-ip")


def test_domain_rules():
    policy = netguard.Policy()
    for host in ["taobao.com", "www.taobao.com", "detail.tmall.com", "m.tb.cn", "h5.meituan.com",
                 "www.xiaohongshu.com", "sns-img.xhscdn.com", "render.alipay.com", "www.dianping.com"]:
        assert policy.blocked_domain(host), host
    for host in ["example.com", "notaobao.com", "taobao.com.example.org"]:
        assert policy.blocked_domain(host) is None, host
    assert netguard.parse_domains(None, ("a.com",)) == ("a.com",)
    assert netguard.parse_domains("", ("a.com",)) == ()
    assert netguard.parse_domains(" B.com., c.com ") == ("b.com", "c.com")


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd", "javascript:alert(1)", "ftp://example.com/", "http://user:pw@example.com/",
        "http://localhost:8081/mcp", "http://127.0.0.1:8081/", "http://[::1]/", "http://10.1.2.3/",
        "http://gateway/", "http://printer.local/", "http://db.internal/", "http://2130706433/",
        "https://www.taobao.com/", "http://example.com:99999/",
    ],
)
def test_url_reason_blocks(url):
    assert netguard.Policy().url_reason(url)


def test_allowlist_only_for_top_level():
    policy = netguard.Policy(allowed_domains=("example.com",))
    assert policy.url_reason("https://other.org/") is not None
    assert policy.url_reason("https://other.org/", top_level=False) is None
    assert policy.url_reason("https://www.example.com/a") is None


class _MapResolver(netguard.Resolver):
    def __init__(self, mapping, trusted=()):
        self.mapping = mapping
        self._trusted = set(trusted)

    async def resolve(self, host, port):
        if host not in self.mapping:
            raise OSError("no such host")
        value = self.mapping[host]
        if isinstance(value, tuple):
            return [value]
        return [(ip, port) for ip in value]

    def trusted(self, host):
        return host in self._trusted


def test_check_connect_uses_resolved_addresses():
    policy = netguard.Policy()
    resolver = _MapResolver({
        "public.example": ["93.184.216.34"],
        "rebind.example": ["93.184.216.34", "10.0.0.7"],
        "sneaky.example": ["127.0.0.1"],
    })

    async def go():
        ok = await policy.check_connect("public.example", 443, resolver)
        mixed = await policy.check_connect("rebind.example", 443, resolver)
        loop = await policy.check_connect("sneaky.example", 80, resolver)
        missing = await policy.check_connect("nothing.example", 80, resolver)
        blocked = await policy.check_connect("www.taobao.com", 443, resolver)
        return ok, mixed, loop, missing, blocked

    ok, mixed, loop, missing, blocked = asyncio.run(go())
    assert ok.ok and ok.addrs == (("93.184.216.34", 443),)
    assert not mixed.ok and "内网" in mixed.reason
    assert not loop.ok and "本机" in loop.reason
    assert not missing.ok
    assert not blocked.ok and "taobao" in blocked.reason


# ── 过滤代理 ──────────────────────────────────────────────────


class _Echo(BaseHTTPRequestHandler):
    hits = []

    def log_message(self, *a):
        return

    def do_GET(self):
        _Echo.hits.append((self.headers.get("Host"), self.path, self.headers.get("Connection")))
        body = b"hello"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture()
def proxy_env():
    _Echo.hits = []
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    port = upstream.server_address[1]
    resolver = _MapResolver(
        {"site.test": ("127.0.0.1", port), "evil.test": ["127.0.0.1"]}, trusted={"site.test"}
    )
    log = netguard.BlockLog()
    proxy = netguard.FilterProxy(netguard.Policy(), resolver, log)
    proxy_port = proxy.start()
    yield proxy_port, port, log
    upstream.shutdown()


def _raw(port, data, read=True):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(data)
        if not read:
            return b""
        out = b""
        s.settimeout(5)
        try:
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                out += chunk
        except socket.timeout:
            pass
        return out


def test_proxy_forwards_allowed_http_and_closes(proxy_env):
    proxy_port, _, _ = proxy_env
    # 同一个连接里塞两个请求：第二个（去内网）不能被读到、更不能被转发。
    req = (
        b"GET http://site.test/one?x=1 HTTP/1.1\r\nHost: site.test\r\nProxy-Connection: keep-alive\r\n\r\n"
        b"GET http://127.0.0.1:1/two HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
    )
    out = _raw(proxy_port, req)
    assert out.startswith(b"HTTP/1.0 200") or out.startswith(b"HTTP/1.1 200")
    assert out.endswith(b"hello")
    assert _Echo.hits == [("site.test", "/one?x=1", "close")]


@pytest.mark.parametrize(
    "target",
    [
        b"GET http://127.0.0.1:%d/ HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET http://evil.test:%d/ HTTP/1.1\r\nHost: x\r\n\r\n",
        b"GET http://www.taobao.com/ HTTP/1.1\r\nHost: x\r\n\r\n",
        b"CONNECT 127.0.0.1:%d HTTP/1.1\r\nHost: x\r\n\r\n",
        b"CONNECT [::1]:%d HTTP/1.1\r\n\r\n",
        b"CONNECT evil.test:%d HTTP/1.1\r\n\r\n",
        b"CONNECT 169.254.169.254:80 HTTP/1.1\r\n\r\n",
        b"CONNECT localhost:%d HTTP/1.1\r\n\r\n",
    ],
)
def test_proxy_refuses_internal(proxy_env, target):
    proxy_port, port, log = proxy_env
    mark = log.mark()
    payload = target % port if b"%d" in target else target
    out = _raw(proxy_port, payload)
    assert out.startswith(b"HTTP/1.1 403")
    assert "被挡".encode() in out
    assert _Echo.hits == []
    assert log.since(mark)


def test_proxy_tunnel_to_allowed_host(proxy_env):
    proxy_port, port, _ = proxy_env
    with socket.create_connection(("127.0.0.1", proxy_port), timeout=5) as s:
        s.sendall(b"CONNECT site.test:443 HTTP/1.1\r\n\r\n")
        head = s.recv(4096)
        assert head.startswith(b"HTTP/1.1 200")
        s.sendall(b"GET /tunnel HTTP/1.1\r\nHost: site.test\r\nConnection: close\r\n\r\n")
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    assert data.endswith(b"hello")
    assert _Echo.hits[-1][1] == "/tunnel"


# ── 记账 ──────────────────────────────────────────────────────


class Clock:
    def __init__(self, t=1_766_400_000.0):  # 2025-12-22 前后，具体哪天不重要
        self.t = t

    def __call__(self):
        return self.t


def _ledger(tmp_path, clock, **kw):
    return ledger.Ledger(str(tmp_path / "h.sqlite3"), ledger.Limits(**kw), clock=clock)


def test_trip_cap_and_cooldown(tmp_path):
    clock = Clock()
    led = _ledger(tmp_path, clock)
    trip = led.admit("orangechat")
    for i in range(8):
        clock.t += 30
        ticket = led.reserve_page(trip.id, "orangechat", f"https://e.example/{i}?q=secret")
        assert ticket.trip_page == i + 1
    clock.t += 30
    with pytest.raises(ledger.Refused) as exc:
        led.reserve_page(trip.id, "orangechat", "https://e.example/9")
    assert exc.value.code == "pages" and "8 页" in str(exc.value)
    clock.t += 60
    with pytest.raises(ledger.Refused) as exc:
        led.admit("orangechat")
    assert exc.value.code == "cooldown"
    # 别的入口不受这一趟的冷却影响
    other = led.admit("tg")
    assert other.entry == "tg"
    # 清单里不存问号后面的部分
    rows = sqlite3.connect(led.path).execute("SELECT url FROM visits").fetchall()
    assert all("?" not in r[0] and "secret" not in r[0] for r in rows)


def test_busy_marker_and_idle_release(tmp_path):
    clock = Clock()
    led = _ledger(tmp_path, clock)
    led.admit("orangechat")
    clock.t += 60
    with pytest.raises(ledger.Refused) as exc:
        led.admit("tg")
    assert exc.value.code == "busy" and "正在外面看东西" in str(exc.value) and "orangechat" in str(exc.value)
    clock.t += 10 * 60 + 1  # 10 分钟没动静
    trip = led.admit("tg")
    assert trip.entry == "tg"
    first = sqlite3.connect(led.path).execute("SELECT end_code FROM trips ORDER BY id LIMIT 1").fetchone()[0]
    assert first == "idle"


def test_trip_minutes_cap(tmp_path):
    clock = Clock()
    led = _ledger(tmp_path, clock)
    trip = led.admit("a")
    for _ in range(3):
        clock.t += 5 * 60 - 1  # 一直有动静，但总时长到 15 分钟
        led.admit("a")
    clock.t += 10
    with pytest.raises(ledger.Refused) as exc:
        led.admit("a")
    assert exc.value.code == "cooldown" and "15 分钟" in str(exc.value)
    assert sqlite3.connect(led.path).execute("SELECT end_code FROM trips WHERE id=?", (trip.id,)).fetchone()[0] == "minutes"


def test_day_cap_survives_restart(tmp_path):
    clock = Clock()
    led = _ledger(tmp_path, clock)
    entries = ["a", "b", "c"]
    for n, entry in enumerate(entries):
        trip = led.admit(entry)
        for _ in range(8):
            clock.t += 10
            led.reserve_page(trip.id, entry, "https://e.example/")
        clock.t += 11 * 60
    # "重启"：新对象、同一个文件
    led2 = _ledger(tmp_path, clock)
    trip = led2.admit("a")
    with pytest.raises(ledger.Refused) as exc:
        led2.reserve_page(trip.id, "a", "https://e.example/")
    assert exc.value.code == "day" and "24" in str(exc.value)
    assert led2.status()["day_pages_used"] == 24
    clock.t += 86400
    trip = led2.admit("b")
    assert led2.reserve_page(trip.id, "b", "https://e.example/").day_page == 1


def test_restart_keeps_open_trip(tmp_path):
    clock = Clock()
    led = _ledger(tmp_path, clock)
    trip = led.admit("a")
    for _ in range(5):
        led.reserve_page(trip.id, "a", "https://e.example/")
    led2 = _ledger(tmp_path, clock)
    again = led2.admit("a")
    assert again.id == trip.id and again.pages == 5


def test_strip_query():
    assert ledger.strip_query("https://a.example:8443/p/q?token=1#x") == "https://a.example:8443/p/q"
    assert ledger.strip_query("http://[::1]:80/a?b") == "http://[::1]:80/a"
    assert ledger.strip_query("javascript:alert(1)") == ""


# ── 链接分类与分段 ────────────────────────────────────────────


@pytest.mark.parametrize(
    "url,kind",
    [
        ("https://f.example/member.php?mod=logging&action=login", "login"),
        ("https://f.example/login?next=/", "login"),
        ("https://f.example/user/register", "login"),
        ("https://f.example/wp-login.php?redirect_to=/x", "login"),
        ("https://accounts.google.com/ServiceLogin", "login"),
        ("https://f.example/forum.php?mod=post&action=newthread&fid=2", "post"),
        ("https://f.example/thread/3/reply", "post"),
        ("https://f.example/vote?id=3&how=up", "post"),
        ("https://f.example/posts/new", "post"),
        ("https://news.example/submit", "post"),
        ("https://shop.example/cart", "pay"),
        ("https://pay.example.com/x", "pay"),
        ("https://f.example/thread/3", None),
        ("https://blog.example/posts/how-to-login-to-ssh", None),
        ("https://blog.example/2026/12/payment-systems-explained", None),
        ("https://blog.example/tag/vote-counting", None),
    ],
)
def test_action_kind(url, kind):
    assert pagetext.action_kind(url) == kind


def test_build_numbers_and_parts():
    policy = netguard.Policy()
    links = [{"href": "https://site.example/a", "text": "第一篇"}, {"href": "https://site.example/login", "text": "登录"},
             {"href": "https://site.example/a#c", "text": "又是第一篇"}, {"href": "https://www.taobao.com/", "text": "淘宝"},
             {"href": "javascript:void(0)", "text": "x"}, {"href": "https://site.example/page#top", "text": "顶部"}]
    lines = ["\x010\x02第一篇 \x011\x02登录 \x012\x02又是第一篇 \x013\x02淘宝 \x014\x02x \x015\x02顶部"]
    lines += ["长长的一段话，" * 120 + f"第 {i} 段" for i in range(30)]
    raw = {"url": "https://site.example/page", "title": "测试页", "lines": lines, "links": links, "videos": []}
    reading = pagetext.build(raw, policy)
    assert reading.links == {1: "https://site.example/a"}
    assert "[1]第一篇" in reading.parts[0] and "[1]又是第一篇" in reading.parts[0]
    assert "登录" in reading.parts[0] and "[2]" not in reading.parts[0]
    assert "登录注册类 1 个" in reading.parts[0] and "被挡的网站或内网 1 个" in reading.parts[0]
    assert len(reading.parts) >= 3
    for part in reading.parts:
        assert part.startswith(pagetext.HEADER)
        assert pagetext.estimate_tokens(part) <= 3300
    assert "第 29 段" in reading.parts[-1]


def test_build_empty_page():
    reading = pagetext.build({"url": "https://e.example/", "title": "", "lines": [], "links": []}, netguard.Policy())
    assert len(reading.parts) == 1 and "没读到看得见的字" in reading.parts[0]


# ── 视频 ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url,rtype,expect",
    [
        ("https://v.example/a.mp4", "media", "video"),
        ("https://v.example/anything", "media", "video"),
        ("https://v.example/live/index.m3u8", "xhr", "video"),
        ("https://v.example/seg-001.m4s", "fetch", "video"),
        ("https://v.example/seg.ts", "xhr", "video"),
        ("https://rr3---sn.googlevideo.com/videoplayback?mime=video%2Fmp4", "xhr", "video"),
        ("https://upos-sz.bilivideo.com/x/y.m4s", "fetch", "video"),
        ("https://v.example/song.mp3", "fetch", "audio"),
        ("https://v.example/movie.mp4", "document", "video"),
        ("https://v.example/watch/123", "document", None),
        ("https://v.example/cover.jpg", "image", None),
        ("https://v.example/zh.vtt", "texttrack", None),
        ("https://v.example/app.ts", "script", None),
        ("https://v.example/api/comments?page=2", "fetch", None),
        ("https://i.vimeocdn.com/thumb.jpg", "image", None),
    ],
)
def test_media_classify(url, rtype, expect):
    assert media.classify(url, rtype) == expect


# ── 清单页 ────────────────────────────────────────────────────


def test_visits_page_escapes_and_has_no_body(tmp_path):
    clock = Clock(time.time())
    led = _ledger(tmp_path, clock)
    trip = led.admit("橘瓣")
    ticket = led.reserve_page(trip.id, "橘瓣", "https://e.example/a?secret=1")
    led.finish_page(ticket.visit_id, url="https://e.example/a?secret=1", title="<script>alert(1)</script>标题", status="200")
    led.record_blocked(trip.id, "橘瓣", "http://10.0.0.1/x", "内网或保留地址")
    html_text = visits_page.render(led.path, led.limits, now=clock.t)
    assert "<script>alert(1)" not in html_text and "&lt;script&gt;" in html_text
    assert "secret" not in html_text
    assert "橘瓣" in html_text and "被挡" in html_text
    assert "现在：橘瓣 那边在逛" in html_text


def test_visits_server_read_only(tmp_path):
    import urllib.error
    import urllib.request

    clock = Clock(time.time())
    led = _ledger(tmp_path, clock)
    server = visits_page.serve(led.path, led.limits, port=0)
    port = server.server_address[1]
    body = urllib.request.urlopen(f"http://127.0.0.1:{port}/visits").read().decode()
    assert "他逛过的地方" in body
    for method in ("POST", "PUT", "DELETE"):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/visits", method=method, data=b"x")
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 405
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/other")
    assert exc.value.code == 404
    server.shutdown()


# ── 启动器：干净的环境变量 ────────────────────────────────────


def test_launch_env_drops_secrets():
    from hands import launch

    source = {
        "PATH": "/usr/bin", "MCP_TOKEN": "t" * 32, "VNC_PASSWORD": "p" * 12, "VNC_USERNAME": "u",
        "READ_ONLY_MODE": "true", "BLOCKED_DOMAINS": "", "SOME_OTHER_SECRET": "x", "DISPLAY": ":99",
    }
    env = launch.clean_env(source, "/data/browser-home", "browser")
    assert "MCP_TOKEN" not in env and "VNC_PASSWORD" not in env and "VNC_USERNAME" not in env
    assert "SOME_OTHER_SECRET" not in env
    assert env["READ_ONLY_MODE"] == "true" and env["BLOCKED_DOMAINS"] == "" and env["DISPLAY"] == ":99"
    assert env["HOME"] == "/data/browser-home" and env["USER"] == "browser"


# ── 时区：一天从她那边的半夜算起 ──


def test_day_rolls_over_at_los_angeles_midnight(tmp_path):
    assert ledger.ZONE.key == "America/Los_Angeles"
    midnight = 1_766_476_800.0  # 2025-12-23 08:00 UTC = 洛杉矶 12-23 00:00
    assert ledger.day_key(midnight - 1) == "2025-12-22"
    assert ledger.day_key(midnight) == "2025-12-23"
    assert ledger.hhmm(midnight + 60) == "洛杉矶时间 00:01"
    # 夏令时那半年差 7 小时
    assert ledger.day_key(1_782_889_200.0) == "2026-07-01" and ledger.day_key(1_782_889_199.0) == "2026-06-30"
    clock = Clock()
    clock.t = midnight - 600
    led = _ledger(tmp_path, clock, day_pages=1)
    led.reserve_page(led.admit("a").id, "a", "https://a.example/")
    with pytest.raises(ledger.Refused) as exc:
        led.reserve_page(led.admit("a").id, "a", "https://a.example/")
    assert exc.value.code == "day" and "UTC" not in str(exc.value)
    clock.t = midnight + 1
    assert led.reserve_page(led.admit("b").id, "b", "https://a.example/").day_page == 1
    page = visits_page.render(led.path, led.limits, now=clock.t)
    assert "UTC" not in page and "洛杉矶时间" in page and "00:00" in page and "23:50" in page


def test_timezone_bad_value_falls_back():
    for raw in (None, "", "没有这个地方", "../../etc/passwd"):
        assert ledger._load_zone(raw)[0].key == "America/Los_Angeles"
    assert ledger._load_zone("Asia/Taipei")[1] == "Asia/Taipei 时间"


def test_selfcheck_loopback_and_env(monkeypatch, tmp_path, capsys):
    from hands import selfcheck

    rows = {
        "/proc/net/tcp": ["0100007F:1F91", "0B00007F:A8A3", "00000000:1F90", "0500A8C0:1770"],
        "/proc/net/tcp6": ["00000000000000000000000001000000:0050", "0000000000000000FFFF00000100007F:0051",
                           "00000000000000000000000000000000:0052"],
    }
    real_open = open

    def fake_open(path, *a, **k):
        if path in rows:
            import io
            return io.StringIO("头\n" + "\n".join(f" 0: {r} 00000000:0000 0A" for r in rows[path]))
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", fake_open)
    got = dict(selfcheck._listening())
    assert got[0x1F91] == got[0xA8A3] == got[0x50] == got[0x51] == "只有本机"
    assert got[0x1F90] == got[0x52] == "0.0.0.0/::" and got[0x1770] == "其他地址"
    monkeypatch.undo()
    assert "PATH" in selfcheck._env_names(os.getpid(), os.getuid())

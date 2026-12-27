import asyncio
import collections
import io
import json
import os
import re
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from mcp.server.fastmcp import Context, FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from PIL import Image as PILImage
from playwright.async_api import BrowserContext, Page, async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from hands import ledger as ledger_mod
from hands import media, netguard, pagetext, visits_page
from hands import outing as outing_mod


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", ""}


def _env_number(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    return max(low, min(value, high))


PORT = int(os.environ.get("PORT", 8080))
# 只听容器自己：外面只能经过 nginx（/mcp 验 Bearer）进来，同一内网的别的容器直连不到。
BIND_HOST = os.environ.get("MCP_BIND_HOST", "127.0.0.1")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
# 全新的空资料夹。旧的 browser-profile 原样留着，退回旧版时它还在。
PROFILE_DIR = Path(os.environ.get("PROFILE_DIR") or (DATA_DIR / "browser-profile-v2"))
OLD_PROFILE_DIR = DATA_DIR / "browser-profile"
HANDS_DIR = DATA_DIR / "hands"
READ_ONLY_MODE = os.environ.get("READ_ONLY_MODE", "true").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}
ALLOWED_DOMAINS = netguard.parse_domains(os.environ.get("ALLOWED_DOMAINS", ""))
BLOCKED_DOMAINS = netguard.parse_domains(
    os.environ.get("BLOCKED_DOMAINS"), netguard.DEFAULT_BLOCKED_DOMAINS
)
BLOCKED_NETWORKS = netguard.parse_networks(os.environ.get("BLOCKED_NETWORKS"))
CHROME_SANDBOX = os.environ.get("CHROME_SANDBOX", "auto").strip().lower()
# 只给本地测试用。线上要开着画面，她才能在 noVNC 里看。
HEADLESS = _env_flag("BROWSER_HEADLESS", False)
VISITS_PORT = int(os.environ.get("VISITS_PORT", 8082))
# 网关 20 秒就断，每个工具都要在这之前收住。
TOOL_DEADLINE = _env_number("TOOL_DEADLINE_SECONDS", 15, 5, 15)
LIMITS = ledger_mod.Limits(
    trip_pages=int(_env_number("TRIP_MAX_PAGES", 8, 1, 100)),
    trip_minutes=_env_number("TRIP_MAX_MINUTES", 15, 0.05, 240),
    idle_minutes=_env_number("TRIP_IDLE_MINUTES", 10, 0.05, 240),
    day_pages=int(_env_number("DAY_MAX_PAGES", 24, 1, 1000)),
)

DATA_DIR.mkdir(parents=True, exist_ok=True)
PROFILE_DIR.mkdir(parents=True, exist_ok=True)
HANDS_DIR.mkdir(parents=True, exist_ok=True)

POLICY = netguard.Policy(BLOCKED_DOMAINS, ALLOWED_DOMAINS, BLOCKED_NETWORKS)
BLOCKLOG = netguard.BlockLog()
RESOLVER = netguard.Resolver()
PROXY = netguard.FilterProxy(POLICY, RESOLVER, BLOCKLOG)
LEDGER = ledger_mod.Ledger(str(HANDS_DIR / "hands.sqlite3"), LIMITS)
# 临时窗口跟着旧进程消失，只收它留下的占用。
LEDGER.release_entry(outing_mod.FREE_ENTRY)
STATS: collections.Counter = collections.Counter()
READER_JS = (Path(__file__).resolve().parent / "hands" / "reader.js").read_text(encoding="utf-8")
# 小红书在这台上挡着，它的几个工具就不列出来；家里那台放开以后自动回来。
XHS_TOOLS = POLICY.blocked_domain("www.xiaohongshu.com") is None
# K96：自由活动的临时窗口。默认关着：关着时工具清单、security_status 和以前一字不差。
FREE_OUTING_ENABLED = _env_flag("FREE_OUTING_ENABLED", False)

CHROME_ARGS = [
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-crash-reporter",
    "--no-first-run",
    "--disable-default-apps",
    # 一个网页最多用 512 MB 的 JS 内存，超了这个网页崩，浏览器不崩。
    "--js-flags=--max-old-space-size=512",
    *media.CHROME_ARGS,
]

mcp = FastMCP(
    "browser",
    host=BIND_HOST,
    port=PORT,
    # nginx 在前面验口令，并把公网域名原样作为 Host 转进来；这里不再按 Host 拦，
    # 否则绑 127.0.0.1 时 FastMCP 会自动只认 127.0.0.1 这个 Host，橘瓣就连不上了。
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

_playwright = None
_context: Optional[BrowserContext] = None
_page: Optional[Page] = None
_cdp = None
_cdp_page: Optional[Page] = None
_lock: Optional[asyncio.Lock] = None
_nav_serial = 0
_reading: Optional[pagetext.Reading] = None
_reading_serial = -1
SANDBOX_STATE = {"mode": CHROME_SANDBOX, "enabled": None, "reason": "", "verified": None}


def get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def write_blocked(action: str) -> str:
    return (
        f"[已阻止] {action}：当前 READ_ONLY_MODE=true。"
        "如需允许写入操作，请在确认风险后将 READ_ONLY_MODE 设置为 false 并重新部署。"
    )


def hostname_matches(hostname: str, domain: str) -> bool:
    return netguard.host_matches(hostname, domain)


# ── 每次调用：谁在用、多久收住 ──────────────────────────────────

_ENTRY_CHARS = re.compile(r"[^0-9A-Za-z_.\-\u4e00-\u9fff]")


def entry_of(ctx: Optional[Context]) -> str:
    """哪个入口在用：先看请求头 X-Browser-Entry，再看 MCP 客户端名字，都没有算 default。"""
    value = None
    if ctx is not None:
        try:
            request = ctx.request_context.request
            if request is not None:
                value = request.headers.get("x-browser-entry")
        except Exception:
            value = None
        if not value:
            try:
                info = ctx.session.client_params.clientInfo
                value = info.name if info else None
            except Exception:
                value = None
    value = _ENTRY_CHARS.sub("", (value or "").strip())[:32]
    return value or "default"


def admit(ctx: Optional[Context]) -> tuple[str, ledger_mod.Trip]:
    entry = entry_of(ctx)
    if entry == outing_mod.FREE_ENTRY:
        # K96：自由活动只用自己的临时窗口，碰不到这个浏览器里开着的页面（聊天、她在画面里开的）。
        raise ToolError("[已阻止] 自由活动只用自己的临时窗口（outing_open 这几样），不碰这个浏览器里开着的页面。")
    try:
        trip = LEDGER.admit(entry)
    except ledger_mod.Refused as exc:
        raise ToolError(str(exc)) from None
    if _outing is not None:
        # 别的入口能用了，说明自由活动那一趟已经过了（网关没来得及收）：临时窗口也关掉。
        asyncio.ensure_future(_release_outing(_outing))
    return entry, trip


class Deadline:
    def __init__(self, seconds: float = TOOL_DEADLINE) -> None:
        self.end = time.monotonic() + seconds

    def left(self, reserve: float = 0.0) -> float:
        return max(0.0, self.end - time.monotonic() - reserve)


@asynccontextmanager
async def browser_turn(deadline: Deadline):
    lock = get_lock()
    try:
        await asyncio.wait_for(lock.acquire(), timeout=max(0.1, deadline.left(2.0)))
    except asyncio.TimeoutError:
        raise ToolError("浏览器正忙（上一个动作还没完），过几秒再试。") from None
    try:
        yield
    finally:
        lock.release()


# ── 浏览器 ──────────────────────────────────────────────────────


async def _cleanup():
    """清理所有浏览器资源。"""
    global _playwright, _context, _page, _cdp, _cdp_page
    _page = None
    _cdp = None
    _cdp_page = None
    if _context is not None:
        try:
            await _context.close()
        except Exception:
            pass
        _context = None
    if _playwright is not None:
        try:
            await _playwright.stop()
        except Exception:
            pass
        _playwright = None


def _sandbox_reason(exc: BaseException) -> str:
    text = str(exc)
    for line in text.splitlines():
        if "sandbox" in line.lower():
            return line.strip()[:200]
    return (text.splitlines() or [""])[0][:200]


def _sandbox_evidence() -> Optional[bool]:
    """Chrome 的网页进程是不是进了自己的用户命名空间（命名空间沙盒开着的标志）。看不出来返回 None。"""
    try:
        procs = {}
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/cmdline", "rb") as fh:
                    cmd = fh.read()
                with open(f"/proc/{name}/status") as fh:
                    ppid = next(l.split()[1] for l in fh if l.startswith("PPid:"))
            except (OSError, StopIteration):
                continue
            procs[name] = (ppid, cmd)
        marker = f"--user-data-dir={PROFILE_DIR}".encode()
        roots = [pid for pid, (_, cmd) in procs.items() if marker in cmd and b"--type=" not in cmd]
        if not roots:
            return None
        root_ns = os.readlink(f"/proc/{roots[0]}/ns/user")
        family, frontier = set(roots), list(roots)
        while frontier:
            parent = frontier.pop()
            for pid, (ppid, _) in procs.items():
                if ppid == parent and pid not in family:
                    family.add(pid)
                    frontier.append(pid)
        for pid in family:
            cmd = procs[pid][1]
            if b"--type=renderer" in cmd or b"--type=zygote" in cmd:
                try:
                    if os.readlink(f"/proc/{pid}/ns/user") != root_ns:
                        return True
                except OSError:
                    return True  # 读不到别人的命名空间，本身就说明被隔开了
        return False
    except Exception:
        return None


async def _launch(pw) -> BrowserContext:
    options = dict(
        user_data_dir=str(PROFILE_DIR),
        headless=HEADLESS,
        args=list(CHROME_ARGS),
        viewport={"width": 1280, "height": 900},
        # 每个请求都走本机的过滤代理；Playwright 会顺手把 127.0.0.1 也强制走代理。
        proxy={"server": f"http://127.0.0.1:{PROXY.port}"},
        service_workers="block",
        accept_downloads=False,
        reduced_motion="reduce",
        timeout=12000,
    )
    if HEADLESS:
        options["channel"] = "chromium"
    mode = CHROME_SANDBOX
    reason = ""
    if mode == "off":
        reason = "CHROME_SANDBOX=off"
    elif SANDBOX_STATE["enabled"] is False and SANDBOX_STATE["reason"] and mode != "on":
        # 这个进程里已经试过开不了，浏览器重启时不再白试一次。
        reason = SANDBOX_STATE["reason"]
    elif os.geteuid() == 0:
        reason = "以 root 身份运行，Chrome 不让在 root 下开沙盒"
        if mode == "on":
            raise RuntimeError(reason)
    else:
        try:
            context = await pw.chromium.launch_persistent_context(chromium_sandbox=True, **options)
            SANDBOX_STATE.update(enabled=True, reason="")
            SANDBOX_STATE["verified"] = _sandbox_evidence()
            return context
        except Exception as exc:
            reason = _sandbox_reason(exc)
            if mode == "on":
                raise
    context = await pw.chromium.launch_persistent_context(chromium_sandbox=False, **options)
    SANDBOX_STATE.update(enabled=False, reason=reason, verified=False)
    print(f"[browser] Chrome 沙盒没开：{reason}", flush=True)
    return context


def _on_navigated(frame) -> None:
    global _nav_serial
    page = _page
    if page is not None and frame == page.main_frame:
        _nav_serial += 1


def _close_popup(popup: Page) -> None:
    STATS["popups_closed"] += 1

    async def close() -> None:
        try:
            await popup.close()
        except Exception:
            pass

    asyncio.ensure_future(close())


def _adopt(page: Page) -> Page:
    global _page, _cdp, _cdp_page
    _page = page
    _cdp = None
    _cdp_page = None
    if not getattr(page, "_hands_wired", False):
        page.on("popup", _close_popup)
        page.on("framenavigated", _on_navigated)
        setattr(page, "_hands_wired", True)
    return page


async def _route(route, request) -> None:
    """页面发出的每个请求先过这里：视频流不发，被挡的网站和写死的内网地址不发。"""
    try:
        url = request.url
        if media.classify(url, request.resource_type):
            STATS["media_blocked"] += 1
            await route.abort("blockedbyclient")
            return
        if url.startswith(("http://", "https://", "ws://", "wss://")):
            host = urlparse(url).hostname or ""
            reason = POLICY.static_reason(host)
            if reason:
                STATS["requests_blocked"] += 1
                BLOCKLOG.add(netguard.normalize_host(host), reason, "route")
                await route.abort("blockedbyclient")
                return
        await route.continue_()
    except Exception:
        pass


_starting: Optional[asyncio.Future] = None


def _clear_foreign_lock() -> None:
    """上一个容器留下的占用锁要清掉，不然 Chrome 以为资料夹还被"另一台电脑"用着，永远起不来。

    Chrome 的锁写着"主机名-进程号"。重新部署会换新容器、换主机名，旧锁却跟着 /data 卷留下来
    （强杀和正常停都会留）。主机名是自己的就不动：同一个容器里 Chrome 自己会判断进程还在不在。
    放在每次启动浏览器前做，不放 start.sh：滚动部署时旧容器可能在新容器起来之后才停。
    """
    lock = PROFILE_DIR / "SingletonLock"
    try:
        owner = os.readlink(lock).rpartition("-")[0]
    except OSError:
        return
    if owner == socket.gethostname():
        return
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        try:
            (PROFILE_DIR / name).unlink()
        except OSError:
            pass
    print("[browser] 清掉了上一个容器留下的资料夹占用锁", flush=True)


async def _start_browser() -> Page:
    global _playwright, _context
    await _cleanup()
    _clear_foreign_lock()
    if PROXY.port is None:
        PROXY.start()
    _playwright = await async_playwright().start()
    _context = await _launch(_playwright)
    await _context.add_init_script(script=media.INIT_SCRIPT)
    await _context.route("**/*", _route)
    pages = _context.pages
    return _adopt(pages[0] if pages else await _context.new_page())


async def ensure_page() -> Page:
    """获取可用页面，自动处理崩溃恢复。"""
    global _starting

    if _page is not None and not _page.is_closed():
        try:
            await asyncio.wait_for(_page.evaluate("1"), 3)
            return _page
        except Exception:
            pass

    if _context is not None:
        try:
            for page in _context.pages:
                if not page.is_closed():
                    await asyncio.wait_for(page.evaluate("1"), 3)
                    return _adopt(page)
            return _adopt(await _context.new_page())
        except Exception:
            pass

    # 启动放在单独的任务里：这次调用超时了，启动也接着做完，下一次调用直接用，
    # 不会因为半路取消而每次都从头再起一遍。
    if _starting is None or _starting.done():
        _starting = asyncio.ensure_future(_start_browser())
    return await asyncio.shield(_starting)


async def page_within(deadline: Deadline) -> Page:
    try:
        return await asyncio.wait_for(ensure_page(), timeout=max(1.0, deadline.left(1.0)))
    except asyncio.TimeoutError:
        raise ToolError("浏览器还在启动，过几秒再试。") from None


async def _cdp_for(page: Page):
    global _cdp, _cdp_page
    if _cdp is None or _cdp_page is not page:
        _cdp = await _context.new_cdp_session(page)
        _cdp_page = page
    return _cdp


async def _stop_loading(page: Page) -> None:
    try:
        session = await _cdp_for(page)
        await asyncio.wait_for(session.send("Page.stopLoading"), 2)
    except Exception:
        pass


async def _title(page: Page) -> str:
    try:
        return (await asyncio.wait_for(page.title(), 2)).strip()[:200]
    except Exception:
        return ""


def _host(url: str) -> str:
    try:
        return netguard.normalize_host(urlparse(url).hostname or "")
    except ValueError:
        return ""


def _explain(exc: BaseException, events, url: str) -> str:
    text = str(exc)
    if events:
        event = events[-1]
        prefix = "" if event.host == _host(url) else "跳转后"
        where = "一个 IP 地址" if netguard.as_ip(event.host) else event.host
        return f"{prefix}要去的{where}被挡：{event.reason}"
    table = [
        ("ERR_BLOCKED_BY_CLIENT", "被浏览器自己挡了（视频文件或者不让去的地址）"),
        ("ERR_NAME_NOT_RESOLVED", "域名解析不了"),
        ("ERR_CONNECTION_REFUSED", "对方拒绝连接"),
        ("ERR_CONNECTION_TIMED_OUT", "连接超时"),
        ("ERR_TUNNEL_CONNECTION_FAILED", "连不上"),
        ("ERR_PROXY_CONNECTION_FAILED", "本机代理没起来"),
        ("ERR_CERT", "网站证书不对"),
        ("ERR_SSL", "加密连接出错"),
        ("ERR_TOO_MANY_REDIRECTS", "跳转次数太多"),
        ("ERR_ABORTED", "加载被中止（可能是下载文件或者被别的跳转打断）"),
        ("ERR_EMPTY_RESPONSE", "对方什么都没回"),
    ]
    for code, meaning in table:
        if code in text:
            return meaning
    # Playwright 的原话会带上整个网址；这句话要进清单，问号后面的部分不能跟进去。
    line = re.sub(r"\s*(\bat\s+)?\b[a-z][a-z0-9+.\-]*://\S*", "", (text.splitlines() or [""])[0], flags=re.I)
    return line[:200] or "出错了"


def _block_summary(events) -> str:
    if not events:
        return ""
    counts = collections.Counter(event.reason.split("（", 1)[0] for event in events)
    detail = "、".join(f"{reason} {n} 个" for reason, n in counts.most_common(4))
    return f"页面里有 {len(events)} 个请求被挡（{detail}）。"


async def _open_page(
    entry: str, trip: ledger_mod.Trip, url: str, *, deadline: Deadline, referer: Optional[str] = None
) -> str:
    """开一个新网页：先占一页的数，再打开；跳转以后的地址再查一遍。"""
    page = await page_within(deadline)  # 浏览器还没起来就不占页数
    try:
        ticket = LEDGER.reserve_page(trip.id, entry, url)
    except ledger_mod.Refused as exc:
        raise ToolError(str(exc)) from None
    counts = (
        f"这一趟第 {ticket.trip_page}/{LIMITS.trip_pages} 页，今天第 {ticket.day_page}/{LIMITS.day_pages} 页"
    )
    mark = BLOCKLOG.mark()
    media_before = STATS["media_blocked"]
    before_url = page.url
    status = ""
    partial = False
    try:
        response = await page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=max(1000, deadline.left(2.5) * 1000),
            referer=referer,
        )
        status = str(response.status) if response is not None else ""
    except PlaywrightTimeoutError:
        partial = True
        await _stop_loading(page)
    except Exception as exc:
        reason = _explain(exc, BLOCKLOG.since(mark), url)
        LEDGER.finish_page(ticket.visit_id, url=url, title="", status="没打开", note=reason)
        raise ToolError(f"没打开：{reason}。（{counts}，没打开也算一次）") from None

    final = page.url
    events = BLOCKLOG.since(mark)
    final_host = _host(final)
    late_reason = None
    if final.startswith(("http://", "https://")):
        late_reason = POLICY.url_reason(final)
        if not late_reason:
            hit = [event for event in events if event.host == final_host]
            if hit:
                late_reason = hit[-1].reason
    if late_reason:
        try:
            await page.goto("about:blank", timeout=3000)
        except Exception:
            pass
        LEDGER.finish_page(ticket.visit_id, url=final, title="", status="被挡", note=f"跳转后被挡：{late_reason}")
        where = "一个 IP 地址" if netguard.as_ip(final_host) else (final_host or "别处")
        raise ToolError(f"被挡：网页把浏览器转到了{where}，{late_reason}。没去，已经退回空白页。（{counts}）")
    if partial and final == before_url:
        LEDGER.finish_page(ticket.visit_id, url=url, title="", status="超时", note="15 秒内没打开")
        raise ToolError(f"打开超时：{TOOL_DEADLINE:g} 秒内没打开，已经停下。（{counts}，没打开也算一次）")

    title = await _title(page)
    blocked_text = _block_summary(events)
    media_count = STATS["media_blocked"] - media_before
    note = "；".join(
        bit
        for bit in (
            "没加载完就停了" if partial else "",
            f"挡了 {len(events)} 个请求" if events else "",
            f"挡了 {media_count} 个视频请求" if media_count else "",
        )
        if bit
    )
    LEDGER.finish_page(ticket.visit_id, url=final, title=title, status=status or "部分", note=note)
    lines = [f"已打开：{title or '（没有标题）'}", f"地址：{final}"]
    if netguard.normalize_host(urlparse(url).hostname or "") != final_host or final.rstrip("/") != url.rstrip("/"):
        lines.append(f"（从 {url} 跳转过来）")
    lines.append(f"状态码：{status or '未知'}" + ("；15 秒内没加载完，已经停下，内容可能不全" if partial else ""))
    lines.append(counts + "。")
    if blocked_text:
        lines.append(blocked_text)
    if media_count:
        lines.append(f"视频、音频请求挡掉了 {media_count} 个（服务器上不放视频，封面、标题、简介、字幕照常）。")
    lines.append("接着用 read_page 读字和链接。")
    return "\n".join(lines)


async def _extract(page: Page, deadline: Deadline, session=None) -> dict:
    session = session or await _cdp_for(page)
    tree = await asyncio.wait_for(session.send("Page.getFrameTree"), 3)
    world = await asyncio.wait_for(
        session.send(
            "Page.createIsolatedWorld",
            {"frameId": tree["frameTree"]["frame"]["id"], "worldName": "hands-reader"},
        ),
        3,
    )
    budget_ms = int(max(1.0, deadline.left(1.5)) * 1000)
    opts = {"maxNodes": 40000, "maxChars": 60000, "maxLinks": 600, "trackWaitMs": min(2000, budget_ms // 3)}
    result = await asyncio.wait_for(
        session.send(
            "Runtime.evaluate",
            {
                "expression": f"({READER_JS})({json.dumps(opts)})",
                "contextId": world["executionContextId"],
                "returnByValue": True,
                "awaitPromise": True,
                "timeout": budget_ms,
            },
        ),
        budget_ms / 1000 + 1,
    )
    if "exceptionDetails" in result:
        detail = result["exceptionDetails"].get("text") or "脚本出错"
        raise ToolError(f"读这一页出错了：{detail}")
    return result.get("result", {}).get("value") or {}


# ── 状态与通用浏览器工具 ──────────────────────────────────────


@mcp.tool()
async def security_status(ctx: Context) -> str:
    """查看浏览器 MCP 当前的安全设置、上限和用量。"""
    return json.dumps(
        {
            "read_only_mode": READ_ONLY_MODE,
            "allowed_domains": list(ALLOWED_DOMAINS),
            "blocked_domains": list(BLOCKED_DOMAINS),
            "blocked_extra_networks": len(BLOCKED_NETWORKS),
            "internal_network": "每个请求都经过本机过滤代理，非公网地址一律不连（含跳转之后）",
            "profile_dir": str(PROFILE_DIR),
            "old_profile_kept": OLD_PROFILE_DIR.exists(),
            "chrome_sandbox": SANDBOX_STATE,
            "user_agent": "Chrome 自己的，不改；navigator.webdriver 不隐藏",
            "video": "不自动播放、视频流不下载、动图只显示第一帧",
            "media_requests_blocked": STATS["media_blocked"],
            "requests_blocked": STATS["requests_blocked"] + PROXY.stats["blocked"],
            "popups_closed": STATS["popups_closed"],
            "xhs_tools_listed": XHS_TOOLS,
            "tool_deadline_seconds": TOOL_DEADLINE,
            "your_entry": entry_of(ctx),
            **({"outing_window_open": _outing is not None} if FREE_OUTING_ENABLED else {}),
            "usage": LEDGER.status(),
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def navigate(ctx: Context, url: str) -> str:
    """打开一个公网网页（知道地址时用）。顺着页面里的链接走，用 read_page 再 open_link。"""
    deadline = Deadline()
    url = (url or "").strip()
    entry, trip = admit(ctx)
    reason = await POLICY.check_url(url, RESOLVER)
    if not reason:
        kind = pagetext.action_kind(url)
        reason = pagetext.action_text(kind) if kind else None
    if reason:
        LEDGER.record_blocked(trip.id, entry, url, reason)
        raise ToolError(f"[已阻止] navigate：{reason}")
    async with browser_turn(deadline):
        return await _open_page(entry, trip, url, deadline=deadline)


@mcp.tool()
async def read_page(ctx: Context, part: int = 1) -> str:
    """
    读当前网页：标题、看得见的正文、页里的链接（带编号，给 open_link 用）。
    正文分段，每段约 3 千 token；part 从 1 开始，part=1 会重新读一遍。隐藏的字不读。
    """
    global _reading, _reading_serial
    deadline = Deadline()
    part = int(part)
    admit(ctx)
    async with browser_turn(deadline):
        page = await page_within(deadline)
        fresh = (
            _reading is not None and _reading_serial == _nav_serial and _reading.url == page.url
        )
        if part > 1 and not fresh:
            raise ToolError("页面已经变了，先用 read_page（part=1）重新读。")
        if part <= 1 or not fresh:
            try:
                raw = await _extract(page, deadline)
            except ToolError:
                raise
            except Exception as exc:
                raise ToolError(f"读这一页出错了：{_explain(exc, [], page.url)}") from None
            _reading = pagetext.build(raw, POLICY)
            _reading_serial = _nav_serial
        total = len(_reading.parts)
        if part < 1 or part > total:
            raise ToolError(f"没有第 {part} 段，这一页一共 {total} 段。")
        return _reading.parts[part - 1]


@mcp.tool()
async def open_link(ctx: Context, number: int) -> str:
    """
    打开 read_page 刚列出来的第 number 个链接。只认刚才那一页给的编号，
    不是通用点击；登录、发帖、付款这类链接没有编号，打不开。
    """
    deadline = Deadline()
    entry, trip = admit(ctx)
    async with browser_turn(deadline):
        page = await page_within(deadline)
        if _reading is None:
            raise ToolError("还没读过这一页：先 read_page，再按编号打开。")
        if _reading_serial != _nav_serial or _reading.url != page.url:
            raise ToolError("页面已经变了，编号对不上：先 read_page 重新读。")
        url = _reading.links.get(int(number))
        if not url:
            raise ToolError(f"这一页没有编号 {number} 的链接（有编号的一共 {len(_reading.links)} 个）。")
        reason = await POLICY.check_url(url, RESOLVER)
        if not reason:
            kind = pagetext.action_kind(url)
            reason = pagetext.action_text(kind) if kind else None
        if reason:
            LEDGER.record_blocked(trip.id, entry, url, reason)
            raise ToolError(f"[已阻止] open_link：{reason}")
        return await _open_page(entry, trip, url, deadline=deadline, referer=_reading.url)


@mcp.tool()
async def screenshot(ctx: Context, quality: int = 60):
    """
    截取当前页面。quality: 1-100，默认 60，扫码建议 90。
    """
    deadline = Deadline()
    quality = max(1, min(int(quality), 100))
    admit(ctx)
    async with browser_turn(deadline):
        try:
            page = await page_within(deadline)
            png_data = await page.screenshot(
                type="png", full_page=False, timeout=max(1000, deadline.left(1.0) * 1000)
            )
            image = PILImage.open(io.BytesIO(png_data))
            if image.width > 1000:
                ratio = 1000 / image.width
                image = image.resize(
                    (1000, int(image.height * ratio)),
                    PILImage.Resampling.LANCZOS,
                )
            buffer = io.BytesIO()
            image.convert("RGB").save(
                buffer,
                format="JPEG",
                quality=quality,
                optimize=True,
            )
            return Image(data=buffer.getvalue(), format="jpeg")
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"[错误] screenshot 失败: {exc}") from None


@mcp.tool()
async def execute_js(ctx: Context, script: str) -> str:
    """在当前页面执行 JavaScript。只读模式下禁用。"""
    if READ_ONLY_MODE:
        raise ToolError(write_blocked("execute_js"))

    deadline = Deadline()
    admit(ctx)
    async with browser_turn(deadline):
        try:
            page = await page_within(deadline)
            result = await asyncio.wait_for(page.evaluate(script), deadline.left(0.5))
            if result is None:
                return "null"
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as exc:
            raise ToolError(f"[错误] execute_js 失败: {exc}") from None


@mcp.tool()
async def click(ctx: Context, selector: str) -> str:
    """点击页面元素。只读模式下禁用。"""
    if READ_ONLY_MODE:
        raise ToolError(write_blocked("click"))

    deadline = Deadline()
    admit(ctx)
    async with browser_turn(deadline):
        try:
            page = await page_within(deadline)
            await page.click(selector, timeout=min(10000, deadline.left(1.0) * 1000))
            await page.wait_for_timeout(500)
            return f"已点击: {selector}"
        except Exception as exc:
            raise ToolError(f"[错误] click 失败: {exc}") from None


@mcp.tool()
async def type_text(ctx: Context, selector: str, text: str, human_like: bool = False) -> str:
    """向输入框写入文字。只读模式下禁用。"""
    if READ_ONLY_MODE:
        raise ToolError(write_blocked("type_text"))

    deadline = Deadline()
    admit(ctx)
    async with browser_turn(deadline):
        try:
            page = await page_within(deadline)
            timeout = min(10000, deadline.left(1.0) * 1000)
            if human_like:
                await page.click(selector, timeout=timeout)
                await page.fill(selector, "")
                await page.keyboard.type(text, delay=40)
            else:
                await page.fill(selector, text, timeout=timeout)
            return f"已输入到 {selector}"
        except Exception as exc:
            raise ToolError(f"[错误] type_text 失败: {exc}") from None


@mcp.tool()
async def scroll(ctx: Context, direction: str = "down", amount: int = 600) -> str:
    """
    向上或向下滚动页面。direction: up/down，amount: 像素数。
    """
    normalized_direction = direction.strip().lower()
    if normalized_direction not in {"up", "down"}:
        raise ToolError("[错误] direction 只能是 up 或 down")

    deadline = Deadline()
    amount = max(1, min(abs(int(amount)), 5000))
    admit(ctx)
    async with browser_turn(deadline):
        try:
            page = await page_within(deadline)
            delta = amount if normalized_direction == "down" else -amount
            await asyncio.wait_for(page.evaluate("(delta) => window.scrollBy(0, delta)", delta), 3)
            await page.wait_for_timeout(400)
            scroll_y = await asyncio.wait_for(page.evaluate("window.scrollY"), 3)
            return (
                f"已滚动 {normalized_direction} {amount}px，"
                f"当前 scrollY: {scroll_y}"
            )
        except Exception as exc:
            raise ToolError(f"[错误] scroll 失败: {exc}") from None


@mcp.tool()
async def wait_for(ctx: Context, selector: str, timeout: int = 10000) -> str:
    """等待页面元素出现（最多等 12 秒）。"""
    deadline = Deadline()
    timeout = max(100, min(int(timeout), 12000))
    admit(ctx)
    async with browser_turn(deadline):
        try:
            page = await page_within(deadline)
            await page.wait_for_selector(selector, timeout=min(timeout, deadline.left(1.0) * 1000))
            return f"元素已出现: {selector}"
        except Exception as exc:
            raise ToolError(f"[错误] wait_for 失败: {exc}") from None


@mcp.tool()
async def get_url(ctx: Context) -> str:
    """查看当前页面 URL。"""
    deadline = Deadline()
    admit(ctx)
    async with browser_turn(deadline):
        try:
            page = await page_within(deadline)
            return page.url
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"[错误] get_url 失败: {exc}") from None


# ── 自由活动的临时窗口（K96）────────────────────────────────────
# 见 hands/outing.py。聊天用的那几样（navigate、read_page……）一点没变；这几样只认自由活动和这一趟的编号。

_outing: Optional[outing_mod.Outing] = None
_outing_start_lock: Optional[asyncio.Lock] = None


def _outing_starter() -> asyncio.Lock:
    global _outing_start_lock
    if _outing_start_lock is None:
        _outing_start_lock = asyncio.Lock()
    return _outing_start_lock


def _free_caller(ctx: Optional[Context]) -> tuple[str, str]:
    entry = entry_of(ctx)
    token = ""
    if ctx is not None:
        try:
            request = ctx.request_context.request
            if request is not None:
                token = outing_mod.token_of(request.headers.get("x-browser-outing"))
        except Exception:
            token = ""
    if entry != outing_mod.FREE_ENTRY or not token:
        raise ToolError("[已阻止] 临时窗口只给自由活动用：要带 X-Browser-Entry: free 和这一趟的 X-Browser-Outing。")
    return entry, token


def _current(token: str) -> outing_mod.Outing:
    outing = _outing
    if outing is None or outing.token != token or outing.released:
        raise ToolError("这一趟的临时窗口已经收好了（或者还没开）：要出门就重新从清单里挑一个站打开。")
    return outing


async def _quietly(awaitable, seconds: float = 5.0) -> None:
    try:
        await asyncio.wait_for(awaitable, seconds)
    except Exception:
        pass


async def _release_outing(outing: outing_mod.Outing) -> None:
    """当场收工：先记"收了"（之后的动作一律不认），再让出这一趟，最后把整个窗口关掉。不等锁。"""
    global _outing
    outing.released = True
    try:
        LEDGER.release(outing.trip_id)
    except Exception:
        # 保留原编号供下一次收尾，窗口仍要关，不能再读页。
        failed = True
    else:
        failed = False
        if _outing is outing:
            _outing = None
    # 关掉以后，还在半路的打开、读页会立刻报错退出，不会再拿着浏览器。
    if outing.context is not None:
        await _quietly(outing.context.close())
    if outing.browser is not None:
        await _quietly(outing.browser.close())
    if outing.pw is not None:
        await _quietly(outing.pw.stop())
    outing.context = outing.browser = outing.pw = outing.page = outing.cdp = None
    if failed:
        raise ToolError("这一趟收尾没写成，浏览器还没让出来。")


async def _launch_outing(pw):
    """不带资料夹的 Chrome：没有登录、没有以前的页面和缓存，和聊天那个浏览器不是一个进程。"""
    options = dict(
        headless=HEADLESS,
        args=list(CHROME_ARGS),
        proxy={"server": f"http://127.0.0.1:{PROXY.port}"},
        timeout=12000,
    )
    if HEADLESS:
        options["channel"] = "chromium"
    mode = CHROME_SANDBOX
    if mode != "off" and os.geteuid() != 0 and not (SANDBOX_STATE["enabled"] is False and mode != "on"):
        try:
            return await pw.chromium.launch(chromium_sandbox=True, **options)
        except Exception:
            if mode == "on":
                raise
    elif mode == "on":
        raise RuntimeError("CHROME_SANDBOX=on，但这里开不了沙盒")
    return await pw.chromium.launch(chromium_sandbox=False, **options)


def _outing_route_handler(outing: outing_mod.Outing):
    async def handle(route, request) -> None:
        try:
            url = request.url
            if media.classify(url, request.resource_type):
                STATS["media_blocked"] += 1
                await route.abort("blockedbyclient")
                return
            frame = request.frame
            try:
                own = frame.page is outing.page
                main_frame = frame is outing.page.main_frame
            except Exception:
                own, main_frame = False, False
            host = urlparse(url).hostname or "" if url.startswith(("http://", "https://")) else ""
            static = POLICY.static_reason(host) if host else None
            reason, used = outing_mod.verdict(
                method=request.method, url=url, navigation=request.is_navigation_request(),
                main_frame=main_frame, own_page=own, expected=outing.expected, static_reason=static,
            )
            if used:
                outing.expected = None
            if reason:
                STATS["requests_blocked"] += 1
                outing.note_block(reason)
                if static:
                    BLOCKLOG.add(netguard.normalize_host(host), reason, "route")
                # 跳转类的按"取消"挡：Chrome 不换成报错页，原来那页留着能读；别的按"被浏览器挡了"。
                await route.abort("aborted" if request.is_navigation_request() else "blockedbyclient")
                return
            await route.continue_()
        except Exception:
            try:
                await route.abort("blockedbyclient")
            except Exception:
                pass

    return handle


async def _close_ws(ws) -> None:
    # 不连服务器：网页那头的 WebSocket 当场关掉，一个字都发不出去。
    try:
        await ws.close()
    except Exception:
        pass


async def _start_outing(entry: str, token: str, deadline: Deadline) -> outing_mod.Outing:
    global _outing
    async with _outing_starter():
        old = _outing
        if old is not None and old.token == token and not old.released:
            return old
        if old is not None:
            await _release_outing(old)
        # 网关重启前没来得及收的那一趟（这个进程里已经没有窗口了）也当场收掉，再开新的一趟。
        LEDGER.release_entry(entry)
        try:
            trip = LEDGER.admit(entry)
        except ledger_mod.Refused as exc:
            raise ToolError(str(exc)) from None
        outing = outing_mod.Outing(token=token, entry=entry, trip_id=trip.id)
        _outing = outing
        try:
            if PROXY.port is None:
                PROXY.start()
            await asyncio.wait_for(_open_window(outing), timeout=max(1.0, deadline.left(4.0)))
        except Exception:
            await _release_outing(outing)
            raise ToolError("浏览器还在启动（临时窗口没起来），过几秒再试。") from None
        if outing.released:
            await _release_outing(outing)
            raise ToolError("这一趟已经收工了，临时窗口关掉了。")
        return outing


async def _open_window(outing: outing_mod.Outing) -> None:
    outing.pw = await async_playwright().start()
    outing.browser = await _launch_outing(outing.pw)
    outing.context = await outing.browser.new_context(
        viewport={"width": 1280, "height": 900},
        service_workers="block",
        accept_downloads=False,
        reduced_motion="reduce",
    )
    await outing.context.add_init_script(script=media.INIT_SCRIPT)
    await outing.context.add_init_script(script=outing_mod.INIT_SCRIPT)
    await outing.context.route("**/*", _outing_route_handler(outing))
    await outing.context.route_web_socket(re.compile(".*"), _close_ws)
    outing.page = await outing.context.new_page()

    def popup(page) -> None:
        if page is not outing.page:
            STATS["popups_closed"] += 1
            asyncio.ensure_future(_quietly(page.close()))

    def moved(frame) -> None:
        if outing.page is not None and frame == outing.page.main_frame and not outing.opening:
            outing.moved = True

    outing.context.on("page", popup)
    outing.page.on("framenavigated", moved)


async def _outing_open(
    outing: outing_mod.Outing, url: str, *, deadline: Deadline, referer: Optional[str] = None
) -> str:
    """在临时窗口里开一页：先占一页的数，只让这一个地址进主框架，跳转以后的地址再查一遍。"""
    page = outing.page
    try:
        ticket = LEDGER.reserve_page(outing.trip_id, outing.entry, url)
    except ledger_mod.Refused as exc:
        await _release_outing(outing)
        raise ToolError(str(exc)) from None
    counts = (
        f"这一趟第 {ticket.trip_page}/{LIMITS.trip_pages} 页，今天第 {ticket.day_page}/{LIMITS.day_pages} 页"
    )
    outing.serial += 1
    outing.opened = False
    outing.moved = False
    outing.reading = None
    outing.cdp = None
    outing.blocked = {}
    outing.expected = url
    outing.opening = True
    mark = BLOCKLOG.mark()
    status = 0
    partial = False
    try:
        response = await page.goto(
            url, wait_until="domcontentloaded", timeout=max(1000, deadline.left(2.5) * 1000), referer=referer
        )
        status = response.status if response is not None else 0
    except PlaywrightTimeoutError:
        partial = True
        await _quietly(page.evaluate("window.stop()"), 2)
    except Exception as exc:
        if outing.released:
            raise ToolError("这一趟已经收工了，临时窗口关掉了。") from None
        reason = _explain(exc, BLOCKLOG.since(mark), url)
        LEDGER.finish_page(ticket.visit_id, url=url, title="", status="没打开", note=reason)
        raise ToolError(f"没打开：{reason}。（{counts}，没打开也算一次）") from None
    finally:
        outing.opening = False
        outing.expected = None
    if outing.released:
        raise ToolError("这一趟已经收工了，临时窗口关掉了。")
    final = page.url
    # 15 秒都没打开（还停在空白页）：是超时，不是"转到了别处"。要先认这个，下面那句会把空白页当成"不是网页地址"。
    if partial and final in ("about:blank", ""):
        LEDGER.finish_page(ticket.visit_id, url=url, title="", status="超时", note="15 秒内没打开")
        raise ToolError(f"打开超时：{TOOL_DEADLINE:g} 秒内没打开，已经停下。（{counts}，没打开也算一次）")
    final_host = _host(final)
    late = None
    if not final.startswith(("http://", "https://")):
        late = "不是网页地址"
    else:
        late = POLICY.url_reason(final) or (
            pagetext.action_text(kind) if (kind := pagetext.action_kind(final)) else None
        ) or ("这是下载文件" if outing_mod.file_kind(final) else None)
        if not late:
            hit = [event for event in BLOCKLOG.since(mark) if event.host == final_host]
            if hit:
                late = hit[-1].reason
    if late:
        await _quietly(page.goto("about:blank", timeout=3000), 4)
        LEDGER.finish_page(ticket.visit_id, url=final, title="", status="被挡", note=f"跳转后被挡：{late}")
        raise ToolError(f"被挡：网页把浏览器转到了别处，{late}。没去，已经退回空白页。（{counts}）")
    title = await _title(page)
    if status >= 400:
        LEDGER.finish_page(ticket.visit_id, url=final, title=title, status=str(status), note="报错页")
        raise ToolError(f"打开了，但这是报错页（状态码 {status}），不算看过。（{counts}）")
    blocked = "；".join(f"{reason} {n} 个" for reason, n in outing.blocked.items())
    LEDGER.finish_page(
        ticket.visit_id, url=final, title=title, status=str(status or "部分"),
        note="；".join(bit for bit in ("没加载完就停了" if partial else "", f"拦了 {blocked}" if blocked else "") if bit),
    )
    outing.opened = True
    # 回 JSON：网页上的字（标题）只在字段值里，网页没法冒充这几行的格式。
    return json.dumps({
        "outing": "opened", "page": outing.serial, "title": title, "url": final,
        "from": url if (final_host != _host(url) or final.rstrip("/") != url.rstrip("/")) else "",
        "status": status, "partial": partial, "counts": counts + "。", "blocked": dict(outing.blocked),
    }, ensure_ascii=False)


async def outing_open(ctx: Context, url: str) -> str:
    """自由活动专用：在这一趟自己的临时窗口里打开一个网页（算一页）。没有临时窗口就先开一个干净的。"""
    deadline = Deadline()
    entry, token = _free_caller(ctx)
    url = (url or "").strip()
    reason = await POLICY.check_url(url, RESOLVER)
    if not reason:
        kind = pagetext.action_kind(url)
        reason = pagetext.action_text(kind) if kind else ("这是下载文件，不去" if outing_mod.file_kind(url) else None)
    if reason:
        LEDGER.record_blocked(None, entry, url, reason)
        raise ToolError(f"[已阻止] outing_open：{reason}")
    outing = await _start_outing(entry, token, deadline)
    try:
        await asyncio.wait_for(outing.lock.acquire(), timeout=max(0.1, deadline.left(2.0)))
    except asyncio.TimeoutError:
        raise ToolError("浏览器正忙（上一个动作还没完），过几秒再试。") from None
    try:
        _current(token)
        return await _outing_open(outing, url, deadline=deadline)
    finally:
        outing.lock.release()


async def outing_read(ctx: Context, part: int = 1) -> str:
    """自由活动专用：读临时窗口里这一页（和 read_page 一样分段，多一行"页：第几页"）。打开成功以前不能读。"""
    deadline = Deadline()
    _, token = _free_caller(ctx)
    outing = _current(token)
    part = int(part)
    try:
        await asyncio.wait_for(outing.lock.acquire(), timeout=max(0.1, deadline.left(2.0)))
    except asyncio.TimeoutError:
        raise ToolError("浏览器正忙（上一个动作还没完），过几秒再试。") from None
    try:
        _current(token)
        if not outing.opened:
            raise ToolError("这个临时窗口还没有打开成功的网页（报错页、没打开的不算）：先打开一页再读。")
        if outing.moved:
            raise ToolError("这一页打开以后自己换了地址，不算这一页了：重新打开再读。")
        try:
            LEDGER.touch(outing.trip_id)
        except ledger_mod.Refused as exc:
            await _release_outing(outing)
            raise ToolError(str(exc)) from None
        fresh = outing.fresh_reading()
        if part > 1 and not fresh:
            raise ToolError("页面已经变了，先 outing_read（part=1）重新读。")
        if part <= 1 or not fresh:
            try:
                if outing.cdp is None:
                    outing.cdp = await outing.context.new_cdp_session(outing.page)
                raw = await _extract(outing.page, deadline, outing.cdp)
            except ToolError:
                raise
            except Exception as exc:
                if outing.released:
                    raise ToolError("这一趟已经收工了，临时窗口关掉了。") from None
                raise ToolError(f"读这一页出错了：{_explain(exc, [], outing.page.url)}") from None
            if outing.released or outing.moved:
                raise ToolError("这一页读到一半变了（或者收工了），不算。")
            outing.reading = pagetext.build(raw, POLICY, outing=True, page_tag=f"页：{outing.serial}")
            outing.reading_serial = outing.serial
        reading = outing.reading
        total = len(reading.parts)
        if part < 1 or part > total:
            raise ToolError(f"没有第 {part} 段，这一页一共 {total} 段。")
        chunk = reading.chunks[part - 1]
        # 回 JSON：正文一行一项，链接单独列，网页的字没法冒充"这一段里的链接"那几行。
        return json.dumps({
            "outing": "read", "page": outing.serial, "title": reading.title, "url": reading.url,
            "part": part, "parts": total, "lines": chunk["lines"],
            "links": [{"n": n, "label": reading.labels.get(n, ""), "url": reading.links[n]} for n in chunk["links"]],
            "skipped": dict(reading.skipped) if part == 1 else {},
            "truncated": bool(reading.truncated and part == total),
        }, ensure_ascii=False)
    finally:
        outing.lock.release()


async def outing_link(ctx: Context, number: int, expect: str = "") -> str:
    """自由活动专用：打开临时窗口里刚读的这一页列出的第 number 个链接（算一页）。
    expect 是网关核过的那个地址，对不上就不开。换页以后旧编号作废。"""
    deadline = Deadline()
    entry, token = _free_caller(ctx)
    outing = _current(token)
    try:
        await asyncio.wait_for(outing.lock.acquire(), timeout=max(0.1, deadline.left(2.0)))
    except asyncio.TimeoutError:
        raise ToolError("浏览器正忙（上一个动作还没完），过几秒再试。") from None
    try:
        _current(token)
        if not outing.opened or not outing.fresh_reading():
            raise ToolError("这一页还没读过（或者已经换页了），编号对不上：先 outing_read 重新读。")
        url = outing.reading.links.get(int(number))
        if not url:
            raise ToolError(f"这一页没有编号 {number} 的链接（有编号的一共 {len(outing.reading.links)} 个）。")
        if expect and not outing_mod.same_address(expect, url):
            raise ToolError("[已阻止] outing_link：编号和网关核过的地址对不上，没开。")
        reason = await POLICY.check_url(url, RESOLVER)
        if not reason:
            kind = pagetext.action_kind(url)
            reason = pagetext.action_text(kind) if kind else ("这是下载文件，不去" if outing_mod.file_kind(url) else None)
        if reason:
            LEDGER.record_blocked(outing.trip_id, entry, url, reason)
            raise ToolError(f"[已阻止] outing_link：{reason}")
        return await _outing_open(outing, url, deadline=deadline, referer=outing.reading.url)
    finally:
        outing.lock.release()


async def outing_end(ctx: Context) -> str:
    """自由活动专用：这一趟当场收工，关掉临时窗口，把浏览器让出来（不等 10 分钟）。收过了再收也没事。"""
    _, token = _free_caller(ctx)
    outing = _outing
    if outing is None or outing.token != token:
        return "这一趟的临时窗口已经收好了。"
    await _release_outing(outing)
    return "收好了：临时窗口关掉了，浏览器让出来了。"


# ── 小红书专用工具（小红书被挡时不列出来）────────────────────────

XHS_FEED_JS = """
(() => {
    const items = document.querySelectorAll('.note-item');
    return Array.from(items).map((item, i) => {
        const links = item.querySelectorAll('a[href*="/explore/"]');
        let url = '';
        for (const a of links) {
            if (a.href.includes('xsec_token')) { url = a.href; break; }
        }
        if (!url) {
            for (const a of links) {
                if (a.href.includes('/explore/')) { url = a.href; break; }
            }
        }
        const title = item.querySelector('.title span')?.textContent?.trim() || '';
        const desc = item.querySelector('.desc')?.textContent?.trim() || '';
        const author = item.querySelector('.author-wrapper .name')?.textContent?.trim() || '';
        const likes = item.querySelector('.like-wrapper .count')?.textContent?.trim() || '';
        return { index: i, title: title || desc, author, likes, url };
    });
})()
"""

XHS_NOTE_JS = """
(() => {
    const title = document.querySelector('#detail-title')?.textContent?.trim() || '';
    const desc = document.querySelector('#detail-desc')?.textContent?.trim() || '';
    const author = document.querySelector('.author-container .username')?.textContent?.trim() || '';
    const date = document.querySelector('.date')?.textContent?.trim() || '';
    const ipLoc = document.querySelector('.ip-container')?.textContent?.trim() || '';
    const likes = document.querySelector('.like-wrapper .count')?.textContent?.trim() || '';
    const collects = document.querySelector('.collect-wrapper .count')?.textContent?.trim() || '';
    const chatCount = document.querySelector('.chat-wrapper .count')?.textContent?.trim() || '';
    const tags = Array.from(document.querySelectorAll('#detail-desc a.tag')).map(
        a => a.textContent?.trim()
    );
    const comments = Array.from(document.querySelectorAll('.parent-comment'))
        .slice(0, __COMMENT_COUNT__)
        .map(c => {
            const item = c.querySelector('.comment-item');
            if (!item) return null;
            const name = item.querySelector('.author-wrapper .name')?.textContent?.trim() || '';
            const tag = item.querySelector('.author-wrapper .tag')?.textContent?.trim() || '';
            const text = item.querySelector('.note-text')?.textContent?.trim() || '';
            const like = item.querySelector('.like')?.textContent?.trim() || '';
            const date = item.querySelector('.info .date span')?.textContent?.trim() || '';
            const location = item.querySelector('.info .location')?.textContent?.trim() || '';
            return { name, tag, text, like, date, location };
        })
        .filter(Boolean);
    return {
        title,
        desc,
        author,
        date,
        ip: ipLoc,
        likes,
        collects,
        comments_count: chatCount,
        tags,
        comments
    };
})()
"""


async def read_xhs_feed(ctx: Context, count: int = 10) -> str:
    """
    读取小红书首页笔记，返回标题、作者、点赞数和链接。
    """
    deadline = Deadline()
    count = max(1, min(int(count), 30))
    entry, trip = admit(ctx)
    async with browser_turn(deadline):
        page = await page_within(deadline)
        current_host = (urlparse(page.url).hostname or "").lower()
        if not hostname_matches(current_host, "xiaohongshu.com"):
            await _open_page(entry, trip, "https://www.xiaohongshu.com/explore", deadline=deadline)
        try:
            try:
                await page.wait_for_selector(".note-item", timeout=min(5000, deadline.left(1.5) * 1000))
            except Exception:
                await page.wait_for_timeout(min(2000, deadline.left(1.0) * 1000))
            result = await page.evaluate(XHS_FEED_JS)
            if result:
                result = result[:count]
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as exc:
            raise ToolError(f"[错误] read_xhs_feed 失败: {exc}") from None


async def read_xhs_note(ctx: Context, url: str, comment_count: int = 10) -> str:
    """
    读取一篇小红书笔记的标题、正文、作者、标签和评论。
    """
    deadline = Deadline()
    url = (url or "").strip()
    if not hostname_matches(_host(url), "xiaohongshu.com"):
        raise ToolError("[已阻止] read_xhs_note：只允许访问 xiaohongshu.com 及其子域名")
    entry, trip = admit(ctx)
    reason = await POLICY.check_url(url, RESOLVER)
    if reason:
        LEDGER.record_blocked(trip.id, entry, url, reason)
        raise ToolError(f"[已阻止] read_xhs_note：{reason}")

    comment_count = max(0, min(int(comment_count), 50))
    async with browser_turn(deadline):
        await _open_page(entry, trip, url, deadline=deadline)
        try:
            page = await page_within(deadline)
            try:
                await page.wait_for_selector("#detail-desc", timeout=min(5000, deadline.left(1.5) * 1000))
            except Exception:
                await page.wait_for_timeout(min(2000, deadline.left(1.0) * 1000))

            script = XHS_NOTE_JS.replace(
                "__COMMENT_COUNT__",
                str(comment_count),
            )
            result = await page.evaluate(script)
            return json.dumps(result, ensure_ascii=False, indent=2)
        except Exception as exc:
            raise ToolError(f"[错误] read_xhs_note 失败: {exc}") from None


async def like_xhs_note(ctx: Context) -> str:
    """给当前小红书笔记点赞。只读模式下禁用。"""
    if READ_ONLY_MODE:
        raise ToolError(write_blocked("like_xhs_note"))

    deadline = Deadline()
    admit(ctx)
    async with browser_turn(deadline):
        try:
            page = await page_within(deadline)
            await page.click(
                ".interact-container .like-wrapper",
                timeout=5000,
            )
            await page.wait_for_timeout(500)
            is_liked = await page.evaluate(
                "document.querySelector('.interact-container .like-wrapper')"
                ".classList.contains('like-active')"
            )
            return "已点赞" if is_liked else "已取消点赞"
        except Exception as exc:
            raise ToolError(f"[错误] like_xhs_note 失败: {exc}") from None


async def comment_xhs_note(ctx: Context, text: str) -> str:
    """在当前小红书笔记下发表评论。只读模式下禁用。"""
    if READ_ONLY_MODE:
        raise ToolError(write_blocked("comment_xhs_note"))

    text = text.strip()
    if not text:
        raise ToolError("[错误] 评论内容不能为空")
    if len(text) > 500:
        raise ToolError("[错误] 评论内容不能超过 500 个字符")

    deadline = Deadline()
    admit(ctx)
    async with browser_turn(deadline):
        try:
            page = await page_within(deadline)
            await page.click("#content-textarea", timeout=5000)
            await page.wait_for_timeout(300)
            await page.keyboard.type(text, delay=40)
            await page.wait_for_timeout(300)
            await page.wait_for_function(
                "!document.querySelector('.btn.submit').classList.contains('gray')",
                timeout=3000,
            )
            await page.click(".btn.submit", timeout=5000)
            await page.wait_for_timeout(1000)
            return "评论已发送"
        except Exception as exc:
            raise ToolError(f"[错误] comment_xhs_note 失败: {exc}") from None


if XHS_TOOLS:
    for _tool in (read_xhs_feed, read_xhs_note, like_xhs_note, comment_xhs_note):
        mcp.tool()(_tool)

if FREE_OUTING_ENABLED:
    for _tool in (outing_open, outing_read, outing_link, outing_end):
        mcp.tool()(_tool)


def run() -> None:
    PROXY.start()
    visits_page.serve(LEDGER.path, LIMITS, port=VISITS_PORT)
    print(
        f"[browser] MCP 在 {BIND_HOST}:{PORT}，清单页在 127.0.0.1:{VISITS_PORT}，"
        f"过滤代理在 127.0.0.1:{PROXY.port}；资料夹 {PROFILE_DIR}",
        flush=True,
    )
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    run()

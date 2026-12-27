"""自由活动的临时窗口（K96）：每趟一个干净的、走完就关的浏览器。

* 只给自由活动用：请求头 ``X-Browser-Entry: free``，外加这一趟自己的 ``X-Browser-Outing``（32 位小写十六进制，
  网关出门前生成、先记在自己的账上再拿来）。别的入口、别的编号都用不了这个窗口。
* 每趟单独起一个不带资料夹的 Chrome（``chromium.launch`` + ``new_context``）：没有登录、没有以前的页面和缓存，
  和聊天用的那个带资料夹的浏览器不是同一个进程，看不到那边开着的页面。收工（``outing_end``）、
  换下一趟、到了上限都会整个关掉。
* 只读：发出去之前就拦——不是 GET/HEAD 的请求（提交表单、sendBeacon、fetch 的 POST……）、
  网页自己发起的跳转（脚本跳转、meta 刷新、表单）、页里的小窗（iframe）、弹出来的新窗口、
  WebSocket、下载文件。只有"我们自己打开的那一个地址"能进主框架。
* 编号只认这一趟、这一页：换页就作废，换一趟整个窗口都没了。

这里只放不用浏览器的部分（判定、编号、地址比较），方便单元测试；浏览器本身在 main.py 里接。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

FREE_ENTRY = "free"
TOKEN = re.compile(r"[0-9a-f]{32}")
READ_ONLY_METHODS = ("GET", "HEAD")

# 点开就是下载、不是网页的地址（按路径最后一段的扩展名认）。
FILE_EXTENSIONS = (
    ".zip", ".rar", ".7z", ".gz", ".tgz", ".bz2", ".xz", ".tar", ".zst",
    ".exe", ".msi", ".dmg", ".pkg", ".apk", ".ipa", ".deb", ".rpm", ".appimage", ".iso", ".img", ".bin", ".jar",
    ".torrent", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods", ".epub", ".mobi",
)

# 每个页面、每个框架加载前在网页自己的世界里先跑：没有 window.open，表单提交不出去。
# 这只是多一道；真正拦的是请求层（不是 GET/HEAD 的、网页自己发起的跳转都不发）。
INIT_SCRIPT = r"""
(() => {
  const noop = function () {};
  try { Object.defineProperty(window, 'open', { value: () => null, configurable: false, writable: false }); } catch (e) {}
  try { HTMLFormElement.prototype.submit = noop; } catch (e) {}
  try { HTMLFormElement.prototype.requestSubmit = noop; } catch (e) {}
  try { window.addEventListener('submit', (e) => { e.preventDefault(); e.stopImmediatePropagation(); }, true); } catch (e) {}
  try { if (navigator.sendBeacon) { navigator.sendBeacon = () => false; } } catch (e) {}
})();
"""


def token_of(value: Optional[str]) -> str:
    value = (value or "").strip()
    return value if TOKEN.fullmatch(value) else ""


def file_kind(url: str) -> Optional[str]:
    """看着是下载文件就返回扩展名。"""
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return None
    last = path.rsplit("/", 1)[-1]
    for ext in FILE_EXTENSIONS:
        if last.endswith(ext):
            return ext
    return None


def same_address(a: str, b: str) -> bool:
    """同一个地址：协议、域名不分大小写，没有路径算 /，井号后面不算。"""
    return _normal(a) == _normal(b) != ""


def _normal(url: str) -> str:
    try:
        parts = urlsplit((url or "").strip())
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return ""
    netloc = parts.hostname.lower() + (f":{port}" if port else "")
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "/", parts.query, ""))


def verdict(
    *,
    method: str,
    url: str,
    navigation: bool,
    main_frame: bool,
    own_page: bool,
    expected: Optional[str],
    static_reason: Optional[str],
) -> tuple[Optional[str], bool]:
    """临时窗口里的一个请求要不要发出去。回（挡的原因，是不是用掉了"我们自己要开的那一个地址"）。

    ``static_reason`` 是 Policy.static_reason 的结果（被挡的网站、写死的内网地址），由调用方先算好。
    """
    if not own_page:
        return "弹出来的新窗口不去", False
    if (method or "").upper() not in READ_ONLY_METHODS:
        return f"只读的窗口不发 {method.upper()} 请求（提交表单、上报这类）", False
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        return "地址格式不对", False
    if scheme not in ("http", "https"):
        return "不是网页地址", False
    if static_reason:
        return static_reason, False
    if navigation:
        if not main_frame:
            return "页里的小窗（iframe）不加载", False
        if expected is None or not same_address(url, expected):
            return "网页自己要跳去别处，不跟", False
        if file_kind(url):
            return "这是下载文件，不去", False
        return None, True
    return None, False


@dataclass
class Outing:
    """一趟自由活动的临时窗口。浏览器对象由 main.py 填。"""

    token: str
    entry: str
    trip_id: int
    started_at: float = field(default_factory=time.time)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    released: bool = False
    # 这个窗口里第几次自己打开网页（每次 outing_open / outing_link 加一）。读出来的东西都标这个号。
    serial: int = 0
    # 当前这一页打开成功、不是报错页，才能读、才能按编号往下点。
    opened: bool = False
    # 打开以后网页自己换了地址（history 改地址这类，请求层拦不到）：这一页就不算了。
    moved: bool = False
    opening: bool = False
    reading: Any = None
    reading_serial: int = -1
    # 下一个主框架请求只认这个地址（我们自己 goto 的那一个），用过就清掉。
    expected: Optional[str] = None
    blocked: dict = field(default_factory=dict)
    pw: Any = None
    browser: Any = None
    context: Any = None
    page: Any = None
    cdp: Any = None

    def fresh_reading(self) -> bool:
        return self.reading is not None and self.reading_serial == self.serial and not self.moved

    def note_block(self, reason: str) -> None:
        key = reason.split("（", 1)[0]
        self.blocked[key] = self.blocked.get(key, 0) + 1

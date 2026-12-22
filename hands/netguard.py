"""浏览器能去哪、不能去哪。

两层：

* ``Policy``：给一个网址或主机，答"能不能去、为什么不能"，不联网也不改状态。
* ``FilterProxy``：只听 127.0.0.1 的小代理。Chrome 的每个请求（网页、图片、脚本、
  跳转之后的下一跳、fetch/XHR、WebSocket）都被强制走它。它自己查域名解析出来的地址，
  不是公网就拒绝，并且只连它查过的那个地址，所以跳转或者 DNS 换地址都进不了服务器内网。

只用标准库。
"""

from __future__ import annotations

import asyncio
import collections
import ipaddress
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence
from urllib.parse import urlsplit

# 这台机器在机房，下面这几家容易风控，也不在这台上登她的号。
# 换到家里那台时用环境变量 BLOCKED_DOMAINS 改写（写了就整个替换这份默认值）。
DEFAULT_BLOCKED_DOMAINS: tuple[str, ...] = (
    # 淘宝、天猫、支付宝
    "taobao.com",
    "tb.cn",
    "tmall.com",
    "tmall.hk",
    "alipay.com",
    "alipay.cn",
    "alipayobjects.com",
    # 美团（大众点评是美团的，同一套账号和风控）
    "meituan.com",
    "meituan.net",
    "dianping.com",
    # 小红书
    "xiaohongshu.com",
    "xhscdn.com",
    "xhslink.com",
)

# 这些后缀只在局域网或本机里有意义。
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp")

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_domains(raw: Optional[str], default: Iterable[str] = ()) -> tuple[str, ...]:
    """逗号分隔的域名表。raw 为 None（没设这个变量）时用默认值。"""
    if raw is None:
        return tuple(default)
    out: list[str] = []
    for part in raw.split(","):
        domain = normalize_host(part)
        if domain and domain not in out:
            out.append(domain)
    return tuple(out)


def parse_networks(raw: Optional[str]) -> tuple[IPNetwork, ...]:
    """逗号分隔的 IP 或网段，比如服务器自己的公网地址。写错直接报错，免得以为挡住了。"""
    nets: list[IPNetwork] = []
    for part in (raw or "").split(","):
        text = part.strip()
        if text:
            nets.append(ipaddress.ip_network(text, strict=False))
    return tuple(nets)


def normalize_host(host: Optional[str]) -> str:
    value = (host or "").strip().lower().rstrip(".")
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    return value


def host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def as_ip(host: str) -> Optional[IPAddress]:
    try:
        return ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return None


def ip_block_reason(
    address: IPAddress | str, extra_networks: Sequence[IPNetwork] = ()
) -> Optional[str]:
    """不是公网地址就返回原因（不带具体地址，免得把内网地址写进回答和日志）。"""
    if isinstance(address, str):
        parsed = as_ip(address)
        if parsed is None:
            return "看不懂的地址"
        address = parsed

    candidates: list[IPAddress] = [address]
    if address.version == 6:
        if address in _NAT64_LOCAL:
            return "内网地址"
        if address.ipv4_mapped is not None:
            candidates.append(address.ipv4_mapped)
        if address.sixtofour is not None:
            candidates.append(address.sixtofour)
        if address.teredo is not None:
            candidates.extend(address.teredo)
        if address in _NAT64:
            candidates.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))

    for ip in candidates:
        for net in extra_networks:
            if ip.version == net.version and ip in net:
                return "服务器自己的地址"
        if ip.is_loopback or ip.is_unspecified:
            return "本机地址"
        if ip.is_link_local:
            return "内网地址（链路本地，含云主机元数据）"
        if ip.is_multicast:
            return "组播地址"
        if ip.is_private or ip.is_reserved or not ip.is_global:
            return "内网或保留地址"
    return None


@dataclass
class Verdict:
    ok: bool
    reason: str = ""
    addrs: tuple[tuple[str, int], ...] = ()


class Resolver:
    """系统解析。测试里换成把假域名指到本机假网站的版本。"""

    timeout = 8.0

    async def resolve(self, host: str, port: int) -> list[tuple[str, int]]:
        loop = asyncio.get_running_loop()
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), self.timeout
        )
        seen: list[tuple[str, int]] = []
        for _family, _type, _proto, _canon, sockaddr in infos:
            item = (str(sockaddr[0]).split("%", 1)[0], port)
            if item not in seen:
                seen.append(item)
        # 先连 IPv4：容器里多半没有 IPv6，免得每次白等一轮超时。
        seen.sort(key=lambda a: ":" in a[0])
        return seen

    def trusted(self, host: str) -> bool:
        """测试用的假网站返回 True；正式运行永远是 False。"""
        return False


class Policy:
    def __init__(
        self,
        blocked_domains: Sequence[str] = DEFAULT_BLOCKED_DOMAINS,
        allowed_domains: Sequence[str] = (),
        blocked_networks: Sequence[IPNetwork] = (),
    ) -> None:
        self.blocked_domains = tuple(normalize_host(d) for d in blocked_domains if d)
        self.allowed_domains = tuple(normalize_host(d) for d in allowed_domains if d)
        self.blocked_networks = tuple(blocked_networks)

    # ── 不联网的判断 ──

    def blocked_domain(self, host: str) -> Optional[str]:
        host = normalize_host(host)
        for domain in self.blocked_domains:
            if host_matches(host, domain):
                return f"{domain} 在这台上不去"
        return None

    def outside_allowlist(self, host: str) -> Optional[str]:
        host = normalize_host(host)
        if self.allowed_domains and not any(
            host_matches(host, d) for d in self.allowed_domains
        ):
            return f"{host} 不在 ALLOWED_DOMAINS 里"
        return None

    def static_reason(self, host: str) -> Optional[str]:
        """不用解析就能判断的：被挡的网站、IP 直写的内网地址、本机或局域网的名字。"""
        host = normalize_host(host)
        if not host:
            return "没有域名"
        reason = self.blocked_domain(host)
        if reason:
            return reason
        ip = as_ip(host)
        if ip is not None:
            return ip_block_reason(ip, self.blocked_networks)
        if host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
            return "本机或局域网的名字"
        if "." not in host:
            # 没有点的名字（比如容器名）只会被解析到服务器内网。
            return "内网的名字"
        return None

    def url_reason(self, url: str, *, top_level: bool = True) -> Optional[str]:
        """打开一个网页之前的检查。top_level=True 时也看 ALLOWED_DOMAINS。"""
        try:
            parts = urlsplit(url)
            _ = parts.port  # 端口写错会在这里抛错
        except ValueError:
            return "地址格式不对"
        if parts.scheme not in ("http", "https"):
            return "只开 http 或 https 的网页"
        if parts.username or parts.password:
            return "地址里不能带用户名或密码"
        host = normalize_host(parts.hostname)
        if not host:
            return "地址里没有域名"
        reason = self.static_reason(host)
        if reason:
            return reason
        if top_level:
            return self.outside_allowlist(host)
        return None

    # ── 要解析的判断 ──

    async def check_connect(self, host: str, port: int, resolver: Resolver) -> Verdict:
        host = normalize_host(host)
        reason = self.blocked_domain(host)
        if reason:
            return Verdict(False, reason)
        ip = as_ip(host)
        if ip is not None:
            reason = ip_block_reason(ip, self.blocked_networks)
            return Verdict(reason is None, reason or "", ((str(ip), port),))
        if resolver.trusted(host):
            addrs = await resolver.resolve(host, port)
            return Verdict(bool(addrs), "" if addrs else "解析不到", tuple(addrs))
        reason = self.static_reason(host)
        if reason:
            return Verdict(False, reason)
        try:
            addrs = await resolver.resolve(host, port)
        except Exception:
            return Verdict(False, f"解析不了 {host}")
        if not addrs:
            return Verdict(False, f"解析不了 {host}")
        # 有一个地址不对就整个不去：DNS 混着给内网地址，本身就是在试探。
        for addr, _port in addrs:
            reason = ip_block_reason(addr, self.blocked_networks)
            if reason:
                return Verdict(False, f"{host} 指向{reason}")
        return Verdict(True, "", tuple(addrs))

    async def check_url(self, url: str, resolver: Resolver) -> Optional[str]:
        reason = self.url_reason(url)
        if reason:
            return reason
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        verdict = await self.check_connect(parts.hostname or "", port, resolver)
        return None if verdict.ok else verdict.reason


@dataclass
class BlockEvent:
    seq: int
    at: float
    host: str
    reason: str
    where: str


@dataclass
class BlockLog:
    """最近被挡的请求，给工具回答"为什么打不开"用。线程安全。"""

    size: int = 300
    _items: collections.deque = field(default_factory=collections.deque)
    _seq: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, host: str, reason: str, where: str) -> None:
        with self._lock:
            self._seq += 1
            self._items.append(BlockEvent(self._seq, time.time(), host, reason, where))
            while len(self._items) > self.size:
                self._items.popleft()

    def mark(self) -> int:
        with self._lock:
            return self._seq

    def since(self, mark: int) -> list[BlockEvent]:
        with self._lock:
            return [item for item in self._items if item.seq > mark]


_HOP_BY_HOP = {
    "connection",
    "proxy-connection",
    "keep-alive",
    "proxy-authorization",
    "proxy-authenticate",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
}


def split_hostport(target: str, default_port: int) -> tuple[str, int]:
    target = target.strip()
    if target.startswith("["):
        end = target.find("]")
        if end < 0:
            raise ValueError("bad host")
        host = target[1:end]
        rest = target[end + 1 :]
        port = int(rest[1:]) if rest.startswith(":") else default_port
    elif target.count(":") == 1:
        host, port_text = target.rsplit(":", 1)
        port = int(port_text)
    else:
        host, port = target, default_port
    if not (0 < port < 65536):
        raise ValueError("bad port")
    return host, port


class FilterProxy:
    """Chrome 唯一的出口。只听 127.0.0.1，在自己的线程和事件循环里跑。"""

    def __init__(
        self,
        policy: Policy,
        resolver: Optional[Resolver] = None,
        log: Optional[BlockLog] = None,
        *,
        connect_timeout: float = 8.0,
        idle_timeout: float = 120.0,
        max_clients: int = 200,
    ) -> None:
        self.policy = policy
        self.resolver = resolver or Resolver()
        self.log = log or BlockLog()
        self.connect_timeout = connect_timeout
        self.idle_timeout = idle_timeout
        self.max_clients = max_clients
        self.port: Optional[int] = None
        self.stats = collections.Counter()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._active = 0

    # ── 启动 ──

    def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        ready = threading.Event()
        failure: list[BaseException] = []

        def run() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                server = loop.run_until_complete(
                    asyncio.start_server(self._handle, host, port, limit=1 << 16)
                )
                self.port = server.sockets[0].getsockname()[1]
            except BaseException as exc:  # noqa: BLE001 - 交给启动方
                failure.append(exc)
                ready.set()
                return
            ready.set()
            loop.run_forever()

        self._thread = threading.Thread(target=run, name="hands-proxy", daemon=True)
        self._thread.start()
        if not ready.wait(10):
            raise RuntimeError("代理没起来")
        if failure:
            raise failure[0]
        assert self.port is not None
        return self.port

    # ── 处理一个连接 ──

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._active >= self.max_clients:
            await self._reply(writer, 503, "代理忙")
            return
        self._active += 1
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ConnectionError):
                return
            try:
                text = head.decode("latin-1")
                request_line, *header_lines = text.split("\r\n")
                method, target, _version = request_line.split(" ", 2)
                headers = []
                for line in header_lines:
                    if not line:
                        continue
                    name, value = line.split(":", 1)
                    headers.append((name.strip(), value.strip()))
            except ValueError:
                await self._reply(writer, 400, "请求格式不对")
                return
            if method.upper() == "CONNECT":
                await self._tunnel(target, reader, writer)
            else:
                await self._forward(method, target, headers, reader, writer)
        except Exception:  # noqa: BLE001 - 一个坏连接不能拖垮代理
            self.stats["errors"] += 1
        finally:
            self._active -= 1
            await self._close(writer)

    async def _tunnel(self, target: str, reader, writer) -> None:
        try:
            host, port = split_hostport(target, 443)
        except ValueError:
            await self._reply(writer, 400, "地址格式不对")
            return
        verdict = await self.policy.check_connect(host, port, self.resolver)
        if not verdict.ok:
            self._blocked(host, verdict.reason)
            await self._reply(writer, 403, f"被挡：{verdict.reason}")
            return
        upstream = await self._open(verdict.addrs)
        if upstream is None:
            await self._reply(writer, 502, "连不上")
            return
        up_reader, up_writer = upstream
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        self.stats["tunnels"] += 1
        await self._pipe(reader, writer, up_reader, up_writer)

    async def _forward(self, method: str, target: str, headers, reader, writer) -> None:
        parts = urlsplit(target)
        if parts.scheme != "http" or not parts.hostname:
            await self._reply(writer, 400, "只转发 http 的绝对地址")
            return
        try:
            port = parts.port or 80
        except ValueError:
            await self._reply(writer, 400, "端口不对")
            return
        host = parts.hostname
        verdict = await self.policy.check_connect(host, port, self.resolver)
        if not verdict.ok:
            self._blocked(host, verdict.reason)
            await self._reply(writer, 403, f"被挡：{verdict.reason}")
            return

        lowered = {name.lower(): value for name, value in headers}
        if "transfer-encoding" in lowered:
            await self._reply(writer, 501, "不转发分块上传")
            return
        try:
            body_length = int(lowered.get("content-length", "0") or "0")
        except ValueError:
            await self._reply(writer, 400, "Content-Length 不对")
            return
        listed = {
            token.strip().lower()
            for token in lowered.get("connection", "").split(",")
            if token.strip()
        }

        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        host_header = parts.netloc.rsplit("@", 1)[-1]
        out = [f"{method} {path} HTTP/1.1", f"Host: {host_header}"]
        for name, value in headers:
            lname = name.lower()
            if lname in _HOP_BY_HOP or lname in listed:
                continue
            out.append(f"{name}: {value}")
        out.append("Connection: close")
        payload = ("\r\n".join(out) + "\r\n\r\n").encode("latin-1")

        upstream = await self._open(verdict.addrs)
        if upstream is None:
            await self._reply(writer, 502, "连不上")
            return
        up_reader, up_writer = upstream
        self.stats["http"] += 1
        try:
            up_writer.write(payload)
            remaining = body_length
            while remaining > 0:
                chunk = await asyncio.wait_for(reader.read(min(65536, remaining)), self.idle_timeout)
                if not chunk:
                    break
                up_writer.write(chunk)
                remaining -= len(chunk)
            await up_writer.drain()
            # 一个连接只转一个请求：后面就算 Chrome 复用这个连接发别的网站，也不会被读到。
            while True:
                chunk = await asyncio.wait_for(up_reader.read(65536), self.idle_timeout)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        except (asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            await self._close(up_writer)

    # ── 小工具 ──

    def _blocked(self, host: str, reason: str) -> None:
        self.stats["blocked"] += 1
        self.log.add(normalize_host(host), reason, "proxy")

    async def _open(self, addrs: Sequence[tuple[str, int]]):
        for addr, port in addrs:
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(addr, port), self.connect_timeout
                )
            except (OSError, asyncio.TimeoutError):
                continue
        return None

    async def _pipe(self, client_reader, client_writer, up_reader, up_writer) -> None:
        async def copy(src, dst) -> None:
            try:
                while True:
                    chunk = await asyncio.wait_for(src.read(65536), self.idle_timeout)
                    if not chunk:
                        break
                    dst.write(chunk)
                    await dst.drain()
            except (asyncio.TimeoutError, ConnectionError, OSError):
                pass

        tasks = [
            asyncio.ensure_future(copy(client_reader, up_writer)),
            asyncio.ensure_future(copy(up_reader, client_writer)),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._close(up_writer)

    async def _reply(self, writer, status: int, text: str) -> None:
        reasons = {400: "Bad Request", 403: "Forbidden", 501: "Not Implemented", 502: "Bad Gateway", 503: "Service Unavailable"}
        body = text.encode("utf-8")
        head = (
            f"HTTP/1.1 {status} {reasons.get(status, 'Error')}\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("latin-1")
        try:
            writer.write(head + body)
            await writer.drain()
        except (ConnectionError, OSError):
            pass

    @staticmethod
    async def _close(writer) -> None:
        try:
            if not writer.is_closing():
                writer.close()
            await asyncio.wait_for(writer.wait_closed(), 2)
        except Exception:  # noqa: BLE001
            pass

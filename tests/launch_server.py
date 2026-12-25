"""本地测试用的启动器：在没有官方 mcp 库的沙盒里跑真的 main.py。

* tests/stub_mcp 顶替 mcp 库（见那里的说明）。
* 把假网站的域名指到本机端口（HANDS_TEST_HOSTS，算"公网"），
  另外几个名字指到本机但不算公网（HANDS_TEST_UNTRUSTED，应当被挡）。
  这只改测试进程里的解析器，正式的 main.py 不认这两个变量。
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "stub_mcp"))
sys.path.insert(0, os.path.dirname(HERE))

from hands import netguard  # noqa: E402


class TestResolver(netguard.Resolver):
    def __init__(self, trusted: dict, untrusted: dict) -> None:
        self._trusted = {netguard.normalize_host(k): tuple(v) for k, v in trusted.items()}
        self._untrusted = {netguard.normalize_host(k): v for k, v in untrusted.items()}

    async def resolve(self, host, port):
        host = netguard.normalize_host(host)
        if host in self._trusted:
            ip, mapped = self._trusted[host]
            return [(ip, int(mapped))]
        if host in self._untrusted:
            return [(self._untrusted[host], port)]
        return await super().resolve(host, port)

    def trusted(self, host):
        return netguard.normalize_host(host) in self._trusted


def use_headless_shell() -> None:
    """HANDS_TEST_SHELL=1：完整版 Chrome 在有的沙盒里一启动就崩（K96 那台：系统隔离下 crashpad 起不来），
    这时改用同一版本 Chrome for Testing 自带的 headless shell。只去掉 channel，别的参数原样。"""
    from playwright.async_api import BrowserType

    for name in ("launch", "launch_persistent_context"):
        real = getattr(BrowserType, name)

        async def patched(self, *args, _real=real, **kwargs):
            kwargs.pop("channel", None)
            return await _real(self, *args, **kwargs)

        setattr(BrowserType, name, patched)


def main() -> None:
    if os.environ.get("HANDS_TEST_SHELL") == "1":
        use_headless_shell()
    import main as app

    resolver = TestResolver(
        json.loads(os.environ.get("HANDS_TEST_HOSTS", "{}")),
        json.loads(os.environ.get("HANDS_TEST_UNTRUSTED", "{}")),
    )
    app.RESOLVER = resolver
    app.PROXY.resolver = resolver
    app.run()


if __name__ == "__main__":
    main()

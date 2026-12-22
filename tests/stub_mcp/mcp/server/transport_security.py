"""本地替身：只为让 main.py 在没有官方 mcp 库的沙盒里能 import。见 tests/README.md。"""


class TransportSecuritySettings:
    def __init__(self, enable_dns_rebinding_protection=True, allowed_hosts=None, allowed_origins=None):
        self.enable_dns_rebinding_protection = enable_dns_rebinding_protection
        self.allowed_hosts = allowed_hosts or []
        self.allowed_origins = allowed_origins or []

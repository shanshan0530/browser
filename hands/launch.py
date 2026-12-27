"""用没有权限的用户、干净的环境变量启动 main.py。

start.sh 以 root 跑（要起 nginx、写口令文件），浏览器这一路不需要 root：
* Chrome 只有不在 root 下才能开沙盒；
* 就算网页把浏览器打穿了，这个用户也读不到口令文件和旧资料夹；
* 环境变量只带下面列的几项，MCP_TOKEN、VNC_PASSWORD 这些不会进浏览器进程。
"""

from __future__ import annotations

import os
import pwd
import sys

KEEP = (
    "PATH",
    "LD_LIBRARY_PATH",
    "LANG",
    "LC_ALL",
    "TZ",
    "DISPLAY",
    "TMPDIR",
    "PLAYWRIGHT_BROWSERS_PATH",
    "PYTHONUNBUFFERED",
    "PYTHONDONTWRITEBYTECODE",
    "DATA_DIR",
    "PROFILE_DIR",
    "PORT",
    "MCP_BIND_HOST",
    "VISITS_PORT",
    "READ_ONLY_MODE",
    "ALLOWED_DOMAINS",
    "BLOCKED_DOMAINS",
    "BLOCKED_NETWORKS",
    "CHROME_SANDBOX",
    "TRIP_MAX_PAGES",
    "TRIP_MAX_MINUTES",
    "TRIP_IDLE_MINUTES",
    "DAY_MAX_PAGES",
    "HANDS_TIMEZONE",
    "TOOL_DEADLINE_SECONDS",
    "FREE_OUTING_ENABLED",
)
NEVER = ("MCP_TOKEN", "VNC_PASSWORD", "VNC_USERNAME")


def clean_env(source: dict, home: str, user: str) -> dict:
    env = {name: source[name] for name in KEEP if name in source}
    env.update(HOME=home, USER=user, LOGNAME=user)
    for name in NEVER:
        env.pop(name, None)
    return env


def main() -> None:
    name = os.environ.get("BROWSER_USER", "browser")
    entry = pwd.getpwnam(name)
    data_dir = os.environ.get("DATA_DIR", "/data")
    home = os.path.join(data_dir, "browser-home")
    env = clean_env(dict(os.environ), home, name)
    if os.geteuid() == 0:
        os.setgroups([])
        os.setgid(entry.pw_gid)
        os.setuid(entry.pw_uid)
    if os.getuid() == 0 or os.geteuid() == 0:
        sys.exit("[startup error] could not drop root for the browser")
    app = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    os.chdir(app)
    os.execve(sys.executable, [sys.executable, os.path.join(app, "main.py")], env)


if __name__ == "__main__":
    main()

"""换版以后在容器里跑一下：python -m hands.selfcheck

只打印：浏览器这几个进程是哪个用户、MCP 进程里有没有口令类的环境变量（只看名字）、哪些端口在听哪个地址。
不打印任何值。都对就退出码 0。
"""

from __future__ import annotations

import os
import pwd
import sys

from .launch import NEVER

PUBLIC_OK = {8080}


def _procs():
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
            uid = os.stat(f"/proc/{pid}").st_uid
        except OSError:
            continue
        yield int(pid), uid, cmd


def _user(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _listening():
    out = []
    for table, size in (("/proc/net/tcp", 8), ("/proc/net/tcp6", 32)):
        try:
            rows = open(table).read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            if cols[3] != "0A":
                continue
            addr, port = cols[1].split(":")
            port = int(port, 16)
            loopback = addr in ("0100007F", "00000000000000000000000001000000") or addr.endswith("0100007F")
            anyaddr = set(addr) == {"0"}
            out.append((port, "127.0.0.1" if loopback else ("0.0.0.0/::" if anyaddr else "其他地址")))
    return sorted(set(out))


def main() -> int:
    ok = True
    print("== 进程和用户 ==")
    mains = []
    seen = set()
    for pid, uid, cmd in _procs():
        # launch_server.py 是本地测试的启动器，线上看到的是 main.py。
        is_mcp = any(name in cmd for name in ("main.py", "hands.launch", "launch_server.py"))
        if is_mcp or "/chrome" in cmd:
            kind = "MCP" if is_mcp else ("Chrome 主进程" if "--type=" not in cmd else "Chrome 子进程")
            key = (kind, _user(uid))
            if key not in seen:
                print(f"{kind}: {key[1]}")
                seen.add(key)
            if uid == 0:
                ok = False
            if is_mcp and "hands.launch" not in cmd:
                mains.append(pid)
    if not mains:
        print("没找到 main.py 进程")
        ok = False
    print("== MCP 进程的环境变量（只看名字）==")
    for pid in mains:
        try:
            names = [item.split(b"=", 1)[0].decode() for item in open(f"/proc/{pid}/environ", "rb").read().split(b"\0") if item]
        except OSError as exc:
            print(f"读不到：{exc}")
            continue
        bad = [n for n in names if n in NEVER]
        print("带了口令类变量：" + "、".join(bad) if bad else "没有 MCP_TOKEN、VNC_PASSWORD、VNC_USERNAME")
        ok = ok and not bad
    print("== 在听的端口 ==")
    for port, where in _listening():
        flag = ""
        if where != "127.0.0.1" and port not in PUBLIC_OK:
            flag = "  <- 不该对外"
            ok = False
        print(f"{port}: {where}{flag}")
    print("== 结论：" + ("都对" if ok else "有不对的，见上面") + " ==")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

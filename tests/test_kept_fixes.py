"""K112：线上 claude/browser-hands-fix@9dbcdbd0 复核时修好的三处，以前没有测试守着，合别的分支时容易丢。

* 换新容器以后资料夹里留着别的主机名的占用锁：每次启动浏览器前清掉（`_clear_foreign_lock`）。
* 没见过的报错不把完整网址（问号后面那段）写进清单备注（`_explain`）。
* nginx 的 `map_hash_bucket_size 128`：42 位以上的 MCP_TOKEN 也能起来。

别的修过的（自检把 127.0.0.11 算本机、一天按洛杉矶算、口令不进浏览器进程、画面和清单要口令）
test_units.py 和 e2e_hands.py 的 E 组本来就守着。

main.py 要在单独的进程里导入：它一导入就按 DATA_DIR 建目录、开账本。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _in_main(tmp_path, code: str) -> dict:
    """在一个新进程里导入 main.py（DATA_DIR 指到临时目录），跑一段代码，拿回它打印的 JSON。"""
    env = {k: v for k, v in os.environ.items() if k not in ("PROFILE_DIR", "FREE_OUTING_ENABLED")}
    env["DATA_DIR"] = str(tmp_path / "data")
    run = subprocess.run(
        [sys.executable, "-c", "import json, os, socket, sys\nsys.path.insert(0, os.getcwd())\nimport main\n" + code],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=60,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_a_lock_left_by_another_container_is_cleared(tmp_path):
    got = _in_main(tmp_path, """
p = main.PROFILE_DIR
os.symlink("old-container-4b1f-1234", p / "SingletonLock")
(p / "SingletonCookie").write_text("x")
(p / "SingletonSocket").write_text("x")
main._clear_foreign_lock()
gone = sorted(n for n in ("SingletonLock", "SingletonCookie", "SingletonSocket") if not os.path.lexists(p / n))
os.symlink(socket.gethostname() + "-99", p / "SingletonLock")
main._clear_foreign_lock()
print(json.dumps({"gone": gone, "own_kept": os.path.lexists(p / "SingletonLock")}))
""")
    assert got == {"gone": ["SingletonCookie", "SingletonLock", "SingletonSocket"], "own_kept": True}


def test_an_unknown_error_does_not_carry_the_address(tmp_path):
    got = _in_main(tmp_path, """
exc = Exception("Page.goto: net::ERR_SOMETHING_NEW at https://museum.example/hall?visitor=K112SECRET#x\\nCall log: ...")
print(json.dumps({"note": main._explain(exc, [], "https://museum.example/hall")}))
""")
    assert "K112SECRET" not in got["note"] and "museum.example" not in got["note"], got
    assert "ERR_SOMETHING_NEW" in got["note"], got


def _nginx() -> str:
    path = os.environ.get("K66_NGINX") or shutil.which("nginx") or ""
    return path if path and os.access(path, os.X_OK) else ""


@pytest.mark.skipif(not _nginx(), reason="没有 nginx（K66_NGINX 或 PATH 里）")
@pytest.mark.parametrize("length", [32, 42, 100])
def test_long_mcp_token_still_starts_nginx(tmp_path, length):
    token = ("K112tok" * 20)[:length]  # 只用 start.sh 允许的字
    conf = open(os.path.join(REPO, "nginx.conf"), encoding="utf-8").read().replace("${MCP_TOKEN}", token)
    conf = conf.replace("/data/.htpasswd", str(tmp_path / "htpasswd"))
    (tmp_path / "htpasswd").write_text("shanshan:x\n")
    (tmp_path / "logs").mkdir()
    (tmp_path / "browser.conf").write_text(conf, encoding="utf-8")
    # 以 root 跑 nginx -t 时，它要把临时目录交给 worker 的用户；测试里就让 worker 也是 root（只做 -t，不起服务）。
    user = "user root; " if os.geteuid() == 0 else ""
    (tmp_path / "nginx.conf").write_text(
        f"{user}pid {tmp_path}/nginx.pid; error_log {tmp_path}/logs/error.log; events {{}}\n"
        f"http {{ access_log off; include {tmp_path}/browser.conf; }}\n"
    )
    run = subprocess.run([_nginx(), "-p", str(tmp_path), "-c", str(tmp_path / "nginx.conf"), "-t"],
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr

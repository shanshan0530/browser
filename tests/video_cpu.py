"""开一个带视频的本地假页面，量两分钟 CPU 和视频流请求数。

新版：真的 main.py（经 launch_server.py），navigate 打开页面。
旧版：照 fef683b 的 ensure_page 原样启动 Chrome（同样的参数、伪装 UA、隐藏 webdriver），
      只多两条：--host-resolver-rules 把 video.test 指到本机假网站，--no-proxy-server 不走沙盒自己的出网代理
      （旧版没有过滤代理和解析器）。
两边都在本机沙盒里用 headless（沙盒没有 Xvfb）。

用法：python tests/video_cpu.py <输出目录> [秒数，默认 120]
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import e2e_hands  # noqa: E402
import fake_sites  # noqa: E402

TICK = os.sysconf("SC_CLK_TCK")
VIDEO_URL = "http://video.test/watch/1"

OLD_LAUNCH = r'''
import asyncio, sys
from playwright.async_api import async_playwright
async def main(profile, seconds):
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            user_data_dir=profile, headless=True, channel="chromium",
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
                  "--disable-blink-features=AutomationControlled", "--disable-crash-reporter", "--no-first-run",
                  "--disable-default-apps", "--host-resolver-rules=MAP video.test 127.0.0.1:%d",
                  "--no-proxy-server"],
            viewport={"width": 1280, "height": 900},
            user_agent=("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0.0.0 Safari/537.36"),
        )
        await ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', { get: () => undefined });")
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        resp = await page.goto(sys.argv[3], wait_until="domcontentloaded", timeout=30000)
        print("OLD_OPENED", resp.status if resp else None, flush=True)
        await asyncio.sleep(seconds)
        await ctx.close()
asyncio.run(main(sys.argv[1], float(sys.argv[2])))
''' % fake_sites.PORTS["video.test"]


def tree_cpu(root_pid: int) -> tuple[float, int]:
    """root 进程和它所有子孙的 CPU 秒数（用户态+内核态）、进程数。"""
    stats = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat") as fh:
                raw = fh.read()
        except OSError:
            continue
        rest = raw.rsplit(")", 1)[1].split()
        ppid, utime, stime = int(rest[1]), int(rest[11]), int(rest[12])
        stats[int(name)] = (ppid, utime + stime)
    family, frontier = {root_pid}, [root_pid]
    while frontier:
        parent = frontier.pop()
        for pid, (ppid, _) in stats.items():
            if ppid == parent and pid not in family:
                family.add(pid)
                frontier.append(pid)
    return sum(stats[p][1] for p in family if p in stats) / TICK, len(family)


def measure(root_pid: int, seconds: float, step: float = 10.0) -> dict:
    start_cpu, _ = tree_cpu(root_pid)
    t0 = time.time()
    samples = []
    last_cpu, last_t = start_cpu, t0
    while time.time() - t0 < seconds:
        time.sleep(min(step, seconds - (time.time() - t0)))
        cpu, procs = tree_cpu(root_pid)
        now = time.time()
        samples.append({"t": round(now - t0, 1), "cores": round((cpu - last_cpu) / (now - last_t), 3), "procs": procs})
        last_cpu, last_t = cpu, now
    end_cpu, _ = tree_cpu(root_pid)
    elapsed = time.time() - t0
    return {"seconds": round(elapsed, 1), "cpu_seconds": round(end_cpu - start_cpu, 2),
            "avg_cores": round((end_cpu - start_cpu) / elapsed, 3),
            "max_window_cores": max(s["cores"] for s in samples), "samples": samples}


def video_hits() -> dict:
    hits = fake_sites.hits("video.test")
    def count(prefix):
        return sum(1 for h in hits if h["path"].startswith(prefix))
    return {"video_stream_requests": count("/media/") + count("/hls/"), "media": count("/media/"),
            "hls": count("/hls/"), "cover": count("/cover.jpg"), "subtitles": count("/subs/"),
            "gif": count("/anim.gif"), "page": count("/watch/")}


def run_new(out_dir: str, seconds: float) -> dict:
    data = os.path.join(out_dir, "data-video-new")
    subprocess.run(["rm", "-rf", data])
    server = e2e_hands.Server("video-new", out_dir, data, {"TRIP_MAX_PAGES": "100", "DAY_MAX_PAGES": "1000"})
    server.start()
    fake_sites.reset_log()
    client = e2e_hands.Client(entry="video")
    try:
        err, text, _ = client.call("navigate", url=VIDEO_URL)
        result = {"navigate_isError": err, "navigate": text}
        result["cpu"] = measure(server.proc.pid, seconds)
        result["requests"] = video_hits()
        err, page_text, _ = client.call("read_page")
        result["read_page"] = page_text
        _, _, shot1 = client.call("screenshot", quality=80)
        time.sleep(1.5)
        _, _, shot2 = client.call("screenshot", quality=80)
        result["screenshots_identical"] = shot1.get("image_sha1") == shot2.get("image_sha1")
        result["requests_after_read"] = video_hits()
        _, status, _ = client.call("security_status")
        result["media_requests_blocked"] = json.loads(status)["media_requests_blocked"]
    finally:
        server.stop()
    return result


def run_old(out_dir: str, seconds: float) -> dict:
    profile = os.path.join(out_dir, "data-video-old", "browser-profile")
    subprocess.run(["rm", "-rf", os.path.dirname(profile)])
    os.makedirs(profile)
    script = os.path.join(out_dir, "old_launch.py")
    with open(script, "w") as fh:
        fh.write(OLD_LAUNCH)
    fake_sites.reset_log()
    home = os.path.join(out_dir, "home-video-old")
    os.makedirs(home, exist_ok=True)
    env = dict(os.environ, HOME=home)
    proc = subprocess.Popen([e2e_hands.PY, script, profile, str(seconds + 15), VIDEO_URL], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    line = ""
    deadline = time.time() + 40
    while time.time() < deadline:
        line = proc.stdout.readline()
        if "OLD_OPENED" in line or not line:
            break
    result = {"opened": line.strip()}
    result["cpu"] = measure(proc.pid, seconds)
    result["requests"] = video_hits()
    proc.terminate()
    try:
        proc.wait(20)
    except subprocess.TimeoutExpired:
        proc.kill()
    return result


def main() -> None:
    out_dir = os.path.abspath(sys.argv[1])
    seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 120.0
    os.makedirs(out_dir, exist_ok=True)
    fake_sites.MEDIA_DIR = os.environ["K66_MEDIA_DIR"]
    fake_sites.start_all()
    report = {"seconds": seconds, "nproc": os.cpu_count()}
    report["old"] = run_old(out_dir, seconds)
    print("old:", json.dumps({k: v for k, v in report["old"].items() if k != "cpu"} | {"avg_cores": report["old"]["cpu"]["avg_cores"]}, ensure_ascii=False), flush=True)
    report["new"] = run_new(out_dir, seconds)
    print("new:", json.dumps({"avg_cores": report["new"]["cpu"]["avg_cores"], "requests": report["new"]["requests"],
                              "screenshots_identical": report["new"]["screenshots_identical"]}, ensure_ascii=False), flush=True)
    new = report["new"]
    checks = {
        "两分钟 CPU 平均不超过一个核": new["cpu"]["avg_cores"] <= 1.0,
        "视频流请求数为 0": new["requests_after_read"]["video_stream_requests"] == 0,
        "封面照常加载": new["requests"]["cover"] >= 1,
        "字幕照常加载并读出来": new["requests_after_read"]["subtitles"] >= 1 and "K66SUBTITLE" in new["read_page"],
        "标题、简介、评论读得到": all(k in new["read_page"] for k in ("山间银杏", "K66VIDEODESC", "K66COMMENT")),
        "动图不动、视频不播（隔 1.5 秒两张截图一样）": new["screenshots_identical"],
    }
    report["checks"] = checks
    with open(os.path.join(out_dir, "video-cpu.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    for name, ok in checks.items():
        print(("PASS " if ok else "FAIL ") + "[D] " + name, flush=True)


if __name__ == "__main__":
    main()

"""K112：自由活动的临时窗口里开带视频的页面，量 CPU 和视频流请求数（和 video_cpu.py 量聊天那个窗口一样的假页面）。

真的 main.py（经 launch_server.py，FREE_OUTING_ENABLED=true），outing_open 打开 video.test/watch/1，
挂着量一段时间（默认 60 秒）；再拿 video_cpu.py 里旧版的启动参数（不挡视频）开同一页对照。

用法：python tests/video_cpu_outing.py <输出目录> [秒数，默认 60]
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import e2e_hands  # noqa: E402
import e2e_outing  # noqa: E402
import fake_sites  # noqa: E402
import video_cpu  # noqa: E402


def main() -> None:
    out_dir = os.path.abspath(sys.argv[1])
    seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 60.0
    os.makedirs(out_dir, exist_ok=True)
    fake_sites.MEDIA_DIR = os.environ.get("K66_MEDIA_DIR", "")
    fake_sites.start_all()
    data = os.path.join(out_dir, "data-V")
    server = e2e_hands.Server("V", out_dir, data, {"FREE_OUTING_ENABLED": "true", "TRIP_MAX_MINUTES": "30",
                                                  "TRIP_IDLE_MINUTES": "30"})
    server.start()
    try:
        fake_sites.reset_log()
        client = e2e_outing.OutingClient(uuid.uuid4().hex)
        err, text, _ = client.call("outing_open", url=video_cpu.VIDEO_URL)
        opened = e2e_outing.as_json(text)
        time.sleep(3)
        usage = video_cpu.measure(server.proc.pid, seconds)
        hits = video_cpu.video_hits()
        err_end, _, _ = client.call("outing_end")
        new = {"opened": not err and opened.get("outing") == "opened", "status": opened.get("status"),
               "blocked": opened.get("blocked"), "cpu": usage, "video_hits": hits, "ended": not err_end}
    finally:
        server.stop()
    old = video_cpu.run_old(out_dir, seconds)
    result = {"seconds": seconds, "outing_window": new, "old_launch_args": old}
    with open(os.path.join(out_dir, "video-cpu-outing.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

"""生成本地测试用的媒体文件：视频（Chrome 自己的 MediaRecorder 录一段画布动画）、动图、封面、字幕。

都是合成数据，不从网上拿。用法：python tests/fixtures/make_media.py <输出目录>
"""

import asyncio
import base64
import io
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import gif  # noqa: E402

VIDEO_HTML = """<canvas id=c width=%(w)d height=%(h)d></canvas>"""
VIDEO_JS = """async ({w, h, fps, seconds, bitrate}) => {
  const c = document.getElementById('c');
  const g = c.getContext('2d');
  const stream = c.captureStream(fps);
  const type = MediaRecorder.isTypeSupported('video/webm;codecs=vp9') ? 'video/webm;codecs=vp9' : 'video/webm;codecs=vp8';
  const rec = new MediaRecorder(stream, { mimeType: type, videoBitsPerSecond: bitrate });
  const chunks = [];
  rec.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
  let frame = 0, running = true;
  const draw = () => {
    if (!running) return;
    frame++;
    const hue = (frame * 7) % 360;
    g.fillStyle = `hsl(${hue},70%,50%)`;
    g.fillRect(0, 0, w, h);
    for (let i = 0; i < 600; i++) {
      g.fillStyle = `rgb(${(Math.random()*255)|0},${(Math.random()*255)|0},${(Math.random()*255)|0})`;
      g.fillRect(Math.random() * w, Math.random() * h, 40 + Math.random() * 80, 40 + Math.random() * 80);
    }
    g.fillStyle = '#fff'; g.font = '80px sans-serif'; g.fillText('frame ' + frame, 60, 120);
    setTimeout(draw, 1000 / fps);
  };
  rec.start(500);
  draw();
  await new Promise((r) => setTimeout(r, seconds * 1000));
  running = false;
  await new Promise((r) => { rec.onstop = r; rec.stop(); });
  const blob = new Blob(chunks, { type: 'video/webm' });
  const buf = new Uint8Array(await blob.arrayBuffer());
  let s = ''; for (let i = 0; i < buf.length; i += 0x8000) s += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
  return { type, size: buf.length, frames: frame, b64: btoa(s) };
}"""


async def make_video(path, w=1920, h=1080, fps=60, seconds=8, bitrate=16_000_000):
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chromium", headless=True, args=["--no-sandbox"])
        page = await browser.new_page(viewport={"width": 400, "height": 300})
        await page.set_content(VIDEO_HTML % {"w": w, "h": h})
        out = await page.evaluate(VIDEO_JS, {"w": w, "h": h, "fps": fps, "seconds": seconds, "bitrate": bitrate})
        await browser.close()
    with open(path, "wb") as fh:
        fh.write(base64.b64decode(out["b64"]))
    return {"type": out["type"], "bytes": out["size"], "frames": out["frames"], "size": f"{w}x{h}", "fps": fps}


def make_cover(path):
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (640, 360), (40, 90, 140))
    d = ImageDraw.Draw(img)
    d.rectangle((40, 40, 600, 320), outline=(255, 255, 255), width=6)
    d.text((80, 160), "COVER K66", fill=(255, 255, 255))
    img.save(path, "JPEG", quality=80)


SUBS = """WEBVTT

00:00:00.000 --> 00:00:02.000
大家好，这是第一句字幕。

00:00:02.000 --> 00:00:04.000
今天去山里看银杏，K66SUBTITLE。

00:00:04.000 --> 00:00:06.000
最后一句：谢谢观看。
"""


def main(out_dir):
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "anim.gif"), "wb") as fh:
        fh.write(gif.moving_bars(480, 270, 16))
    make_cover(os.path.join(out_dir, "cover.jpg"))
    with open(os.path.join(out_dir, "zh.vtt"), "w", encoding="utf-8") as fh:
        fh.write(SUBS)
    info = asyncio.run(make_video(os.path.join(out_dir, "big.webm")))
    print(info)


if __name__ == "__main__":
    main(sys.argv[1])

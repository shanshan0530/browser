"""服务器上不放视频：这台没有显卡，还和网关在同一台机器上，放视频会把核吃满。

三道：
1. 请求层（Playwright 路由）：<video>/<audio> 的媒体请求、以及用 fetch/XHR 拉的视频分片
   （.m3u8、.mpd、.m4s、.ts、.flv、.mp4 …，常见视频 CDN）一律不发出去。
2. 页面层（每个页面、每个框架加载前注入）：拿掉 MediaSource（网页播放器靠它拼分片）和
   RTCPeerConnection；媒体元素一想播就暂停，不预加载。
3. 浏览器层（启动参数）：自动播放要用户手势（我们从不点）；动图只显示第一帧；
   WebRTC 不走代理以外的 UDP。

封面图、标题、简介、字幕（<track>，资源类型 texttrack）、评论照常加载。
"""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import parse_qsl, urlsplit

VIDEO_EXTENSIONS = (
    ".m3u8", ".mpd", ".m4s", ".ts", ".m2ts", ".mts", ".flv", ".f4v", ".f4m", ".mp4", ".m4v",
    ".webm", ".mov", ".mkv", ".ogv", ".avi", ".wmv", ".3gp", ".ism", ".isml",
)
AUDIO_EXTENSIONS = (".mp3", ".m4a", ".aac", ".oga", ".ogg", ".opus", ".flac", ".wav", ".weba")

# 只拿来传视频的域名（命中就挡，不管资源类型是不是 media）。
VIDEO_HOSTS = (
    "googlevideo.com",        # YouTube
    "bilivideo.com",          # B 站
    "bilivideo.cn",
    "akamaized.net/upgcxcode",
    "douyinvod.com",          # 抖音
    "video.twimg.com",        # X
    "vod-secure.twitch.tv",
    "ttvnw.net",              # Twitch 直播
    "vimeocdn.com",
    "video.weibocdn.com",
    "f.video.weibocdn.com",
)

# 这些类型本身不会是视频流（图片、样式、脚本、字体、字幕），直接放行，免得误伤。
_PASS_TYPES = {"image", "stylesheet", "script", "font", "texttrack", "manifest"}
_STREAM_PATH = re.compile(r"/(videoplayback|hls|dash|live|playlist\.m3u8|manifest\.mpd)(/|$)", re.I)


def classify(url: str, resource_type: str) -> Optional[str]:
    """该挡就返回 "video" / "audio"，否则 None。"""
    if resource_type == "media":
        return "video"
    if resource_type in _PASS_TYPES:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https", "ws", "wss"):
        return None
    host = (parts.hostname or "").lower()
    path = parts.path.lower()
    if resource_type == "document":
        # 网页本身照开（要看标题、简介、评论）；只有直接打开一个视频文件才挡。
        return "video" if path.endswith(VIDEO_EXTENSIONS + AUDIO_EXTENSIONS) else None
    host_path = host + path
    for item in VIDEO_HOSTS:
        if "/" in item:
            if item in host_path:
                return "video"
        elif host == item or host.endswith("." + item):
            return "video"
    if path.endswith(VIDEO_EXTENSIONS):
        return "video"
    if path.endswith(AUDIO_EXTENSIONS):
        return "audio"
    if resource_type in ("xhr", "fetch", "other", "websocket") and _STREAM_PATH.search(path):
        return "video"
    for key, value in parse_qsl(parts.query):
        if key.lower() in ("mime", "mimetype", "type", "format") and value.lower().startswith(("video", "audio")):
            return "video"
    return None


CHROME_ARGS = (
    "--autoplay-policy=user-gesture-required",
    # 0 = 照常动、1 = 只动一遍、2 = 不动（只显示第一帧）。GIF、APNG、动态 WebP 都管。
    "--blink-settings=imageAnimationPolicy=2",
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--mute-audio",
)

INIT_SCRIPT = r"""
(() => {
  const drop = (name) => {
    try { delete window[name]; } catch (e) {}
    try {
      if (name in window) Object.defineProperty(window, name, { value: undefined, configurable: false, writable: false });
    } catch (e) {}
  };
  ['MediaSource', 'ManagedMediaSource', 'WebKitMediaSource', 'SourceBuffer', 'ManagedSourceBuffer',
   'RTCPeerConnection', 'webkitRTCPeerConnection'].forEach(drop);
  const hush = (event) => {
    const media = event.target;
    if (!(media instanceof HTMLMediaElement)) return;
    try {
      media.autoplay = false;
      media.preload = 'none';
      if (!media.paused) media.pause();
    } catch (e) {}
  };
  document.addEventListener('play', hush, true);
  document.addEventListener('playing', hush, true);
  document.addEventListener('loadstart', hush, true);
})();
"""

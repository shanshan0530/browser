# 本地测试

全部用本地假网页（`fake_sites.py`），不连外网、不登任何号。

| 文件 | 测什么 |
|---|---|
| `test_units.py` | 不用浏览器的部分：地址规则、过滤代理（含一个连接塞两个请求、CONNECT）、记账（一趟/一天上限、10 分钟、15 分钟、排队、重启）、链接分类、分段、视频判断、清单页转义和只读 |
| `e2e_hands.py` | 真的 `main.py` + 真的 Chrome：A 论坛博客各 8 页第 9 页被拦、重启、排队、藏字、长页、一天 24 页；B 跳内网、被挡网站、超时、自报家门、只听 127.0.0.1；C 15 分钟和 10 分钟（调小了跑）；E nginx 口令；F 普通用户下开沙盒；G 小红书放开时只读照旧 |
| `video_cpu.py` | 带视频的假页面两分钟：CPU、视频流请求数；对照旧版启动参数 |
| `fixtures/make_media.py` | 生成测试视频（Chrome 自己录的画布动画）、动图、封面、字幕 |

```sh
python -m pytest tests/test_units.py -q
python tests/fixtures/make_media.py /tmp/k66-media
K66_MEDIA_DIR=/tmp/k66-media python tests/e2e_hands.py /tmp/k66-out
K66_MEDIA_DIR=/tmp/k66-media python tests/video_cpu.py /tmp/k66-out 120
```

## 两处替身（只在测试里）

- `stub_mcp/`：官方 `mcp` 库的替身。写这批代码的沙盒连不上 PyPI，`mcp` 依赖的 pydantic-core
  等要编译 Rust，装不上。替身只模仿 `main.py` 用到的部分，报错的走法照 mcp v1.28.0 源码
  （`Tool.run` 把异常包成 `Error executing tool …`，底层标 `isError=True`）。传输层是简化的
  JSON-RPC，不是 MCP 的 streamable-http。**线上用的是 requirements.txt 里的真库，换版后要用真客户端核一遍。**
- `launch_server.py`：把假网站的域名指到本机端口，只改测试进程里的解析器；正式的 `main.py`
  不认这些变量。

沙盒里没有 Xvfb，浏览器用 `BROWSER_HEADLESS=1`（Chrome 新版无头模式，同一个 Chrome 程序）；
线上照旧开着画面。

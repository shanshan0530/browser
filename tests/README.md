# 本地测试

全部用本地假网页（`fake_sites.py`），不连外网、不登任何号。

| 文件 | 测什么 |
|---|---|
| `test_units.py` | 不用浏览器的部分：地址规则、过滤代理（含一个连接塞两个请求、CONNECT）、记账（一趟/一天上限、10 分钟、15 分钟、排队、重启）、链接分类、分段、视频判断、清单页转义和只读 |
| `e2e_hands.py` | 真的 `main.py` + 真的 Chrome：A 论坛博客各 8 页第 9 页被拦、重启、排队、藏字、长页、一天 24 页；B 跳内网、被挡网站、超时、自报家门、只听 127.0.0.1；C 15 分钟和 10 分钟（调小了跑）；E nginx 口令；F 普通用户下开沙盒；G 小红书放开时只读照旧 |
| `video_cpu.py` | 带视频的假页面两分钟：CPU、视频流请求数；对照旧版启动参数 |
| `test_outing.py` | K96 不用浏览器的部分：临时窗口里哪个请求能发、下载文件、地址比较、当场收工记账、读页排版 |
| `e2e_outing.py` | K96 真的 `main.py` + 真的 Chrome：临时窗口看不到聊天那边的页、饼干、本地存储、缓存；表单、POST、beacon、WebSocket、iframe、弹窗、网页自己跳转都没发出去；报错页、空白页；编号只认这一页；当场收工让出浏览器；没开时工具清单和起点一样 |
| `test_kept_fixes.py` | K112：线上复核时修好、以前没测试守着的三处——换新容器后清掉别的主机名留下的资料夹锁、没见过的报错不把网址写进清单、42 位以上的 MCP_TOKEN nginx 也起得来（要 nginx：`K66_NGINX` 或 PATH 里） |
| `test_outing_sites_check.py` | K112：`tools/outing_sites_check.py`（清单上的站各打开一次出一张表）：读清单、认拦人的页面（Cloudflare 验证、验证码、拒绝访问、太频繁、要开脚本、转去登录）、排表；再用真的临时窗口 + 真 Chrome 开七种本地假站（好读的、五秒盾、验证码、只有脚本、转去登录、404、慢站）；命令行一开头拿掉三样口令 |
| `video_cpu_outing.py` | K112：临时窗口里开带视频的假页面，量 CPU 和视频流请求数，再拿旧版不挡视频的启动参数开同一页对照 |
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

有的沙盒套了系统隔离，完整版 Chrome 一启动就崩（K96 那台：crashpad 起不来）。这时加 `HANDS_TEST_SHELL=1`，
`launch_server.py` 改用同一版本 Chrome for Testing 自带的 headless shell（只去掉 `channel`，别的参数原样）。
headless shell 往资料夹里写的东西少，A 组"用的是新的空资料夹"那一条（数资料夹里的文件）会因此不过，和改动无关。

```sh
python -m pytest tests/test_units.py tests/test_outing.py tests/test_kept_fixes.py tests/test_outing_sites_check.py -q
HANDS_TEST_SHELL=1 python tests/e2e_outing.py /tmp/k96-out
```

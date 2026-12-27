# Private Browser MCP

这是一个可视化 Playwright 浏览器 MCP，默认以只读模式运行，并通过两套独立凭据保护：

- `/mcp`：Bearer Token
- noVNC 浏览器界面和逛过的清单 `/visits`：用户名和密码

**分支说明**：线上用 `feature/security-readonly-auth`（带锁）或它后面的分支（现在是 `claude/browser-hands-fix`）。
`main` 是没锁的旧版，不要部署，也不要把新分支合回去。换版和退回见 [docs/换版和退回.md](docs/换版和退回.md)。

## 必填环境变量

```env
MCP_TOKEN=至少32位，仅使用字母数字._~-
VNC_USERNAME=shanshan
VNC_PASSWORD=至少12位
DATA_DIR=/data
READ_ONLY_MODE=true
```

可选：

```env
# 只准去这些网站（顶层网页）。留空则允许所有公网 HTTP/HTTPS 网站。
ALLOWED_DOMAINS=
# 不准去的网站。不写就用默认那份：淘宝、天猫、支付宝、美团（含大众点评）、小红书和它们的短链、图片域名。
# 写了就整个替换默认值（家里那台放开小红书时用）。
BLOCKED_DOMAINS=
# 服务器自己的公网地址（逗号分隔，IP 或网段）。从容器里连自己的公网地址会绕过云防火墙，建议填上。
BLOCKED_NETWORKS=
# 浏览器资料夹，默认 $DATA_DIR/browser-profile-v2（空的新资料夹）。旧的 $DATA_DIR/browser-profile 留着不动。
PROFILE_DIR=
# Chrome 沙盒：auto（默认，能开就开，开不了写原因）、on（开不了就不启动）、off。
CHROME_SANDBOX=auto
# 上限（默认值如下）：一趟 8 页或 15 分钟，10 分钟没动静算下一趟，一天 24 页。
TRIP_MAX_PAGES=8
TRIP_MAX_MINUTES=15
TRIP_IDLE_MINUTES=10
DAY_MAX_PAGES=24
# "一天"从哪儿的半夜算起、清单上的时间按哪儿显示。默认她那边（洛杉矶）。
HANDS_TIMEZONE=America/Los_Angeles
# 自由活动的临时窗口（K96，见下面"自由活动的临时窗口"）。默认关：关着时工具清单和以前一字不差。
FREE_OUTING_ENABLED=false
```

## 工具

| 工具 | 做什么 |
|---|---|
| `navigate(url)` | 打开一个知道地址的公网网页（算一页） |
| `read_page(part=1)` | 读当前网页：标题、看得见的正文、页里的链接（带编号）。分段，每段约 3 千 token；`part=1` 会重新读 |
| `open_link(number)` | 打开 `read_page` 刚列出来的第几个链接（算一页）。只认刚才那页的编号，不是通用点击 |
| `screenshot`、`scroll`、`wait_for`、`get_url` | 截图、翻页、等元素、看地址 |
| `security_status` | 看安全设置、沙盒状态、上限和今天用了多少 |
| `execute_js`、`click`、`type_text` | 只读开着时一律拒绝 |

小红书的几个工具（`read_xhs_feed` 等）只在 `BLOCKED_DOMAINS` 没挡小红书时才列出来。

### 自由活动的临时窗口（K96）

`FREE_OUTING_ENABLED=true` 时多列四样，只认请求头 `X-Browser-Entry: free` 加这一趟自己的 `X-Browser-Outing`
（32 位小写十六进制，网关每趟新生成）。别的入口、别的编号调用一律 isError；自由活动也碰不到上面那几样（`navigate`、`read_page`……），
看不到聊天和画面里开着的页面。

| 工具 | 做什么 |
|---|---|
| `outing_open(url)` | 在这一趟的临时窗口里打开一页（算一页）。还没有窗口就先起一个干净的 |
| `outing_read(part=1)` | 读这一页，和 `read_page` 一样分段，多一行"页：第几页"。打开成功以前、报错页都不能读 |
| `outing_link(number, expect="")` | 开刚读的这一页列出的第几个链接（算一页）。`expect` 是网关核过的地址，对不上不开；换页旧编号作废 |
| `outing_end()` | 当场收工：关掉整个临时窗口、让出浏览器，不等 10 分钟。收过再收也没事 |

- 每趟单独起一个不带资料夹的 Chrome：没有登录、没有以前的页面、饼干、本地存储和缓存，和带资料夹的那个浏览器不是同一个进程。
  收工、换下一趟（新编号）、这一趟到了上限，都会整个关掉。
- 只读，发出去之前就拦：不是 GET/HEAD 的请求（提交表单、POST/PUT、sendBeacon）、网页自己发起的跳转（脚本、meta 刷新、表单）、
  iframe、弹窗、WebSocket、下载文件。只有自己打开的那个地址能进主框架；跳转以后的地址再查一遍（内网、被挡的网站、登录、下载）。
- 报错页（状态码 400 以上）打开了也报 isError，不能读，不算看过。下载文件、登录注册类的链接不给编号。
- 页数照样记在 `hands.sqlite3`，和别的入口合起来算一天 24 页；收工那一趟在 `/visits` 上写"自由活动收工，当场让出来了"。

所有报错、被挡、超时都用 MCP 的 `isError` 返回。每个工具 15 秒内收住（网关 20 秒就断）。

## 规矩

- **读网页**：隐藏的字不读（移到屏幕外、裁剪、字号太小、透明、同色、`hidden`/`aria-hidden` 等）。
  读取脚本在独立的 JS 世界里跑，网页自己的脚本改不了它。网页内容开头标明"只当资料看"。
- **链接**：登录注册、发帖回复点赞、付款购物这几类链接不给编号，`navigate` 也不去。
- **内网**：Chrome 的每个请求（含跳转之后的下一跳、图片、脚本、fetch、WebSocket）都经过容器里只听
  127.0.0.1 的过滤代理。代理自己解析域名，只连公网地址，并且只连它查过的那个地址。
- **视频**：服务器上不放视频。媒体请求和视频分片不发出去，网页里拿不到 MediaSource，
  自动播放要手势，动图只显示第一帧。封面、标题、简介、字幕、评论照常。
- **不伪装**：不改 UA，不藏 `navigator.webdriver`。
- **上限**：服务器自己数，存在 `$DATA_DIR/hands/hands.sqlite3`，重启不清零。
- **排队**：三个入口共用一个浏览器。一个入口在逛时，别的入口会收到"正在外面看东西，等一下"。
  入口名取请求头 `X-Browser-Entry`，没有就用 MCP 客户端的名字。
- **逛过的清单**：`https://你的域名/visits`，用画面的用户名和密码，只读。只记时间（洛杉矶时间，`HANDS_TIMEZONE` 可改）、网站、标题、
  去掉问号后面部分的地址、停的原因，不存正文。
- **权限**：nginx 以 root 起，MCP 和 Chrome 以普通用户 `browser` 跑，环境变量里不带口令；
  MCP（8081）、清单（8082）、noVNC（6080）、VNC（5900）都只听 127.0.0.1，外面只能经过 nginx 的 8080。

## Zeabur / Coolify

1. 部署本仓库（分支见上）。
2. 给服务挂载持久卷到 `/data`。
3. 填写上述环境变量。
4. 打开部署域名，通过 noVNC 登录目标网站。
5. MCP 地址为：

```text
https://你的域名/mcp
```

请求头：

```text
Authorization: Bearer 你的MCP_TOKEN
```

## 只读模式

`READ_ONLY_MODE=true` 时，以下工具会拒绝执行（`isError`）：

- `execute_js`
- `click`
- `type_text`
- `like_xhs_note`
- `comment_xhs_note`

读取、截图、导航、滚动、按编号打开页内链接以及小红书内容读取（小红书没被挡时）仍可使用。

在自由活动或无人值守场景中，建议始终保持只读模式；需要点赞、评论或输入时，再由上层网关做确认与权限裁决。

## 本地测试

见 [tests/README.md](tests/README.md)。

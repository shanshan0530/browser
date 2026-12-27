"""K96 本地端到端：自由活动的临时窗口。真的 main.py + 真的 Chrome + 本地假网站，不连外网、不登号。

用法：python tests/e2e_outing.py <输出目录>
结果写进 <输出目录>/e2e-O.json，屏幕上打 PASS/FAIL。

查的是：
  * 每趟一个干净的临时窗口：看不到聊天那边开着的页面、饼干、本地存储和缓存；收工以后窗口整个关掉。
  * 只读：表单提交、POST/PUT、sendBeacon、WebSocket、iframe、弹窗、网页自己的跳转，发出去之前就拦掉。
  * 打开成功以前不能读；报错页、空白页不算看过；编号只认这一趟、这一页，网关核过的地址对不上就不开。
  * 登录、下载、外部协议的链接不给编号、也不去；跳转到别处以后再核一遍。
  * 收工当场让出浏览器（不等 10 分钟），半路的动作立刻停下。
  * 聊天那几样照旧，自由活动碰不到它们。
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import sys
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import e2e_hands as e2e  # noqa: E402
import fake_sites  # noqa: E402


class OutingClient(e2e.Client):
    def __init__(self, token: str | None, entry: str | None = "free") -> None:
        super().__init__(entry=entry)
        self.token = token

    def _post(self, payload: dict, timeout=40) -> dict:
        import urllib.request

        headers = {"Content-Type": "application/json"}
        if self.entry:
            headers["X-Browser-Entry"] = self.entry
        if self.token:
            headers["X-Browser-Outing"] = self.token
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/mcp", data=json.dumps(payload).encode(), headers=headers, method="POST"
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())


def token() -> str:
    return uuid.uuid4().hex


def as_json(text: str) -> dict:
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def body(text: str) -> str:
    return "\n".join(as_json(text).get("lines") or [])


def links(text: str) -> dict[str, int]:
    return {link["url"]: link["n"] for link in as_json(text).get("links") or []}


def number(text: str, suffix: str) -> int | None:
    return next((n for url, n in links(text).items() if url.endswith(suffix)), None)


def sink_hits() -> list[str]:
    return [h["method"] + " " + h["path"] for h in fake_sites.hits("museum.test", "/sink")]


def group_o(out_dir: str) -> dict:
    rep = e2e.Report("O", out_dir)
    data = os.path.join(out_dir, "data-O")
    shutil.rmtree(data, ignore_errors=True)
    tmp = os.path.join(data, "tmp")
    os.makedirs(tmp)
    # 聊天那个浏览器的 10 分钟调成 4 秒，好在本地看"她用完以后自由活动才能用"。
    server = e2e.Server("O", out_dir, data, {"TRIP_IDLE_MINUTES": "0.07", "TRIP_MAX_PAGES": "40",
                                             "DAY_MAX_PAGES": "200", "TMPDIR": tmp, "FREE_OUTING_ENABLED": "true"})
    server.start()
    fake_sites.reset_log()
    chat = e2e.Client(entry="chat")
    calls: list[dict] = []
    try:
        tools = chat.tools()
        rep.check("工具清单多了 outing_open、outing_read、outing_link、outing_end",
                  {"outing_open", "outing_read", "outing_link", "outing_end"} <= set(tools), tools)
        rep.check("聊天那几样都还在", {"navigate", "read_page", "open_link", "scroll", "screenshot"} <= set(tools), tools)

        # ── 谁能用临时窗口 ──
        err, text, _ = chat.call("outing_open", url="http://museum.test/")
        rep.check("聊天入口用不了临时窗口（isError）", err and "只给自由活动用" in text, text)
        err, text, _ = OutingClient(None).call("outing_open", url="http://museum.test/")
        rep.check("自由活动不带这一趟的编号也用不了（isError）", err and "X-Browser-Outing" in text, text)
        err, text, _ = OutingClient(token()).call("navigate", url="http://museum.test/")
        rep.check("自由活动碰不到聊天那个浏览器的 navigate（isError）", err and "临时窗口" in text, text)
        err, text, _ = OutingClient(token()).call("read_page")
        rep.check("自由活动也读不到聊天那个浏览器开着的页（isError）", err and "临时窗口" in text, text)

        # ── 聊天先开一页草稿、留下饼干和本地存储 ──
        err, text, _ = chat.call("navigate", url="http://chat.test/draft")
        rep.check("聊天打开草稿页", not err and "草稿" in text, text)
        err, draft, _ = chat.call("read_page")
        rep.check("聊天读得到草稿里的蓝莓约定", not err and "蓝莓约定" in draft, draft[:200])
        chat.call("navigate", url="http://museum.test/ls-set")
        chat.call("navigate", url="http://chat.test/cached")
        err, text, _ = OutingClient(token()).call("outing_open", url="http://museum.test/")
        rep.check("聊天那边正用着：自由活动听到“正在外面看东西”（isError）", err and "正在外面看东西" in text, text)
        time.sleep(5)  # 聊天那一趟按调小的 4 秒算完

        # ── 第一趟 ──
        t1 = token()
        free = OutingClient(t1)
        err, text, _ = free.call("outing_read")
        rep.check("还没打开就读：拒（isError），不是聊天那页", err and "蓝莓约定" not in text, text)
        err, text, _ = free.call("outing_open", url="http://museum.test/")
        opened = as_json(text)
        rep.check("临时窗口打开清单上的站（第 1 页），回的是 JSON",
                  not err and opened.get("title") == "安静博物馆" and opened.get("page") == 1 and opened.get("status") == 200, text)
        err, page_text, _ = free.call("outing_read")
        read = as_json(page_text)
        rep.check("读到博物馆的正文，标着第几页", not err and "K96MUSEUM" in body(page_text) and read.get("page") == 1
                  and read.get("url") == "http://museum.test/", page_text[:300])
        rep.check("临时窗口里没有聊天那页的字", "蓝莓约定" not in page_text and "K96CHATDRAFT" not in page_text)
        found = links(page_text)
        rep.check("同站和别的站的链接有编号", any(u.endswith("/hall/1") for u in found) and "http://garden.test/" in found, found)
        rep.check("登录、下载、写信的链接没编号",
                  not any(k in u for u in found for k in ("login", ".pdf", "mailto")), found)
        rep.check("另附没编号的链接：下载文件、登录、不是网页的地址",
                  {"file", "login", "scheme"} <= set(read.get("skipped") or {}), read.get("skipped"))

        err, text, _ = free.call("outing_open", url="http://chat.test/cookie")
        rep.check("临时窗口没带聊天那边的饼干", not err, text)
        cookie_hits = [h for h in fake_sites.hits("chat.test", "/cookie")]
        rep.check("假站收到的请求里没有饼干", cookie_hits and all(not h["cookie"] for h in cookie_hits), cookie_hits)
        before = len(fake_sites.hits("chat.test", "/cached"))
        free.call("outing_open", url="http://chat.test/cached")
        rep.check("聊天那边缓存过的页，临时窗口重新去取（缓存不共用）",
                  len(fake_sites.hits("chat.test", "/cached")) == before + 1, fake_sites.hits("chat.test", "/cached"))
        free.call("outing_open", url="http://museum.test/ls-echo")
        err, text, _ = free.call("outing_read")
        rep.check("临时窗口读不到聊天那边写的本地存储", not err and "空的" in body(text) and "蓝莓约定" not in text, text[:300])

        # ── 只读：网页自己想发的东西，发出去之前就拦 ──
        err, text, _ = free.call("outing_open", url="http://museum.test/form-auto")
        rep.check("会自己提交表单的页能打开", not err and as_json(text).get("title") == "留言簿", text)
        time.sleep(2.5)
        hits = sink_hits()
        rep.check("表单 POST、GET 提交、fetch 的 POST/PUT、XHR POST、sendBeacon、WebSocket、iframe、弹窗、脚本跳转、"
                  "meta 刷新一个都没到假站（只放了页里自己的 GET 取数）", hits == ["GET /sink?via=fetch-get"], hits)
        posts = [h for h in fake_sites.LOG if h["method"] not in ("GET", "HEAD") and h["site"] in ("museum.test", "garden.test", "chat.test")]
        rep.check("三个假站一个非 GET 请求都没收到", not posts, posts)
        err, text, _ = free.call("outing_read")
        rep.check("拦完还在原来那页（第 5 页），没被网页带走",
                  not err and "K96FORM" in body(text) and as_json(text).get("page") == 5, text[:200])

        # ── 编号只认这一页 ──
        free.call("outing_open", url="http://museum.test/")
        err, page_text, _ = free.call("outing_read")
        hall = number(page_text, "/hall/1")
        err, text, _ = free.call("outing_link", number=hall, expect="http://museum.test/somewhere-else")
        rep.check("编号和网关核过的地址对不上：不开（isError）", err and "对不上" in text, text)
        err, text, _ = free.call("outing_link", number=hall, expect="http://museum.test/hall/1")
        rep.check("对得上就开（第 7 页）", not err and as_json(text).get("title") == "第1展厅" and as_json(text).get("page") == 7, text)
        err, text, _ = free.call("outing_link", number=hall)
        rep.check("换页以后旧编号作废（isError）", err and "编号对不上" in text, text)
        err, text, _ = free.call("outing_read")
        garden = number(text, "/go-garden")
        err, text, _ = free.call("outing_link", number=garden)
        rep.check("跳转到别的站：开了，回的是跳转以后的地址和从哪儿来（网关再核一遍）",
                  not err and as_json(text).get("url") == "http://garden.test/redirected"
                  and as_json(text).get("from") == "http://museum.test/go-garden", text)
        err, text, _ = free.call("outing_open", url="http://museum.test/login")
        rep.check("登录页：不去（isError）", err and "登录" in text, text)
        err, text, _ = free.call("outing_open", url="http://museum.test/download.zip")
        rep.check("下载文件：不去（isError）", err and "下载" in text, text)
        rep.check("下载文件的地址假站一次没收到", not fake_sites.hits("museum.test", "/download.zip"))

        # ── 报错页、空白页不算看过 ──
        err, text, _ = free.call("outing_open", url="http://museum.test/missing")
        rep.check("404：打开了但不算看过（isError）", err and "报错页" in text and "404" in text, text)
        err, text, _ = free.call("outing_read")
        rep.check("报错页不能读（isError）", err and "还没有打开成功的网页" in text, text)
        err, text, _ = free.call("outing_open", url="http://museum.test/blank")
        rep.check("空白页能打开", not err, text)
        err, text, _ = free.call("outing_read")
        rep.check("空白页读不到字（正文一行都没有）", not err and as_json(text).get("lines") == [], text)

        # ── 当场让出来 ──
        err, text, _ = chat.call("navigate", url="http://museum.test/hall/3")
        rep.check("自由活动出门时，聊天入口听到“正在外面看东西”（isError）", err and "正在外面看东西" in text, text)
        holder = {}

        def slow_open():
            holder["result"] = free.call("outing_open", url="http://museum.test/slow")
            holder["done"] = time.time()

        thread = threading.Thread(target=slow_open)
        thread.start()
        time.sleep(1.5)
        t0 = time.time()
        err, text, _ = OutingClient(t1).call("outing_end")
        rep.check("半路收工：outing_end 回来了", not err and "收好了" in text, text)
        thread.join(20)
        took = holder.get("done", 99) - t0
        rep.check("半路那一下当场停（2 秒内报错退出）", holder.get("result", (False,))[0] and took < 2.0, [holder, took])
        t_chat = time.time()
        err, text, _ = chat.call("navigate", url="http://museum.test/hall/3")
        rep.check("收工以后聊天入口当场能用（不等 10 分钟）", not err and "第3展厅" in text, [text, round(time.time() - t_chat, 2)])
        err, status, _ = chat.call("security_status")
        usage = json.loads(status) if not err else {}
        rep.check("临时窗口关了", usage.get("outing_window_open") is False, usage.get("outing_window_open"))
        left = glob.glob(os.path.join(tmp, "playwright_chromiumdev_profile-*"))
        rep.check("临时窗口用过的资料夹删干净了", not left, left)
        err, text, _ = free.call("outing_read")
        rep.check("收工以后这一趟的编号什么都做不了（isError）", err and "收好了" in text, text)
        err, text, _ = OutingClient(t1).call("outing_end")
        rep.check("再收一次也没事", not err, text)

        # ── 第二趟：干净的新窗口 ──
        time.sleep(5)
        t2 = token()
        second = OutingClient(t2)
        err, text, _ = second.call("outing_read")
        rep.check("新的一趟没打开就读：拒（isError）", err, text)
        err, text, _ = second.call("outing_open", url="http://museum.test/")
        rep.check("新的一趟从第 1 页起", not err and as_json(text).get("page") == 1, text)
        err, text, _ = OutingClient(t1).call("outing_read")
        rep.check("上一趟的编号认不得这个新窗口（isError）", err, text)
        err, text, _ = OutingClient(token()).call("outing_open", url="http://museum.test/hall/2")
        rep.check("网关换了一趟（新编号）：旧窗口当场关掉，开新的", not err and as_json(text).get("page") == 1, text)
        err, text, _ = second.call("outing_read")
        rep.check("被换掉的那一趟什么都做不了（isError）", err, text)

        html = e2e.visits_html()
        rep.check("逛过的清单里有临时窗口开的页", "安静博物馆" in html and "第1展厅" in html, html[:400])
        rep.check("清单里写着当场让出来", "当场让出来" in html, html[-600:])
        calls = chat.calls + free.calls + second.calls
    finally:
        with open(os.path.join(out_dir, "calls-O.json"), "w", encoding="utf-8") as fh:
            json.dump(calls, fh, ensure_ascii=False, indent=2)
        server.stop()
    return rep.save()


# 起点 9dbcdbd0 的工具清单（小红书挡着时），关着时一个不多、一个不少、顺序也一样。
BASE_TOOLS = ["security_status", "navigate", "read_page", "open_link", "screenshot", "execute_js", "click",
              "type_text", "scroll", "wait_for", "get_url"]
BASE_STATUS_KEYS = ["read_only_mode", "allowed_domains", "blocked_domains", "blocked_extra_networks",
                    "internal_network", "profile_dir", "old_profile_kept", "chrome_sandbox", "user_agent", "video",
                    "media_requests_blocked", "requests_blocked", "popups_closed", "xhs_tools_listed",
                    "tool_deadline_seconds", "your_entry", "usage"]


def group_off(out_dir: str) -> dict:
    rep = e2e.Report("Ooff", out_dir)
    data = os.path.join(out_dir, "data-Ooff")
    shutil.rmtree(data, ignore_errors=True)
    server = e2e.Server("Ooff", out_dir, data)
    server.start()
    chat = e2e.Client(entry="chat")
    try:
        tools = chat.tools()
        rep.check("FREE_OUTING_ENABLED 没开：工具清单和起点一模一样", tools == BASE_TOOLS, tools)
        err, text, _ = chat.call("security_status")
        rep.check("security_status 的项和起点一模一样", not err and list(json.loads(text)) == BASE_STATUS_KEYS, text[:200])
        err, text, _ = OutingClient(token()).call("outing_open", url="http://museum.test/")
        rep.check("没开时自由活动调临时窗口：没有这个工具（isError）", err and "Unknown tool" in text, text)
        err, text, _ = chat.call("navigate", url="http://museum.test/")
        rep.check("聊天照常打开", not err and "安静博物馆" in text, text)
    finally:
        server.stop()
    return rep.save()


def main() -> None:
    out_dir = os.path.abspath(sys.argv[1])
    os.makedirs(out_dir, exist_ok=True)
    fake_sites.start_all()
    results = {}
    for name, group in (("Ooff", group_off), ("O", group_o)):
        try:
            results[name] = group(out_dir)
        except Exception as exc:  # noqa: BLE001
            import traceback

            traceback.print_exc()
            results[name] = {"group": name, "crashed": repr(exc)}
    print(json.dumps({k: {kk: vv for kk, vv in v.items() if kk != "items"} for k, v in results.items()}, ensure_ascii=False))


if __name__ == "__main__":
    main()

"""K96 不用浏览器的部分：临时窗口里哪个请求能发、下载文件怎么认、地址怎么比、记账当场收工、读页排版。

python -m pytest tests/test_outing.py -q
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hands import ledger, netguard, outing, pagetext  # noqa: E402

PAGE = "https://museum.example.org/hall/1"


def judge(**kw):
    base = dict(method="GET", url=PAGE, navigation=False, main_frame=True, own_page=True,
                expected=None, static_reason=None)
    base.update(kw)
    return outing.verdict(**base)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "post"])
def test_only_read_only_methods_go_out(method):
    reason, used = judge(method=method)
    assert reason and "只读" in reason and not used


@pytest.mark.parametrize("method", ["GET", "HEAD", "get"])
def test_get_and_head_subresources_go_out(method):
    assert judge(method=method) == (None, False)


def test_only_our_own_navigation_enters_the_main_frame():
    assert judge(navigation=True, expected=PAGE) == (None, True)
    # 大小写、没有路径、井号这些不算不一样。
    assert judge(navigation=True, url="https://MUSEUM.example.org/hall/1#top", expected=PAGE) == (None, True)
    assert judge(navigation=True, url="https://museum.example.org", expected="https://museum.example.org/") == (None, True)
    for expected in (None, "https://museum.example.org/hall/2"):
        reason, used = judge(navigation=True, expected=expected)
        assert reason == "网页自己要跳去别处，不跟" and not used
    reason, _ = judge(navigation=True, main_frame=False, expected=PAGE)
    assert "iframe" in reason
    reason, _ = judge(navigation=True, url="https://museum.example.org/a.zip", expected="https://museum.example.org/a.zip")
    assert "下载" in reason


def test_popups_schemes_and_static_blocks():
    assert judge(own_page=False)[0] == "弹出来的新窗口不去"
    assert judge(url="ws://museum.example.org/s")[0] == "不是网页地址"
    assert judge(url="data:text/html,x")[0] == "不是网页地址"
    assert judge(static_reason="本机地址")[0] == "本机地址"


@pytest.mark.parametrize("url,kind", [
    ("https://a.example.org/files/catalog.PDF", ".pdf"), ("https://a.example.org/x.zip", ".zip"),
    ("https://a.example.org/setup.exe?v=1", ".exe"), ("https://a.example.org/a.tar.gz", ".gz"),
    ("https://a.example.org/hall/1", None), ("https://a.example.org/pdf/", None), ("https://a.example.org/", None)])
def test_file_kind(url, kind):
    assert outing.file_kind(url) == kind


def test_tokens_and_addresses():
    assert outing.token_of("0123456789abcdef0123456789abcdef") == "0123456789abcdef0123456789abcdef"
    for bad in (None, "", "0123456789ABCDEF0123456789ABCDEF", "x" * 32, "0123", "0123456789abcdef0123456789abcdef0"):
        assert outing.token_of(bad) == ""
    assert outing.same_address("http://a.example.org/x?y=1", "http://A.example.org/x?y=1#z")
    assert not outing.same_address("http://a.example.org/x?y=1", "http://a.example.org/x?y=2")
    assert not outing.same_address("javascript:alert(1)", "javascript:alert(1)")


def test_release_ends_the_trip_now_without_cooldown(tmp_path):
    now = [1_800_000_000.0]
    book = ledger.Ledger(str(tmp_path / "h.sqlite3"), ledger.Limits(idle_minutes=10), lambda: now[0])
    free = book.admit("free")
    with pytest.raises(ledger.Refused) as busy:
        book.admit("chat")
    assert busy.value.code == "busy"
    assert book.release(free.id) and not book.release(free.id)
    # 不用等 10 分钟：聊天当场能用；自由活动自己也不用歇（不算到了上限）。
    assert book.admit("chat").entry == "chat"
    now[0] += 1
    assert book.release_entry("chat") and not book.release_entry("chat")
    assert book.admit("free").id != free.id
    with pytest.raises(ledger.Refused) as ended:
        book.touch(free.id)
    assert ended.value.code == "ended"
    assert ledger.Limits().reason_text("released") == "自由活动收工，当场让出来了"


def test_touch_keeps_a_trip_alive_and_notices_it_expired(tmp_path):
    now = [1_800_000_000.0]
    book = ledger.Ledger(str(tmp_path / "h.sqlite3"), ledger.Limits(idle_minutes=10, trip_minutes=60), lambda: now[0])
    trip = book.admit("free")
    now[0] += 500
    book.touch(trip.id)
    now[0] += 500
    book.touch(trip.id)
    now[0] += 601
    with pytest.raises(ledger.Refused):
        book.touch(trip.id)
    assert book.status()["in_use_by"] is None


RAW = {
    "url": "https://museum.example.org/",
    "title": "安静博物馆",
    "lines": ["第二展厅里有一面青铜镜。\x010\x02 \x011\x02 \x012\x02 \x013\x02"],
    "links": [
        {"href": "https://museum.example.org/hall/1", "text": "第一展厅"},
        {"href": "https://museum.example.org/files/catalog.pdf", "text": "下载图录"},
        {"href": "https://museum.example.org/login", "text": "会员登录"},
        {"href": "mailto:desk@museum.example.org", "text": "写信"},
    ],
}


def test_reading_in_the_outing_window_skips_file_links_and_names_the_page():
    policy = netguard.Policy(blocked_domains=())
    plain = pagetext.build(RAW, policy)
    tagged = pagetext.build(RAW, policy, outing=True, page_tag="页：3")
    assert set(plain.links.values()) == {"https://museum.example.org/hall/1", "https://museum.example.org/files/catalog.pdf"}
    assert set(tagged.links.values()) == {"https://museum.example.org/hall/1"}
    lines = tagged.parts[0].splitlines()
    assert lines[1:4] == ["标题：安静博物馆", "地址：https://museum.example.org/", "页：3"]
    assert "下载文件 1 个" in tagged.parts[0]
    # 聊天那边不传这两个参数：排出来的字和以前一样（页：这一行没有，下载链接照样有编号）。
    assert "页：" not in plain.parts[0] and "下载文件" not in plain.parts[0]
    empty = pagetext.build({"url": RAW["url"], "title": "", "lines": [], "links": []}, policy, outing=True, page_tag="页：4")
    assert "页：4" in empty.parts[0] and "没读到看得见的字" in empty.parts[0]

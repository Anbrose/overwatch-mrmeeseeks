"""追更：哪些剧在追、每天几点查、怎么判断出了新集、提醒没发出去怎么办、开关。运行：python tests/test_watch_follow.py"""
import asyncio
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))

import watch_follow as wf  # noqa: E402
from vod_search import Episode, Line, Show  # noqa: E402
from watch_progress import Progress, ProgressStore  # noqa: E402

results = []
DAY = 86400.0


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


def at(y, mo, d, h, mi=0):
    return dt.datetime(y, mo, d, h, mi, tzinfo=wf.TZ).timestamp()


NOW = at(2026, 12, 27, 18, 0)


def show(title, n, key=None, labels=None):
    labels = labels or [f"第{i + 1}集" for i in range(n)]
    return Show(key or f"{title}|2026", title, 2026, "剧集",
                [Line("a", [Episode(lb, f"https://a.example/{i}.m3u8") for i, lb in enumerate(labels)]),
                 Line("b", [Episode(lb, f"https://b.example/{i}.m3u8") for i, lb in enumerate(labels[:max(1, n - 1)])])])


def progress_with(entries):
    p = ProgressStore(None)
    for scope, key, title, age in entries:
        p.data.setdefault(str(scope), {})[key] = Progress(title, 0, 100.0, NOW - age)
    return p


def test_next_check():
    check("没到 18 点 → 今天 18 点", wf.next_check(at(2026, 12, 27, 9)) == at(2026, 12, 27, 18))
    check("正好 18 点 / 过了 → 明天 18 点", wf.next_check(NOW) == at(2026, 12, 28, 18)
          and wf.next_check(at(2026, 12, 27, 23)) == at(2026, 12, 28, 18))
    check("跨夏令时也是当地 18 点", dt.datetime.fromtimestamp(wf.next_check(at(2027, 4, 4, 12)), wf.TZ).hour == 18)


def test_names():
    s = show("剧", 14)
    check("编号的剧：一集 / 多集", wf.new_names(s, 13, 14) == "第 14 集" and wf.new_names(s, 11, 14) == "第 12–14 集")
    v = show("综艺", 5, labels=["第1期上", "第1期下", "第2期上", "第2期下", "第3期上"])
    check("带名字的分段：列副标题", wf.new_names(v, 3, 5) == "第2期下、第3期上")
    check("太多只列最后几个", wf.new_names(v, 0, 5) == "第2期上、第2期下、第3期上 等 5 个")


def test_candidates():
    p = progress_with([(1, "a|2026", "甲", DAY), (1, "b|2026", "乙", 40 * DAY), (2, "a|2026", "甲", 2 * DAY),
                       ("app:u1", "c|2026", "丙", DAY), (1, "d|2026", "丁", 3 * DAY)])
    check("频道里近 30 天看过的，最近的在前", wf.followed_in(p, 1, NOW) == {"a|2026": "甲", "d|2026": "丁"})
    check("所有频道，不含 App 用户", sorted(wf.candidates(p, NOW)) == [(1, "a|2026", "甲"), (1, "d|2026", "丁"),
                                                                 (2, "a|2026", "甲")])


def run_check(store, p, shows_by_title, post_ok=True, fail=()):
    posts, searches, sleeps = [], [], []

    async def search(title):
        searches.append(title)
        if title in fail:
            raise RuntimeError("down")
        return shows_by_title.get(title, [])

    async def post(f, s, old, new):
        posts.append((f.channel_id, s.title, old, new, f.token, f.line, f.episode))
        return post_ok

    async def sleep(sec):
        sleeps.append(sec)
    n = asyncio.run(wf.check(store, p, search, post, NOW, sleep))
    return n, posts, searches, sleeps


def test_check():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "f.json"
        store = wf.FollowStore(path)
        p = progress_with([(1, "甲|2026", "甲", DAY), (2, "甲|2026", "甲", DAY), (1, "乙|2026", "乙", DAY)])
        a12, b8 = show("甲", 12), show("乙", 8)
        n, posts, searches, sleeps = run_check(store, p, {"甲": [a12], "乙": [show("别的", 3), b8]})
        check("第一次查：只记集数，不提醒", n == 0 and posts == [] and store.get(1, "甲|2026").count == 12
              and store.get(2, "甲|2026").count == 12 and store.get(1, "乙|2026").count == 8)
        check("同一部剧几个频道只搜一次，两次搜之间歇一下", sorted(searches) == ["乙", "甲"] and sleeps == [wf.SEARCH_GAP])

        n, posts, _, _ = run_check(wf.FollowStore(path), p, {"甲": [show("甲", 14)], "乙": [b8]})
        check("存盘后读回、集数变多 → 每个追着的频道各提醒一次", n == 2
              and sorted((c, t, o, nw) for c, t, o, nw, *_ in posts) == [(1, "甲", 12, 14), (2, "甲", 12, 14)])
        tok, line, ep = posts[0][4], posts[0][5], posts[0][6]
        check("提醒带按钮 token，开房位置是第一集新集（最长那条线路）", tok and line == 0 and ep == 12)
        store = wf.FollowStore(path)
        f = store.get(posts[0][0], "甲|2026")
        check("按钮要用的整部剧、位置存盘了", f.count == 14 and f.show is not None and f.show.episode_count == 14
              and (f.line, f.episode) == (0, 12) and store.by_token(f.token) is f and store.by_token("") is None)

        n, posts, _, _ = run_check(store, p, {"甲": [show("甲", 15)], "乙": [b8]}, post_ok=False)
        check("提醒没发出去：集数不更新，明天再提醒", n == 0 and store.get(1, "甲|2026").count == 14)
        n, posts, _, _ = run_check(store, p, {"甲": [show("甲", 15)], "乙": [b8]})
        check("第二天发出去了", n == 2 and store.get(1, "甲|2026").count == 15)

        n, posts, _, _ = run_check(store, p, {"甲": [show("甲", 10)], "乙": [b8]})
        check("集数变少（资源站换了）：不提醒，重新记数", n == 0 and store.get(1, "甲|2026").count == 10)

        n, posts, _, _ = run_check(store, p, {"甲": [show("甲", 11)]}, fail=("乙",))
        check("某部搜不到 / 资源站挂了：跳过，不影响别的", n == 2 and store.get(1, "乙|2026").count == 8)

        renamed = show("甲（更新版）", 13, key="甲|2026")
        n, posts, _, _ = run_check(store, p, {"甲": [renamed], "乙": [b8]})
        check("按 key 认出改了名的同一部", n == 2 and posts[0][1] == "甲（更新版）")

        hit = store.set_muted(1, wf.followed_in(p, 1, NOW), "甲", True)
        check("追更 关：按片名包含关掉", hit == ["甲（更新版）"] or hit == ["甲"])
        n, posts, searches, _ = run_check(store, p, {"甲": [show("甲", 20)], "乙": [b8]})
        check("关掉的频道不提醒，别的频道照常", n == 1 and posts[0][0] == 2)
        check("关掉存盘了", wf.FollowStore(path).get(1, "甲|2026").muted)
        check("没有匹配的片名：什么也不改", store.set_muted(1, wf.followed_in(p, 1, NOW), "不存在", True) == [])
        store.set_muted(1, wf.followed_in(p, 1, NOW), " 甲 ", False)
        check("追更 开：恢复", not store.get(1, "甲|2026").muted)

        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["follows"].append({"channel_id": "x"})
        path.write_text(json.dumps(raw), encoding="utf-8")
        check("坏的一条跳过", len(wf.FollowStore(path).items) == 3)
        path.write_text("nope", encoding="utf-8")
        check("文件坏了：空", wf.FollowStore(path).items == {})


def test_run_daily():
    now = [at(2026, 12, 27, 10)]
    slept = []
    calls = []

    class Stop(Exception):
        pass

    async def sleep(sec):
        slept.append(sec)
        now[0] += sec
        if len(slept) > 1:
            raise Stop()

    async def fake_check(store, p, search, post, t, sl):
        calls.append(t)
        return 0
    orig = wf.check
    wf.check = fake_check
    try:
        asyncio.run(wf.run_daily(wf.FollowStore(None), ProgressStore(None), None, None, lambda: now[0], sleep))
    except Stop:
        pass
    finally:
        wf.check = orig
    check("每天：睡到 18 点再查", slept[0] == 8 * 3600 and calls == [at(2026, 12, 27, 18)]
          and slept[1] == DAY)


if __name__ == "__main__":
    test_next_check()
    test_names()
    test_candidates()
    test_check()
    test_run_daily()
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    sys.exit(1 if failed else 0)

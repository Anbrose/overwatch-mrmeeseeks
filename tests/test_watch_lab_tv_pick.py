"""绑定的电视遇到绑的频道里开着好几个房间：真实 WatchServer + 真实 Chrome。

运行：python tests/test_watch_lab_tv_pick.py [--headed]
需要和 tests/test_watch_lab_pip.py 一样：playwright、Chrome / Edge、ffmpeg、联网；缺了就 SKIP。约 1 分钟。

场景：
- 频道里开着两个房间，电视打开首页 → 列出两个（最新的在上、焦点在第一个），遥控器 ↓ + 确认 → 进旧的那个，
  不会马上被拉去最新的；
- 电视所在的房间还有手机在看时，频道里又开了一个 → 不跳，弹「又开了一个房间」，确认键（焦点在「去看」）→ 过去；
- 电视所在的房间只剩电视时，频道里又开了一个 → 照旧自动跳过去；
- 频道里只开着一个房间 → 首页照旧自动进去。
"""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from watch_lab import Bench, requirements_or_skip  # noqa: E402

import watch_tvs  # noqa: E402

CLIP_SECONDS = 30
results = []


def check(name, cond, note=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{note}]" if note else ""), flush=True)


async def wait_url(page, room_id, timeout=15000):
    try:
        await page.wait_for_url(f"**/r/{room_id}", timeout=timeout)
        return True
    except Exception:
        return False


async def main(args):
    requirements_or_skip()
    async with Bench({"ep": CLIP_SECONDS}, headed=args.headed) as b:
        tail = b.mount("ep", "/ep")
        await b.start_cdn()
        tvs = watch_tvs.TvDeviceStore(None)
        b.server.tv_devices = tvs
        token, _, pending = tvs.poll(None)
        tvs.claim(pending.code, 1, "客厅电视", 2, "实验")   # Bench.make_room 的房间都开在频道 1

        one = await b.make_room(b.show("只有一个", {"线路1": [tail]}))

        async def as_tv(p):
            await p.add_init_script(f"localStorage.setItem('watchTvDevice', {token!r});"
                                    "localStorage.setItem('watchTvPaired', '1');")
        tv = await b.open_client("电视", b.base + "/", before_goto=as_tv)
        page = tv.page
        check("只开着一个房间：首页照旧自动进去", await wait_url(page, one.room_id))
        b.rooms.close(one.room_id, "test")
        await page.goto(b.base + "/")

        older = await b.make_room(b.show("旧房间", {"线路1": [tail]}))
        await asyncio.sleep(0.05)
        newer = await b.make_room(b.show("新房间", {"线路1": [tail]}))
        await page.wait_for_selector("#pick-list .go", timeout=10000)
        await asyncio.sleep(0.3)
        rows = await page.evaluate("Array.from(document.querySelectorAll('#pick-list .go')).map(b => b.textContent)")
        focus = await page.evaluate("document.activeElement && document.activeElement.textContent")
        head = await page.evaluate("document.getElementById('paired-name').textContent + ' | ' + "
                                   "document.getElementById('pick-head').textContent")
        check("首页写着绑在哪个频道", head == "已绑定：#客厅电视 | 这个频道开着 2 个房间，选一个看", head)
        check("开着两个房间：列出来，最新的在上面", len(rows) == 2 and rows[0].startswith("新房间") and "最新开的" in rows[0]
              and rows[1].startswith("旧房间"), str(rows))
        check("焦点落在第一个", focus and focus.startswith("新房间"), str(focus))
        await asyncio.sleep(3.5)                             # 首页每 3 秒刷新：列表不重画、焦点不丢
        focus = await page.evaluate("document.activeElement && document.activeElement.textContent")
        check("刷新后焦点还在", focus and focus.startswith("新房间"), str(focus))
        check("没有自动进房间", "/r/" not in page.url)
        if args.shot:
            await page.screenshot(path=args.shot)
        await page.keyboard.press("ArrowDown")
        await page.keyboard.press("Enter")
        check("↓ + 确认 → 进旧的那个", await wait_url(page, older.room_id))
        await asyncio.sleep(6)
        check("进了旧房间不会被拉去最新的", page.url.endswith(f"/r/{older.room_id}"))

        phone = await b.open_client("手机", b.host_url(older))
        await phone.click_start()
        await asyncio.sleep(1.0)
        third = await b.make_room(b.show("第三个", {"线路1": [tail]}))
        try:
            await page.wait_for_selector("#tv-prompt:not([hidden])", timeout=12000)
            text = await page.evaluate("document.getElementById('tv-prompt-text').textContent")
            check("这里还有人在看：不跳，弹提示", page.url.endswith(f"/r/{older.room_id}") and "第三个" in text, text)
        except Exception as e:
            check("这里还有人在看：不跳，弹提示", False, str(e)[:120])
        focus = await page.evaluate("document.activeElement && document.activeElement.id")
        check("焦点在「去看」", focus == "tv-prompt-go", str(focus))
        if args.shot:
            await page.screenshot(path=args.shot.replace(".png", "-prompt.png"))
        await page.keyboard.press("Enter")
        check("确认 → 去新房间", await wait_url(page, third.room_id))

        await asyncio.sleep(2.0)
        fourth = await b.make_room(b.show("第四个", {"线路1": [tail]}))
        check("这里只剩电视：频道里又开了一个 → 照旧自动跳过去", await wait_url(page, fourth.room_id, 15000))

        errors = [m for c in (tv, phone) for m in c.console if m.startswith("pageerror")]
        check("页面没有报错", not errors, "; ".join(errors[:3]))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--shot", help="把电视首页列表、房间里的提示截图存到这里（.png）")
    asyncio.run(main(ap.parse_args()))
    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} passed")
    sys.exit(0 if passed == len(results) else 1)

"""一起看房间里换片、片单实测：真实 WatchServer + 真实 Chrome。

运行：python tests/test_watch_lab_queue.py [--headed]
需要和 tests/test_watch_lab_pip.py 一样：playwright、Chrome / Edge、ffmpeg、联网；缺了就 SKIP。约 1 分钟。

场景：
- 房主打开「片单」，搜片名，结果里「加入片单」→ 房主和观众的片单都出现这一部（观众没控制权，
  片单空时看不到按钮，有片后才出现，且没有搜索框和操作按钮）；
- 结果里「现在放」→ 房间换到那一部第 1 集，房间号不变，观众画面标题跟着变；
- 当前这部最后一集播完 → 自动接着放片单第一部，片单清空。
"""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from watch_lab import Bench, requirements_or_skip  # noqa: E402

CLIP_SECONDS = 30
results = []


def check(name, cond, note=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{note}]" if note else ""), flush=True)


async def wait_for(pred, timeout=10.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if pred():
            return True
        await asyncio.sleep(0.1)
    return pred()


class FakeSearch:
    def __init__(self, shows):
        self.shows = shows

    async def search(self, query):
        return [s for s in self.shows if query in s.title] or list(self.shows)


async def text(page, sel):
    return await page.evaluate(f"(document.querySelector({sel!r}) || {{}}).textContent || ''")


async def main(args):
    requirements_or_skip()
    async with Bench({"ep": CLIP_SECONDS}, headed=args.headed) as b:
        tail = b.mount("ep", "/ep")
        await b.start_cdn()
        first = b.show("第一部", {"线路1": [tail] * 2})
        second = b.show("第二部", {"线路1": [tail] * 3})
        third = b.show("第三部", {"线路1": [tail]})
        b.server.vod_search = FakeSearch([second, third])
        room = await b.make_room(first)
        rid = room.room_id
        host = await b.open_client("房主", b.host_url(room))
        viewer = await b.open_client("观众", b.viewer_url(room))
        await host.click_start()
        await viewer.click_start()
        hp, vp = host.page, viewer.page

        hidden = await vp.evaluate("document.getElementById('queue-btn').hidden")
        check("观众（没控制权）、片单空：看不到「片单」按钮", hidden)

        await hp.click("#queue-btn")
        await hp.wait_for_selector("#q-input", state="visible", timeout=5000)
        await hp.fill("#q-input", "部")
        await hp.press("#q-input", "Enter")
        await hp.wait_for_selector("#q-results li", timeout=5000)
        rows = await hp.evaluate("Array.from(document.querySelectorAll('#q-results li .q-title')).map(e => e.textContent)")
        check("搜片：结果列出片名", rows == ["第二部", "第三部"], str(rows))

        await hp.click("#q-results li:nth-child(1) >> text=加入片单")
        ok = await wait_for(lambda: [i.show.title for i in room.queue] == ["第二部"], 5)
        check("「加入片单」→ 房间片单里有这一部", ok)
        await vp.wait_for_function("!document.getElementById('queue-btn').hidden", timeout=5000)
        label = await text(vp, "#queue-btn-label")
        check("观众看到「片单 1」按钮", label == "片单 1", label)
        await vp.click("#queue-btn")
        await asyncio.sleep(0.3)
        v_item = await text(vp, "#q-items li .q-title")
        v_form = await vp.evaluate("document.getElementById('q-form').hidden")
        v_btns = await vp.evaluate("document.querySelectorAll('#q-items button').length")
        check("观众的片单：能看到片名，没有搜索框和操作按钮", "第二部" in v_item and v_form and v_btns == 0,
              f"{v_item!r} form_hidden={v_form} buttons={v_btns}")

        if args.shot:
            await hp.screenshot(path=args.shot)
        await hp.click("#q-results li:nth-child(2) >> text=现在放")
        ok = await wait_for(lambda: room.video.vod is not None and room.video.vod.show.title == "第三部", 20)
        check("「现在放」→ 房间换到第三部，房间号不变", ok and b.rooms.get(rid) is room and room.video.vod.episode == 0)
        try:
            await vp.wait_for_function("document.getElementById('title').textContent.includes('第三部')", timeout=10000)
            check("观众的标题跟着变", True)
        except Exception as e:
            check("观众的标题跟着变", False, str(e)[:120])

        # 第三部只有 1 集：播到快结束，等它播完接片单
        await asyncio.sleep(1.0)
        hv = next(m for m in room.members.values() if m.viewer_id == room.host_id)
        b.rooms.control(rid, hv.viewer_id, "play", room.video.duration - 3)
        def finished():
            b.rooms.tick()        # 正式环境 WatchServer.run 每 5 秒 tick 一次；实验台没有这个循环
            return room.video.vod.show.title == "第二部"
        ok = await wait_for(finished, 30)
        check("最后一集播完 → 自动接着放片单第一部", ok and room.video.vod.episode == 0 and room.playback.playing)
        check("接着放之后片单清空", room.queue == [])
        try:
            await vp.wait_for_function("document.getElementById('title').textContent.includes('第二部')", timeout=10000)
            await vp.wait_for_function("document.getElementById('queue-btn').hidden", timeout=5000)
            check("观众画面换到第二部，片单按钮收起", True)
        except Exception as e:
            check("观众画面换到第二部，片单按钮收起", False, str(e)[:120])

        errors = [m for c in (host, viewer) for m in c.console if m.startswith("pageerror")]
        check("页面没有报错", not errors, "; ".join(errors[:3]))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--shot", help="把房主打开片单后的画面截图存到这里")
    asyncio.run(main(ap.parse_args()))
    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} passed")
    sys.exit(0 if passed == len(results) else 1)

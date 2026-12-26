"""一起看电视遥控器实测：真实 WatchServer + 真实 Chrome，只用方向键、确认键、返回键操作房间页。

运行：python tests/test_watch_lab_remote.py [--headed]
需要和 tests/test_watch_lab_pip.py 一样：playwright、Chrome / Edge、ffmpeg、联网；缺了就 SKIP。约 1 分钟。

场景：
- 没选中按钮时 → 快进 10 秒（房间进度跟着走），← 快退；
- 方向键移到「选集」按确认：面板打开、焦点落在当前这一集；一直按 ↓ 能走到 60 集列表的最下面，
  列表跟着滚动（焦点所在的那一集在列表可见范围里），按确认就换到那一集；
- 「下一集」按钮、返回键关面板；
- 绑定过的电视（localStorage watchTvPaired=1）进房后，服务器把它记成电视。
"""
import argparse
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from watch_lab import Bench, requirements_or_skip  # noqa: E402

CLIP_SECONDS = 120
EPISODES = 60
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


async def focused(page):
    return await page.evaluate("""() => {
      const el = document.activeElement;
      if (!el || el === document.body) return null;
      const eps = document.getElementById('episodes');
      const i = Array.from(eps.children).indexOf(el);
      let visible = null;
      if (i >= 0) {
        const a = el.getBoundingClientRect(), b = eps.getBoundingClientRect();
        visible = a.top >= b.top - 1 && a.bottom <= b.bottom + 1;
      }
      return { id: el.id || null, text: el.textContent.trim(), episode: i, visible };
    }""")


async def main(args):
    requirements_or_skip()
    async with Bench({"ep": CLIP_SECONDS}, headed=args.headed) as b:
        tail = b.mount("ep", "/ep")
        await b.start_cdn()
        show = b.show("遥控器剧", {"线路1": [tail] * EPISODES})
        room = await b.make_room(show)
        host = await b.open_client("房主", b.host_url(room))
        page = host.page
        await host.click_start()
        await page.evaluate("document.activeElement && document.activeElement.blur()")
        await asyncio.sleep(1.0)

        pos0 = room.playback.position_at(room.now(), room.video.duration)
        await page.keyboard.press("ArrowRight")
        ok = await wait_for(lambda: room.playback.position_at(room.now(), room.video.duration) >= pos0 + 9)
        check("没选中按钮：→ 快进 10 秒", ok, f"{pos0:.1f} → {room.playback.position:.1f}")
        pos1 = room.playback.position
        await page.keyboard.press("ArrowLeft")
        ok = await wait_for(lambda: room.playback.position <= pos1 - 9)
        check("← 快退 10 秒", ok, f"{pos1:.1f} → {room.playback.position:.1f}")

        # 用方向键走到「选集」按钮（最多按 10 次）
        for _ in range(10):
            f = await focused(page)
            if f and f["id"] == "ep-btn":
                break
            await page.keyboard.press("ArrowUp" if f else "ArrowDown")
        f = await focused(page)
        check("方向键能走到「选集」", f and f["id"] == "ep-btn", str(f))
        await page.keyboard.press("Enter")
        await asyncio.sleep(0.3)
        f = await focused(page)
        check("面板打开、焦点落在当前这一集", f and f["episode"] == 0, str(f))

        for _ in range(40):
            await page.keyboard.press("ArrowDown")
        f = await focused(page)
        check("一直按 ↓ 能走到列表下面", f and f["episode"] >= EPISODES - 8, str(f))
        check("焦点所在的那一集在列表可见范围里（列表跟着滚）", f and f["visible"] is True, str(f))
        target = f["episode"] if f else -1
        await page.keyboard.press("Enter")
        ok = await wait_for(lambda: room.video.vod.episode == target, 20)
        check("确认键换到那一集", ok, f"room episode {room.video.vod.episode}, wanted {target}")

        await asyncio.sleep(1.0)
        before = room.video.vod.episode
        await page.click("#ep-prev")
        ok = await wait_for(lambda: room.video.vod.episode == before - 1, 20)
        check("「上一集」按钮", ok, f"{before} → {room.video.vod.episode}")

        await page.keyboard.press("Escape")
        await asyncio.sleep(0.3)
        hidden = await page.evaluate("document.getElementById('ep-panel').hidden")
        check("返回键（Esc）关面板", hidden)

        async def as_tv(p):
            await p.add_init_script("localStorage.setItem('watchTvPaired', '1')")
        tv = await b.open_client("电视", b.viewer_url(room), before_goto=as_tv)
        ok = await wait_for(lambda: any(m.tv and m.connections > 0 for m in room.members.values()))
        check("绑定过的电视进房：服务器记成电视", ok)
        label = await host.page.evaluate("document.getElementById('people').textContent")
        check("房间名单里电视带 📺", "📺" in label, label)
        errors = [m for c in (host, tv) for m in c.console if m.startswith("pageerror")]
        check("页面没有报错", not errors, "; ".join(errors[:3]))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true")
    asyncio.run(main(ap.parse_args()))
    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} passed")
    sys.exit(0 if passed == len(results) else 1)

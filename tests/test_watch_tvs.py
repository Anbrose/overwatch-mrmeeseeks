"""一起看：绑定电视测试（watch_tvs、/device、Discord 的「电视」指令）。

运行：python tests/test_watch_tvs.py
不联网。
"""
import asyncio
import json
import os
import sys
import tempfile
import types
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))

import bot  # noqa: E402
import watch_server as ws_mod  # noqa: E402
import watch_tvs as wt  # noqa: E402
from watch_rooms import RoomManager, Video  # noqa: E402

results = []
NS = types.SimpleNamespace


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def yt(title="视频"):
    return Video("youtube", "dQw4w9WgXcQ", 1, title, 100.0, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")


def test_store():
    clock = Clock()
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "tvs.json"
        s = wt.TvDeviceStore(path, clock)
        issued, dev, p = s.poll(None)
        check("新电视：发令牌和 4 位配对码", issued and dev is None and p and len(p.code) == 4 and p.code.isdigit())
        token = issued
        again, _, p2 = s.poll(token)
        check("同一台电视轮询：配对码不变、不再发令牌", again is None and p2.code == p.code)
        check("配对码输错", s.claim("0000" if p.code != "0000" else "1111", 1, "小明") is None)
        tv = s.claim(f" {p.code} ", 1, "小明")
        check("配对：默认叫电视1", tv is not None and tv.name == "电视1" and tv.user_id == 1)
        check("配对码用过就作废", s.claim(p.code, 2, "小红") is None)
        _, dev, p3 = s.poll(token)
        check("配对后轮询拿到设备", dev is not None and dev.id == tv.id and p3 is None)
        raw = path.read_text(encoding="utf-8")
        check("存盘只有令牌摘要", token not in raw and json.loads(raw)["devices"][0]["name"] == "电视1")
        check("重启后还在", wt.TvDeviceStore(path, clock).device(token).id == tv.id)

        t2, _, q = s.poll(None)
        check("第二台默认叫电视2，可以起名", s.claim(q.code, 1, "小明").name == "电视2")
        t3, _, q = s.poll(None)
        check("自己起名", s.claim(q.code, 1, "小明", "  客厅  ").name == "客厅")
        t4, _, q = s.poll(None)
        s.claim(q.code, 1, "小明", "客厅")
        check("同名重新配对替换旧的", [d.name for d in s.for_user(1)] == ["电视1", "电视2", "客厅"]
              and s.device(t3) is None and s.device(t4) is not None)
        check("解绑不存在的", s.remove(1, "卧室") == [] and s.remove(2, "客厅") == [])
        check("解绑一台", [d.name for d in s.remove(1, "电视2")] == ["电视2"] and s.device(t2) is None)
        _, dev, p = s.poll(t2)
        check("被解绑的电视重新显示配对码", dev is None and p is not None)

        clock.t += wt.PAIR_TTL + 1
        _, _, p_new = s.poll(t2)
        check("配对码过期换新", p_new.code != p.code or s.claim(p.code, 1, "x") is None)
        check("过期的码不能用", s.claim(p.code, 1, "x") is None if p_new.code != p.code else True)

        for i in range(wt.MAX_PER_USER):
            _, _, q = s.poll(None)
            s.claim(q.code, 9, "多", f"台{i}")
        _, _, q = s.poll(None)
        try:
            s.claim(q.code, 9, "多")
            ok = False
        except wt.TooManyTvs:
            ok = True
        check("一个人最多 MAX_PER_USER 台，码还能留给别人用", ok and s.claim(q.code, 10, "别人") is not None)
        check("全部解绑", len(s.remove(9, "全部")) == wt.MAX_PER_USER and s.for_user(9) == [])

        check("太短的令牌当作没带", s.poll("short")[0] is not None)
        path.write_text("{oops", encoding="utf-8")
        wt.TvDeviceStore(path, clock)
        check("坏文件挪到一边", not path.exists() and any(n.startswith("tvs.json.bad-") for n in os.listdir(d)))


def test_device_endpoint():
    async def run():
        clock = Clock()
        rooms = RoomManager(clock=clock)
        tvs = wt.TvDeviceStore(None, clock)
        server = ws_mod.WatchServer(rooms, NS(), "127.0.0.1", 0, tv_devices=tvs)
        client = TestClient(TestServer(server.app))
        await client.start_server()
        try:
            r = await client.post("/device", data="not json")
            body = await r.json()
            check("/device 新电视", r.status == 200 and body["paired"] is False and len(body["code"]) == 4
                  and body["device"] and body["expires_in"] == wt.PAIR_TTL
                  and r.headers.get("Cache-Control") == "no-store")
            token = body["device"]
            body = await (await client.post("/device", json={"device": token})).json()
            check("/device 带令牌不再发新的", "device" not in body and body["paired"] is False)
            tvs.claim(body["code"], 42, "小红", "客厅")
            body = await (await client.post("/device", json={"device": token})).json()
            check("/device 绑定了、没房间", body == {"paired": True, "name": "客厅", "owner": "小红", "room": None,
                                                 "rooms": []})
            rooms.create(1, 7, "别人", yt("别人的"))
            a = rooms.create(1, 42, "小红", yt("第一个"))
            clock.t += 10
            b = rooms.create(1, 42, "小红", yt("第二个"))
            rooms.connect(a.room_id, None, None)
            rooms.connect(a.room_id, None, None, tv=True)
            body = await (await client.post("/device", json={"device": token})).json()
            check("/device 给主人最新开的房间", body["room"]["id"] == b.room_id and body["room"]["title"] == "第二个")
            check("/device 列出主人所有还开着的房间（最新的在前，不含别人的），带在场人数（不算电视）",
                  [(x["id"], x["title"], x["live"], x["people"]) for x in body["rooms"]]
                  == [(b.room_id, "第二个", False, 0), (a.room_id, "第一个", False, 1)])
            rooms.close(b.room_id, "test")
            body = await (await client.post("/device", json={"device": token})).json()
            check("/device 最新的结束了就给还开着的", body["room"]["id"] == a.room_id and len(body["rooms"]) == 1)
            r = await client.get("/")
            html = await r.text()
            check("首页有配对区和输房间号", 'id="pair"' in html and 'action="/j"' in html and "/device" in html)
        finally:
            await client.close()

        server = ws_mod.WatchServer(RoomManager(), NS(), "127.0.0.1", 0)
        client = TestClient(TestServer(server.app))
        await client.start_server()
        try:
            check("没配 tv_devices 时 404", (await client.post("/device", json={})).status == 404)
        finally:
            await client.close()
    asyncio.run(run())


class FakeMessage:
    def __init__(self, uid=1, name="小明"):
        self.author = NS(id=uid, display_name=name, bot=False)
        self.channel = NS(id=555)
        self.replies = []

    async def reply(self, content, view=None, allowed_mentions=None):
        self.replies.append(content)


def test_bot_command():
    check("解析：电视 带参数", bot.parse_command("电视 1234 客厅") == ("电视", "1234 客厅"))
    check("解析：tv 不带参数", bot.parse_command("tv") == ("tv", ""))
    check("解析：一起看 电视 还是一起看", bot.parse_command("一起看 电视剧") == ("一起看", "电视剧"))

    b = bot.MeeseeksBot.__new__(bot.MeeseeksBot)
    b.watch_server, b.watch_ui = None, None
    m = FakeMessage()
    asyncio.run(b._tv(m, "1234"))
    check("没启用", m.replies == ["一起看功能没有启用。"])

    tvs = wt.TvDeviceStore(None, Clock())
    b.watch_server = NS(tv_devices=tvs)
    b.watch_ui = NS(public_url="https://watch.example.com")

    def say(arg, uid=1):
        m = FakeMessage(uid)
        asyncio.run(b._tv(m, arg))
        return m.replies[-1]
    check("没绑定时列出：告诉怎么绑", "还没有绑定" in say("") and "https://watch.example.com" in say(""))
    check("格式不对", say("abc").startswith("用法"))
    check("码不对", "没有这个配对码" in say("9999" if tvs.poll(None)[2].code != "9999" else "8888"))
    _, _, p = tvs.poll(None)
    check("绑定", say(f"{p.code} 客厅").startswith("✅ 绑定好了：「客厅」"))
    check("列出", say("") == "你的电视：「客厅」。你开的房间它们会自动进去。" and "还没有绑定" in say("", uid=2))
    check("解绑不带名字", say("解绑").startswith("用法"))
    check("解绑", say("解绑 客厅") == "已解绑：「客厅」" and "还没有绑定" in say(""))


if __name__ == "__main__":
    test_store()
    test_device_endpoint()
    test_bot_command()
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    if failed:
        print("failed:\n  " + "\n  ".join(failed))
    sys.exit(1 if failed else 0)

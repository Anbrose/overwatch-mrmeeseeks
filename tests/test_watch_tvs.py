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
        check("配对码输错", s.claim("0000" if p.code != "0000" else "1111", 100, "客厅电视", 1, "小明") is None)
        tv = s.claim(f" {p.code} ", 100, "客厅电视", 1, "小明")
        check("配对：绑到频道，不起名就叫频道名", tv is not None and tv.name == "客厅电视" and tv.channel_id == 100
              and tv.user_id == 1)
        check("配对码用过就作废", s.claim(p.code, 100, "客厅电视", 2, "小红") is None)
        _, dev, p3 = s.poll(token)
        check("配对后轮询拿到设备", dev is not None and dev.id == tv.id and p3 is None)
        raw = path.read_text(encoding="utf-8")
        check("存盘只有令牌摘要、带频道", token not in raw and json.loads(raw)["devices"][0]["channel_id"] == 100)
        check("重启后还在", wt.TvDeviceStore(path, clock).device(token).channel_id == 100)

        t2, _, q = s.poll(None)
        try:
            s.claim(q.code, 100, "客厅电视", 2, "小红")
            ok = False
        except wt.NameTaken as e:
            ok = e.device.id == tv.id
        check("同频道同名、别人绑的：不能替换，码还留着", ok and s.device(token) is not None and q.code in s._codes)
        t2b = s.claim(q.code, 100, "客厅电视", 2, "小红", "卧室")
        check("起个别的名字就行：一个频道可以绑几台", t2b.name == "卧室"
              and [d.name for d in s.for_channel(100)] == ["客厅电视", "卧室"])
        t3, _, q = s.poll(None)
        s.claim(q.code, 100, "客厅电视", 1, "小明")
        check("自己绑的同名重新配对：替换旧的", s.device(token) is None and s.device(t3) is not None
              and len(s.for_channel(100)) == 2)
        t4, _, q = s.poll(None)
        s.claim(q.code, 100, "客厅电视", 3, "管理员", admin=True)
        check("管理员可以替换别人绑的", s.device(t3) is None and s.device(t4).user_id == 3)
        t5, _, q = s.poll(None)
        s.claim(q.code, 200, "", 1, "小明")
        check("频道名也空就叫电视；别的频道互不影响", s.device(t5).name == "电视" and len(s.for_channel(100)) == 2)

        check("解绑不存在的", s.remove(100, "书房", 1) == ([], []))
        gone, denied = s.remove(100, "卧室", 1)
        check("解绑别人绑的：不行", gone == [] and [d.name for d in denied] == ["卧室"] and s.device(t2) is not None
              and len(s.for_channel(100)) == 2)
        gone, denied = s.remove(100, "卧室", 2)
        check("绑的人自己解绑", [d.name for d in gone] == ["卧室"] and denied == [])
        check("别的频道里同名的不受影响", s.remove(200, "客厅电视", 3, admin=True) == ([], []))
        gone, _ = s.remove(100, "全部", 9, admin=True)
        check("管理员解绑全部", [d.name for d in gone] == ["客厅电视"] and s.for_channel(100) == [])
        _, dev, p = s.poll(t4)
        check("被解绑的电视重新显示配对码", dev is None and p is not None)

        clock.t += wt.PAIR_TTL + 1
        _, _, p_new = s.poll(t4)
        check("配对码过期换新", p_new.code != p.code or s.claim(p.code, 1, "x", 1, "x") is None)

        for i in range(wt.MAX_PER_CHANNEL):
            _, _, q = s.poll(None)
            s.claim(q.code, 300, "多", 9, "多", f"台{i}")
        _, _, q = s.poll(None)
        try:
            s.claim(q.code, 300, "多", 9, "多")
            ok = False
        except wt.TooManyTvs:
            ok = True
        check("一个频道最多 MAX_PER_CHANNEL 台，码还能在别的频道用", ok and s.claim(q.code, 301, "别处", 10, "别人"))
        gone, denied = s.remove(300, "全部", 9)
        check("全部解绑（自己绑的）", len(gone) == wt.MAX_PER_CHANNEL and denied == [] and s.for_channel(300) == [])

        check("太短的令牌当作没带", s.poll("short")[0] is not None)

        # 以前按人绑的（没有 channel_id）：读的时候丢掉，电视回到配对码
        old = Path(d) / "old.json"
        legacy_token = "x" * 32
        old.write_text(json.dumps({"devices": [{"id": "a", "token_hash": wt._hash(legacy_token), "name": "电视1",
                                                "user_id": 5, "user_name": "旧", "paired_at": 1.0}]}),
                       encoding="utf-8")
        s_old = wt.TvDeviceStore(old, clock)
        check("按人绑的旧电视丢掉、要重新配对", s_old.all() == [] and s_old.poll(legacy_token)[2] is not None
              and json.loads(old.read_text(encoding="utf-8"))["devices"] == [])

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
            tvs.claim(body["code"], 1, "客厅电视", 42, "小红", "客厅")
            body = await (await client.post("/device", json={"device": token})).json()
            check("/device 绑定了、没房间", body == {"paired": True, "name": "客厅", "channel": "客厅电视",
                                                 "owner": "小红", "room": None, "rooms": []})
            rooms.create(2, 42, "小红", yt("别的频道的"))
            a = rooms.create(1, 7, "别人", yt("第一个"))
            clock.t += 10
            b = rooms.create(1, 42, "小红", yt("第二个"))
            rooms.create(0, 42, "小红", yt("App 房间"), app_user="u1")
            rooms.connect(a.room_id, None, None)
            rooms.connect(a.room_id, None, None, tv=True)
            body = await (await client.post("/device", json={"device": token})).json()
            check("/device 给频道里最新开的房间", body["room"]["id"] == b.room_id and body["room"]["title"] == "第二个")
            check("/device 列出这个频道所有还开着的房间，谁开的都算（最新的在前，不含别的频道），带在场人数（不算电视）",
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
    def __init__(self, uid=1, name="小明", channel=555, admin=False, guild=True):
        self.author = NS(id=uid, display_name=name, bot=False)
        self.channel = NS(id=channel, name=f"频道{channel}",
                          permissions_for=lambda member: NS(manage_channels=admin))
        self.guild = NS(id=1) if guild else None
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

    def say(arg, uid=1, **kw):
        m = FakeMessage(uid, **kw)
        asyncio.run(b._tv(m, arg))
        return m.replies[-1]
    check("私信里不能绑", "服务器里的频道" in say("1234", guild=False))
    check("没绑定时列出：告诉怎么绑", "还没有绑定" in say("") and "https://watch.example.com" in say(""))
    check("格式不对", say("abc").startswith("用法"))
    check("码不对", "没有这个配对码" in say("9999" if tvs.poll(None)[2].code != "9999" else "8888"))
    _, _, p = tvs.poll(None)
    check("绑定：不起名叫频道名", say(p.code).startswith("✅ 绑定好了：「频道555」")
          and tvs.for_channel(555)[0].channel_name == "频道555")
    _, _, p = tvs.poll(None)
    check("别人用同名绑：提示起个别的名字", "已经有一台叫「频道555」" in say(p.code, uid=2))
    check("起名就行", say(f"{p.code} 卧室", uid=2).startswith("✅ 绑定好了：「卧室」"))
    check("列出这个频道的", say("").startswith("这个频道的电视：「频道555」（小明绑的）、「卧室」（小明绑的）")
          and "还没有绑定" in say("", channel=556))
    check("解绑不带名字", say("解绑").startswith("用法"))
    check("解绑别人绑的：不行", "不是你绑的" in say("解绑 卧室") and len(tvs.for_channel(555)) == 2)
    check("全部：只解绑自己的，别人的说清楚", say("解绑 全部") == "已解绑：「频道555」\n「卧室」不是你绑的，只有绑它的人或频道管理员能解绑。")
    check("管理员能解绑别人的", say("解绑 卧室", admin=True) == "已解绑：「卧室」" and tvs.for_channel(555) == [])
    check("解绑没有的", "这个频道没有叫「书房」" in say("解绑 书房"))


if __name__ == "__main__":
    test_store()
    test_device_endpoint()
    test_bot_command()
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    if failed:
        print("failed:\n  " + "\n  ".join(failed))
    sys.exit(1 if failed else 0)

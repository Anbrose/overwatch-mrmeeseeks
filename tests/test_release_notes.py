"""版本更新私信（release_notes）：更新说明文件、收件人名单、每版每人只发一次、退订，以及 bot 里的接线。

运行：python tests/test_release_notes.py
不联网，不连 Discord。
"""
import asyncio
import json
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))

import release_notes as rn  # noqa: E402
from release_notes import ContactStore, Release  # noqa: E402

results = []
NS = types.SimpleNamespace


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


def test_repo_notes():
    notes = rn.load_notes()
    check("仓库里的更新说明能读、至少一条", len(notes) >= 1 and all(r.version and r.notes for r in notes))
    check("最新一条的私信不超过 2000 字、带退订说明",
          len(rn.message_text(notes[0])) <= 2000 and "退订" in rn.message_text(notes[0]))
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "n.json"
        for bad in ([{"version": "a", "notes": "x"}, {"version": "a", "notes": "y"}], [{"version": "a"}], {"x": 1},
                    [{"version": " ", "notes": "x"}]):
            p.write_text(json.dumps(bad), encoding="utf-8")
            try:
                rn.load_notes(p)
                ok = False
            except ValueError:
                ok = True
            check(f"坏的更新说明被拒：{json.dumps(bad, ensure_ascii=False)[:40]}", ok)
    long = rn.message_text(Release("v", "字" * 3000))
    check("超长说明截断到 2000 字以内", len(long) <= 2000 and long.endswith(rn.FOOTER))


def test_store():
    t = [100.0]
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "c.json"
        s = ContactStore(path, clock=lambda: t[0])
        check("记下新的人", s.add(11, "小明", "dm") and 11 in s.users)
        t[0] += 1
        s.add(22, "小红", "watch")
        check("重复记不变", not s.add(11, "小明", "dm"))
        check("补来源", s.add(11, "", "watch") and s.users[11]["via"] == ["dm", "watch"] and s.users[11]["name"] == "小明")
        check("App 用户、bool、0 不记", not s.add("app:x", "a", "watch") and not s.add(True, "a", "dm")
              and not s.add(0, "a", "dm"))
        check("add_many 只加新的", s.add_many([(11, "x"), (33, "小刚"), ("app:y", "z")], "watch") == 1)
        check("待发按先认识的在前", s.pending("v1") == [11, 22, 33])
        s.opt_out(22)
        s.mark_sent("v1", 11)
        check("退订的、发过的不再发", s.pending("v1") == [33] and s.pending("v2") == [11, 33])
        s.mark_seeded()
        back = ContactStore(path)
        check("存盘读回", back.users.keys() == {11, 22, 33} and back.opted_out == {22}
              and back.sent == {"v1": {11}} and back.seeded)
        check("订阅回来", back.opt_in(22) and 22 in back.pending("v1"))
        path.write_text("{bad", encoding="utf-8")
        broken = ContactStore(path, clock=lambda: 555)
        check("坏文件挪走、从空开始", broken.users == {} and not broken.seeded
              and (Path(d) / "c.json.bad-555").exists())


def test_announce():
    s = ContactStore(None)
    for uid in (1, 2, 3, 4):
        s.add(uid, f"u{uid}", "dm")
    s.opt_out(4)
    sent, sleeps = [], []

    async def send(uid, text):
        if uid == 2:
            return False
        if uid == 3:
            raise RuntimeError("boom")
        sent.append((uid, text))
        return True

    async def sleep(x):
        sleeps.append(x)
    rel = Release("2026-12-26", "改了点东西")
    ok, failed = asyncio.run(rn.announce(s, rel, send, sleep))
    check("发给没退订的人", [u for u, _ in sent] == [1] and ok == 1 and failed == 2)
    check("私信内容带版本和说明", "2026-12-26" in sent[0][1] and "改了点东西" in sent[0][1])
    check("发信之间有间隔", sleeps == [rn.SEND_INTERVAL] * 2)
    check("发不出去的也记为处理过", s.sent["2026-12-26"] == {1, 2, 3})
    sent.clear()
    check("同一版本再跑一次不重发", asyncio.run(rn.announce(s, rel, send, sleep)) == (0, 0) and sent == [])


def test_ids_in_text():
    text = "💬 **小明** (<@360787835491581952>) in DM: `hi`\n❓ **x** (<@!816586477919404072>) asked"
    check("从汇报里找 <@id>", rn.ids_in_text(text) == [360787835491581952, 816586477919404072]
          and rn.ids_in_text("") == [] and rn.ids_in_text(None) == [])


# ---------------------------------------------------------------- bot 接线
import bot  # noqa: E402
import discord  # noqa: E402


def make_bot(contacts, release=None, report=None):
    cls = type("TestBot", (bot.MeeseeksBot,), {"user": NS(id=999)})    # user 是只读属性
    b = cls.__new__(cls)
    b.contacts, b.release, b._release_task = contacts, release, None
    b.report_channel_id = report
    return b


class FakeMessage:
    def __init__(self, uid=7, name="小明"):
        self.author = NS(id=uid, display_name=name, bot=False)
        self.replies = []

    async def reply(self, content, **kw):
        self.replies.append(content)


def test_bot_subscription():
    c = ContactStore(None)
    b = make_bot(c)
    m = FakeMessage()
    check("parse：退订 / 订阅是指令", bot.parse_command("退订") == ("退订", "退订")
          and bot.parse_command("unsubscribe")[0] == "unsubscribe" and bot.parse_command("订阅")[0] == "订阅")
    asyncio.run(b._subscription(m, False))
    check("退订：记下、回复", 7 in c.opted_out and m.replies == [bot.UNSUBSCRIBED])
    asyncio.run(b._subscription(m, True))
    check("订阅：恢复、记成收件人", 7 not in c.opted_out and 7 in c.users and m.replies[-1] == bot.SUBSCRIBED)
    b._note_contact(NS(id=8, display_name="小红", bot=False), "watch")
    b._note_contact(NS(id=9, display_name="另一个 bot", bot=True), "dm")
    check("开房的人记下、bot 不记", 8 in c.users and c.users[8]["via"] == ["watch"] and 9 not in c.users)
    check("帮助里有退订、不超过 2000 字", "退订" in bot.HELP_TEXT and len(bot.HELP_TEXT) < 2000)


def test_bot_announce_seeds_from_reports():
    c = ContactStore(None)
    c.add(5, "老朋友", "watch")
    rel = Release("v9", "新东西")
    msgs = [NS(author=NS(id=999), content="💬 **a** (<@111111111111111111>) in DM: `x`"),
            NS(author=NS(id=999), content="❓ **b** (<@222222222222222222>) asked in DM:"),
            NS(author=NS(id=123), content="<@333333333333333333> 不是 bot 发的，不算")]

    class Channel:
        def history(self, limit):
            async def gen():
                for x in msgs:
                    yield x
            return gen()
    b = make_bot(c, rel, report=42)
    dms = []

    async def channel(cid):
        return Channel()

    async def dm(uid, text):
        dms.append(uid)
        return True
    b._channel = channel
    b._dm_user = dm

    async def run():
        orig = rn.SEND_INTERVAL
        rn.SEND_INTERVAL = 0
        try:
            await b._announce_release()
        finally:
            rn.SEND_INTERVAL = orig
    asyncio.run(run())
    check("从汇报频道补收件人（只认 bot 自己的汇报）", {111111111111111111, 222222222222222222} <= c.users.keys()
          and 333333333333333333 not in c.users and c.seeded)
    check("新版本私信给所有人", sorted(dms) == sorted([5, 111111111111111111, 222222222222222222]))

    c2 = ContactStore(None)
    b2 = make_bot(c2, rel, report=42)

    async def broken(cid):
        raise discord.HTTPException(NS(status=403, reason="x"), "no access")
    b2._channel = broken
    b2._dm_user = dm
    asyncio.run(b2._announce_release())
    check("汇报频道读不了：下次启动再补", not c2.seeded)


def test_seed_contacts():
    from watch_requests import KIND_NO_RESULTS, RequestStore
    from watch_rooms import RoomManager, Video
    from watch_tvs import TvDeviceStore
    with tempfile.TemporaryDirectory() as d:
        state = Path(d)
        (state / "qa_log.jsonl").write_text(
            json.dumps({"where": "dm", "user_id": 41, "user_name": "问问题的"}) + "\n"
            + json.dumps({"where": "guild", "user_id": 42, "user_name": "频道里问的"}) + "\nnot json\n", encoding="utf-8")
        reqs = RequestStore(None)
        reqs.add("老友记", KIND_NO_RESULTS, 51, "求片的", 1)
        reqs.add("老友记", KIND_NO_RESULTS, "app:u1", "App 用户", 0)
        tvs = TvDeviceStore(None)
        _, _, pending = tvs.poll(None)
        tvs.claim(pending.code, 900, "电视频道", 61, "绑电视的")
        rooms = RoomManager()
        rooms.create(1, 71, "开房的", Video("youtube", "x", 1, "t", None, "https://youtu.be/x"))
        rooms.create(0, 0, "App", Video("youtube", "y", 1, "t", None, "https://youtu.be/y"), app_user="u2")
        c = ContactStore(None)
        bot.seed_contacts(c, state, reqs, tvs, rooms)
        check("从记录里补：私信问答、求片、电视、开着的房间",
              set(c.users) == {41, 51, 61, 71} and c.users[41]["via"] == ["dm"] and c.users[71]["via"] == ["watch"])
        bot.seed_contacts(ContactStore(None), state)
        check("没有一起看也能跑", True)


if __name__ == "__main__":
    import logging
    logging.disable(logging.CRITICAL)
    test_repo_notes()
    test_store()
    test_announce()
    test_ids_in_text()
    test_bot_subscription()
    test_bot_announce_seeds_from_reports()
    test_seed_contacts()
    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} passed")
    sys.exit(0 if passed == len(results) else 1)

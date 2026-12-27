"""约片、追更在 bot 里的流程（假 Discord）：指令、选单、按钮、到点提醒和开房、追更提醒的「开房看新一集」。
运行：python tests/test_watch_plans_bot.py"""
import asyncio
import os
import sys
import time
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discord  # noqa: E402

import bot  # noqa: E402
import test_watch_bot as tb  # noqa: E402
import watch_ui as wui  # noqa: E402
from watch_follow import FollowStore  # noqa: E402
from watch_progress import Progress, ProgressStore  # noqa: E402
from watch_schedule import LATE_LIMIT, REMIND_BEFORE, ScheduleStore  # noqa: E402

results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


class FakeChannel:
    def __init__(self, cid=555):
        self.id = cid
        self.sent, self.edited = [], []
        self.fail = False

    async def send(self, content, reference=None, view=None, allowed_mentions=None):
        if self.fail:
            raise discord.HTTPException(NS(status=500, reason="x"), "down")
        self.sent.append(NS(content=content, reference=reference, view=view, mentions=allowed_mentions))
        return NS(id=8000 + len(self.sent))

    def get_partial_message(self, mid):
        async def edit(**kw):
            self.edited.append((mid, kw))
        return NS(edit=edit)


def setup(progress=None, shows=None):
    ui, rooms, clock, edits = tb.make_ui()
    ws = tb.FakeWatchServer()
    b = tb.make_bot(ui, tb.FakeSources(tb.yt()), tb.FakeVodSearch([tb.show()] if shows is None else shows), ws,
                    progress or ProgressStore(None))
    b.schedules = ScheduleStore(None)
    b.follows = FollowStore(None)
    ui.create_schedule = b._create_schedule
    ui.create_vod_room = b._create_vod_room
    ch = FakeChannel()

    async def get_channel(cid):
        return ch
    b._channel = get_channel
    bot_edits = []

    async def edit_watch(cid, mid, text, view):
        bot_edits.append((cid, mid, text, view))
    b.edit_watch = edit_watch
    return b, ui, rooms, ws, ch, bot_edits, edits


def button_interaction(uid, name="x"):
    out = NS(edited=None, sent=None, followups=[])

    async def edit_message(content=None, view=None, allowed_mentions=None):
        out.edited = (content, view)

    async def send_message(content, ephemeral=False):
        out.sent = (content, ephemeral)

    async def followup_send(content, ephemeral=False):
        out.followups.append((content, ephemeral))

    async def defer(ephemeral=False, thinking=False):
        out.deferred = True
    user = NS(id=uid, display_name=name, bot=False, sent=[])

    async def dm(content):
        user.sent.append(content)
    user.send = dm
    it = NS(user=user, response=NS(edit_message=edit_message, send_message=send_message, defer=defer),
            followup=NS(send=followup_send), message=NS(id=4242), channel_id=555)
    return it, out


def test_schedule_command_and_pick():
    b, ui, rooms, ws, ch, bot_edits, edits = setup()
    msg = tb.FakeMessage(uid=42, name="小红")
    msg.author.mention = "<@42>"
    check("parse：约 / schedule 带参数", bot.parse_command("约 今晚8点 X") == ("约", "今晚8点 X")
          and bot.parse_command("schedule") == ("schedule", ""))
    asyncio.run(b._schedule(msg, ""))
    check("约（没参数）：没有约定时回用法", "还没有约定" in msg.replies[-1][0] and "用法" in msg.replies[-1][0])
    asyncio.run(b._schedule(msg, "绝命毒师"))
    check("开头不是时间：回用法", msg.replies[-1][0] == bot.SCHEDULE_USAGE)
    asyncio.run(b._schedule(msg, "明天25点 绝命毒师"))
    check("时间看不懂：回原因 + 用法", "看不懂" in msg.replies[-1][0] and "用法" in msg.replies[-1][0])
    asyncio.run(b._schedule(msg, "明天20:00"))
    check("没写片名：回用法", msg.replies[-1][0] == bot.SCHEDULE_USAGE)

    n = len(msg.replies)
    asyncio.run(b._schedule(msg, "明天20:00 绝命毒师"))
    header, view, _ = msg.replies[n]
    check("约片：搜片名后发选单，标题写明约的时间", header.startswith("📅 约 明天 20:00（悉尼时间）看哪一部？")
          and b.vod_search.calls[-1] == "绝命毒师" and view is not None)
    tok = view.children[0].item.custom_id.split(":")[-1]
    p = ui.pending[tok]
    check("选单记着约的时刻", p.schedule_at is not None and p.schedule_at > time.time())

    async def pick(uid):
        it, sent = tb.make_pick_interaction(uid)
        await ui.on_pick(it, tok)
        return sent
    asyncio.run(pick(42))
    items = b.schedules.in_channel(555)
    s = items[0] if items else None
    check("选中后不开房，记下约定（发起人自动报名）", rooms.active() == [] and s is not None and s.attendees == [42]
          and s.show.title == "绝命毒师 第一季" and s.message_id == 7000 + n + 1 and s.creator_name == "小红")
    mid, kw = ch.edited[-1]
    check("选单消息改成约定消息：时间、片名、要来的人、两个按钮",
          mid == s.message_id and "**明天 20:00**（悉尼时间）一起看 **绝命毒师 第一季**" in kw["content"]
          and "<@42>" in kw["content"] and [c.item.custom_id for c in kw["view"].children]
          == [f"watch:sched:join:{s.sched_id}", f"watch:sched:cancel:{s.sched_id}"]
          and kw["allowed_mentions"].users is False)

    it, out = button_interaction(7, "小刚")
    asyncio.run(b.on_schedule(it, "join", s.sched_id))
    check("别人点我要来：报名、消息更新、悄悄告诉他", s.attendees == [42, 7] and "<@7>" in out.edited[0]
          and out.followups == [("好，开始前 5 分钟会 @ 你", True)])
    it, out = button_interaction(7)
    asyncio.run(b.on_schedule(it, "join", s.sched_id))
    check("再点：取消报名", s.attendees == [42] and out.followups == [("已取消报名", True)])
    it, out = button_interaction(7)
    asyncio.run(b.on_schedule(it, "cancel", s.sched_id))
    check("别人不能取消约定", out.sent == ("只有发起人能取消约定", True) and b.schedules.get(s.sched_id) is s)

    asyncio.run(b._schedule(msg, ""))
    check("约：列出这里的约定", "明天 20:00" in msg.replies[-1][0] and "1 人要来" in msg.replies[-1][0])

    it, out = button_interaction(42)
    asyncio.run(b.on_schedule(it, "cancel", s.sched_id))
    check("发起人取消：约定删掉、消息写已取消、去掉按钮", b.schedules.get(s.sched_id) is None
          and "已取消" in out.edited[0] and out.edited[1] is None)
    it, out = button_interaction(7)
    asyncio.run(b.on_schedule(it, "join", s.sched_id))
    check("取消后再点：提示已经没了", out.sent == ("这个约定已经开始或者取消了", True))

    for i in range(5):
        b.schedules.add(555, 1, "x", tb.show(), time.time() + 3600 + i)
    asyncio.run(b._schedule(msg, "明天20:00 绝命毒师"))
    check("满 5 个不再约", "已经有 5 个约定" in msg.replies[-1][0])


def test_schedule_tick_and_open():
    prog = ProgressStore(None)
    prog.record(555, "k1", Progress("绝命毒师 第一季", 2, 300.0, 10.0))
    b, ui, rooms, ws, ch, bot_edits, edits = setup(prog)
    user = NS(id=42, sent=[])

    async def dm(content):
        user.sent.append(content)
    user.send = dm
    b.get_user = lambda uid: user if uid == 42 else None
    now = time.time()
    s = b.schedules.add(555, 42, "小红", tb.show(), now + 3600)
    b.schedules.toggle(s.sched_id, 7)
    b.schedules.set_message(s.sched_id, 3333)

    asyncio.run(b._schedule_tick(now))
    check("还早：什么都不发", ch.sent == [])
    asyncio.run(b._schedule_tick(now + 3600 - REMIND_BEFORE + 1))
    m = ch.sent[-1]
    check("开始前 5 分钟：@ 要来的人，回复在约定消息下", len(ch.sent) == 1 and "5 分钟后一起看" in m.content
          and "<@42>" in m.content and "<@7>" in m.content and m.mentions.users is True
          and m.reference.message_id == 3333)
    asyncio.run(b._schedule_tick(now + 3600 - 60))
    check("只提醒一次", len(ch.sent) == 1)

    async def at_time():
        await b._schedule_tick(now + 3601)
        await asyncio.gather(*list(b._plan_tasks or []))
    asyncio.run(at_time())
    room = rooms.active()[0] if rooms.active() else None
    check("到点：以发起人名义开房（电视跟着发起人进来）", room is not None and room.creator_id == 42
          and room.channel_id == 555 and b.schedules.get(s.sched_id) is None)
    check("看过的剧：开在上次那一集、停在上次的位置", room is not None and room.video.vod.episode == 2
          and room.playback.position == 300.0 and not room.playback.playing)
    card, start = ch.sent[1], ch.sent[2]
    check("发房间卡片（记下）、@ 要来的人说开始了", card.content.startswith("🎬 **一起看**") and card.view is not None
          and room.message_id == card_id(card, ch) and ui.cards.all() == [(555, room.message_id)]
          and "开始了" in start.content and "<@7>" in start.content and start.mentions.users is True)
    check("房主链接私信给发起人", user.sent == [wui.host_link_text(tb.PUBLIC, room)])
    check("约定消息改成已开房", bot_edits[-1][1] == 3333 and "已开房" in bot_edits[-1][2])

    # bot 停机错过了很久
    late = b.schedules.add(555, 42, "小红", tb.show(), now + 100)
    late.message_id = 3334
    asyncio.run(b._schedule_tick(now + 100 + LATE_LIMIT + 1))
    check("错过太久：不开房，消息写错过了", b.schedules.get(late.sched_id) is None and len(rooms.active()) == 1
          and "错过了" in bot_edits[-1][2])

    # 开房失败
    b2, ui2, rooms2, ws2, ch2, edits2, _ = setup()
    from vod_playlist import PlaylistError
    ws2.error = PlaylistError("没有能播的线路", "都放不了")
    b2.get_user = lambda uid: user
    s2 = b2.schedules.add(555, 42, "小红", tb.show(), now + 10)
    s2.message_id = 3335

    async def fail_open():
        await b2._schedule_tick(now + 11)
        await asyncio.gather(*list(b2._plan_tasks or []))
    asyncio.run(fail_open())
    check("开房失败：频道里说明原因，约定消息也写上", rooms2.active() == [] and "没开成" in ch2.sent[-1].content
          and "开房失败" in edits2[-1][2])


def card_id(card, ch):
    return 8000 + ch.sent.index(card) + 1


def test_follow_command_and_button():
    prog = ProgressStore(None)
    now = time.time()
    prog.record(555, "k1", Progress("绝命毒师 第一季", 2, 300.0, now - 86400))
    prog.record(555, "old", Progress("老剧", 0, 300.0, now - 40 * 86400))
    b, ui, rooms, ws, ch, bot_edits, edits = setup(prog)
    msg = tb.FakeMessage(uid=42)
    asyncio.run(b._follow(msg, ""))
    check("追更：列出近 30 天看过的", "绝命毒师 第一季" in msg.replies[-1][0] and "老剧" not in msg.replies[-1][0])
    asyncio.run(b._follow(msg, "关 绝命"))
    check("追更 关：关掉", "不再提醒" in msg.replies[-1][0] and b.follows.get(555, "k1").muted)
    asyncio.run(b._follow(msg, ""))
    check("列表里标着已关", "（已关）" in msg.replies[-1][0])
    asyncio.run(b._follow(msg, "开 绝命毒师"))
    check("追更 开：恢复", "会在这里提醒" in msg.replies[-1][0] and not b.follows.get(555, "k1").muted)
    asyncio.run(b._follow(msg, "关 没有这部"))
    check("没有匹配的：说明", "没有一起看过片名里带「没有这部」" in msg.replies[-1][0])
    asyncio.run(b._follow(msg, "关"))
    check("关后面没片名：回用法", msg.replies[-1][0] == bot.FOLLOW_USAGE)
    msg2 = tb.FakeMessage(uid=42, channel_id=999)
    asyncio.run(b._follow(msg2, ""))
    check("没看过剧的频道：说明", "还没有一起看过剧" in msg2.replies[-1][0])

    # 提醒消息 + 按钮
    f = b.follows.ensure(555, "k1", "绝命毒师 第一季")
    f.token, f.show, f.line, f.episode = "tok123456", tb.show(eps=9), 0, 7

    async def wait_ready():
        return None
    b.wait_until_ready = wait_ready
    ok = asyncio.run(b._post_follow(f, f.show, 7, 9))
    m = ch.sent[-1]
    check("追更提醒：片名、新集、开房按钮，不 @ 人", ok and "**绝命毒师 第一季** 更新了：第 8–9 集" in m.content
          and m.view.children[0].item.custom_id == "watch:follow:tok123456" and m.mentions.users is False)
    ch.fail = True
    check("发不出去返回 False（明天再试）", asyncio.run(b._post_follow(f, f.show, 7, 9)) is False)
    ch.fail = False

    it, out = button_interaction(7, "小刚")
    asyncio.run(b.on_follow(it, "tok123456"))
    room = rooms.active()[0] if rooms.active() else None
    check("点开房看新一集：开在第一集新集，点的人当房主", room is not None and room.video.vod.episode == 7
          and room.creator_id == 7 and ws.prepared[-1][1] == 7)
    check("卡片发在提醒下面，房主链接悄悄给他", room.message_id == 8000 + len(ch.sent)
          and ch.sent[-1].reference.message_id == 4242
          and out.followups == [(wui.host_link_text(tb.PUBLIC, room), True)])
    it, out = button_interaction(8)
    asyncio.run(b.on_follow(it, "tok123456"))
    check("已经有房间了：给链接，不重复开", len(rooms.active()) == 1 and room.room_id in out.sent[0] and out.sent[1])
    it, out = button_interaction(8)
    asyncio.run(b.on_follow(it, "nope00000"))
    check("失效的按钮：提示用一起看", out.sent == (bot.FOLLOW_GONE, True))


def test_help_mentions():
    check("一起看 帮助里有约片和追更", "`@mrmeeseeks 约 <时间> <片名>`" in bot.WATCH_HELP_TEXT
          and "`@mrmeeseeks 追更`" in bot.WATCH_HELP_TEXT and len(bot.WATCH_HELP_TEXT) < 2000)


if __name__ == "__main__":
    test_schedule_command_and_pick()
    test_schedule_tick_and_open()
    test_follow_command_and_button()
    test_help_mentions()
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    sys.exit(1 if failed else 0)

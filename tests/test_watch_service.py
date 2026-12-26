"""一起看的服务层（watch_service）：搜索缓存和过期、续看进度按频道、开 vod / tv 房间和出错时的错误码。
用假的资源站、假的 WatchServer，不联网、不连 Discord。

运行：python tests/test_watch_service.py
"""
import asyncio
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))

from tv_channels import Candidate, Channel, Match  # noqa: E402
from vod_playlist import PlaylistError  # noqa: E402
from vod_search import Episode, Line, SearchUnavailable, Show  # noqa: E402
from watch_progress import Progress, ProgressStore  # noqa: E402
from watch_rooms import RoomManager, TvInfo, Video, VodInfo, tv_video, vod_video  # noqa: E402
from watch_server import TvUnavailable  # noqa: E402
from watch_sources import VideoUnavailable  # noqa: E402
import watch_service as wsvc  # noqa: E402
from watch_service import Creator, SearchResult, ServiceError, WatchService  # noqa: E402

results = []
NS = types.SimpleNamespace


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


def show(title="绝命毒师 第一季", key="k1", eps=3):
    lines = [Line("量子", [Episode(f"第{i + 1}集", f"https://a.example.com/{i}.m3u8") for i in range(eps)])]
    return Show(key, title, 2008, "欧美剧", lines)


def chan(name="湖南卫视"):
    return Channel(name, name, [Candidate("https://tv.example.com/a.m3u8", None, 0, False, True)])


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeVodSearch:
    def __init__(self, shows=None, error=None):
        self.shows, self.error, self.calls = shows or [], error, []

    async def search(self, query):
        self.calls.append(query)
        if self.error:
            raise self.error
        return self.shows


class FakeTable:
    def __init__(self, exact=None, partial=None):
        self.exact, self.partial, self.calls = exact, partial or [], []

    def match(self, query):
        self.calls.append(query)
        return Match(self.exact, list(self.partial))


class FakeServer:
    def __init__(self, vod_error=None, tv_error=None):
        self.vod_error, self.tv_error = vod_error, tv_error
        self.prepared, self.attached, self.tv_prepared = [], [], []

    async def prepare_vod(self, show, episode, start_line=0, resume=None):
        self.prepared.append((show, episode, resume))
        if self.vod_error:
            raise self.vod_error
        return vod_video(VodInfo(show, episode, 0, resume), 2400.0), NS(duration=2400.0)

    def attach_playlist(self, room, playlist):
        self.attached.append((room.room_id, playlist))

    async def prepare_tv(self, channel, order=None, start=0, bad=frozenset()):
        self.tv_prepared.append(channel)
        if self.tv_error:
            raise self.tv_error
        return tv_video(TvInfo(channel, channel.ordered(), 0))


class FakeSources:
    def __init__(self, video=None, error=None):
        self.video, self.error = video, error

    async def resolve(self, text):
        if self.error:
            raise self.error
        return self.video


def make(shows=None, server=None, progress=None, table=None, clock=None, max_tv=2, max_bili=2, sources=None,
         vod=True):
    rooms = RoomManager(max_bili_rooms=max_bili, max_tv_rooms=max_tv)
    server = server or FakeServer()
    vs = FakeVodSearch([show()] if shows is None else shows) if vod else None
    svc = WatchService(rooms, server, sources, vs, table, progress, None, clock=clock or Clock())
    return svc, rooms, server, vs


def err(coro_or_fn):
    try:
        r = coro_or_fn()
        if asyncio.iscoroutine(r):
            asyncio.run(r)
    except ServiceError as e:
        return e
    return None


def test_search_caches_and_expires():
    clock = Clock()
    svc, *_ = make(clock=clock)
    res = asyncio.run(svc.search("绝命毒师", 5))
    check("search 返回 SearchResult", isinstance(res, SearchResult) and res.query == "绝命毒师"
          and [s.key for s in res.shows] == ["k1"] and res.channels == [])
    check("token 能取回", svc.get_search(res.token) is res)
    clock.t += 601
    e = err(lambda: svc.get_search(res.token))
    check("601 秒后过期", e is not None and e.code == "search_expired" and e.status == 410
          and e.message == "搜索结果已过期，请重新搜索")
    e = err(lambda: svc.get_search("nosuchtoken"))
    check("不存在的 token 也是过期", e is not None and e.code == "search_expired")
    check("SEARCH_TTL", wsvc.SEARCH_TTL == 600)
    svc, *_ = make(shows=[])
    res = asyncio.run(svc.search("不存在", 5))
    check("没有影视也没有台：空结果不抛错", res.shows == [] and res.channels == [] and svc.get_search(res.token) is res)


def test_search_seen_uses_channel():
    prog = ProgressStore(None)
    p = Progress("绝命毒师 第一季", 1, 300.0, 1.0)
    prog.record(5, "k1", p)
    svc, *_ = make(shows=[show(), show(key="k2", title="别的")], progress=prog)
    r5 = asyncio.run(svc.search("绝命毒师", 5))
    r6 = asyncio.run(svc.search("绝命毒师", 6))
    check("频道 5 有进度", r5.seen == {"k1": p})
    check("频道 6 没有", r6.seen == {})


def test_search_seen_app_scope_and_creator():
    prog = ProgressStore(None)
    p = Progress("绝命毒师 第一季", 1, 300.0, 1.0)
    prog.record("app:u1", "k1", p)
    svc, rooms, server, _ = make(progress=prog)
    r = asyncio.run(svc.search("绝命毒师", "app:u1"))
    check("search by app scope sees app progress", r.seen == {"k1": p})
    check("Creator.progress_scope rules", wsvc.Creator(0, 0, "n", "u1").progress_scope == "app:u1"
          and wsvc.Creator(5, 1, "n", "u1").progress_scope == 5 and wsvc.Creator(5, 1, "n").progress_scope == 5)
    room = asyncio.run(svc.create_vod(r.shows[0], wsvc.Creator(0, 0, "n", "u1")))
    check("create_vod resume uses app scope", server.prepared[-1][2] == p and room.app_user == "u1")


def test_search_errors():
    svc, *_ = make(vod=False)
    e = err(lambda: svc.search("绝命毒师", 5))
    check("没启用搜索", e is not None and e.code == "search_off" and e.status == 503 and e.message == "按片名搜索没有启用")
    res = asyncio.run(svc.search("湖南", 5, [chan()]))
    check("没启用搜索但有台：只给台", res.shows == [] and [c.name for c in res.channels] == ["湖南卫视"])
    svc, *_ = make(shows=[])
    svc.vod_search.error = SearchUnavailable()
    e = err(lambda: svc.search("绝命毒师", 5))
    check("资源站不可用", e is not None and e.code == "search_unavailable" and e.status == 503
          and e.message == "资源站暂时无法访问，请稍后再试")
    res = asyncio.run(svc.search("湖南", 5, [chan()]))
    check("资源站不可用但有台", res.shows == [] and len(res.channels) == 1)
    e = err(lambda: svc.search("x" * 51, 5))
    check("太长是 bad_request", e is not None and e.code == "bad_request" and e.status == 400 and e.message == "请求不对")
    e = err(lambda: svc.search("", 5))
    check("空查询是 bad_request", e is not None and e.code == "bad_request")


def test_match_tv():
    table = FakeTable(exact=chan())
    svc, *_ = make(table=table)
    check("不足 2 个字不查台", svc.match_tv("湖") is None and table.calls == [])
    m = svc.match_tv("湖南")
    check("查台", m is not None and m.exact.name == "湖南卫视" and table.calls == ["湖南"])
    svc, *_ = make(table=None)
    check("没有台表", svc.match_tv("湖南") is None)


def test_create_vod_app_room():
    prog = ProgressStore(None)
    p = Progress("绝命毒师 第一季", 1, 300.0, 1.0)
    prog.record(5, "k1", p)
    svc, rooms, server, _ = make(progress=prog)
    room = asyncio.run(svc.create_vod(show(), Creator(5, 7, "小明", "u1")))
    check("app 房间", room.app_user == "u1" and room.channel_id == 5 and room.creator_id == 7
          and room.creator_name == "小明" and room.video.source == "vod")
    check("挂上 playlist", server.attached == [(room.room_id, server.attached[0][1])] and len(server.attached) == 1)
    check("续看快照按频道", server.prepared[0][2] == p and room.video.vod.resume == p)
    room2 = asyncio.run(svc.create_vod(show(), Creator(6, 7, "小明")))
    check("Discord 房间 app_user 为空、别的频道没有进度", room2.app_user is None and server.prepared[1][2] is None)


def test_create_vod_playlist_failed():
    pe = PlaylistError("这一集暂时没有能播的片源", "量子: HTTP 404")
    svc, rooms, server, _ = make(server=FakeServer(vod_error=pe))
    e = err(lambda: svc.create_vod(show(), Creator(5, 7, "小明", "u1")))
    check("playlist_failed", e is not None and e.code == "playlist_failed" and e.status == 502 and e.message == pe.text)
    check("没有留下房间", rooms.rooms == {} and server.attached == [])


def test_create_tv_full():
    svc, rooms, server, _ = make(max_tv=0)
    e = err(lambda: svc.create_tv(chan(), Creator(5, 7, "小明", "u1")))
    check("tv_full", e is not None and e.code == "tv_full" and e.status == 409
          and e.message == "直播房间已满（最多 0 个），请稍后再试")
    check("没有探测", server.tv_prepared == [])


def test_create_tv():
    svc, rooms, server, _ = make()
    room = asyncio.run(svc.create_tv(chan(), Creator(5, 7, "小明", "u1")))
    check("建 tv 房间", room.video.source == "tv" and room.app_user == "u1" and server.tv_prepared == [chan()])
    svc, rooms, server, _ = make(server=FakeServer(tv_error=TvUnavailable()))
    e = err(lambda: svc.create_tv(chan(), Creator(5, 7, "小明")))
    check("tv_unavailable", e is not None and e.code == "tv_unavailable" and e.status == 502
          and e.message == "这个台暂时没有能播的源" and rooms.rooms == {})


def test_create_link():
    bili = Video("bilibili", "BV1xx411c7mD", 1, "B站视频", 100.0, "https://www.bilibili.com/video/BV1xx411c7mD?p=1")
    svc, rooms, *_ = make(sources=FakeSources(bili), max_bili=1)
    room = asyncio.run(svc.create_link("https://www.bilibili.com/video/BV1xx411c7mD", Creator(5, 7, "小明")))
    check("链接开房", room.video.source == "bilibili" and room.channel_id == 5)
    e = err(lambda: svc.create_link("https://www.bilibili.com/video/BV1xx411c7mD", Creator(5, 7, "小明")))
    check("rooms_full 用 bot 原文案", e is not None and e.code == "rooms_full" and e.status == 409
          and e.message == "B 站房间已满（最多 1 个），请稍后再试或换 YouTube 视频")
    svc, *_ = make(sources=FakeSources(error=VideoUnavailable("这个视频在海外服务器上无法播放")))
    e = err(lambda: svc.create_link("x", Creator(5, 7, "小明")))
    check("link_unavailable", e is not None and e.code == "link_unavailable" and e.status == 422
          and e.message == "这个视频在海外服务器上无法播放")


def test_add_request():
    from watch_requests import KIND_NO_RESULTS, RequestStore
    store = RequestStore(None, limit=2)
    svc = WatchService(RoomManager(), FakeServer(), None, None, None, None, store)
    r = svc.add_request("老友记", KIND_NO_RESULTS, 7, "小明", 5)
    check("add_request 记一条", r.status == "ok" and store.all()[0].query == "老友记" and store.all()[0].channel_id == 5)
    e = err(lambda: svc.add_request("", KIND_NO_RESULTS, 7, "小明", 5))
    check("空片名 bad_request", e is not None and e.code == "bad_request")


def test_continue_vod():
    prog = ProgressStore(None)
    prog.record(5, "k1", Progress("绝命毒师 第一季", 1, 300.0, 10.0))
    prog.record(5, "k2", Progress("老友记 第一季", 2, 100.0, 20.0))
    prog.record(6, "k3", Progress("别的频道的剧", 0, 90.0, 30.0))
    shows = [show("老友记 第一季", "k2", eps=5), show("绝命毒师 第一季", "k1")]
    svc, rooms, server, vs = make(shows=shows, progress=prog)
    room, p = asyncio.run(svc.continue_vod(Creator(5, 7, "小明")))
    check("继续：频道里最近看的一部", p.title == "老友记 第一季" and vs.calls[-1] == "老友记 第一季")
    check("继续：开在上次那一集", room.video.vod.show.key == "k2" and room.video.vod.episode == 2
          and server.prepared[-1][1] == 2 and room.video.vod.resume == p)
    check("继续：停在上次的位置、暂停", not room.playback.playing and room.playback.position == 100.0)
    check("继续：挂上 playlist、开房的人", server.attached[-1][0] == room.room_id and room.creator_id == 7)
    room2, p2 = asyncio.run(svc.continue_vod(Creator(5, 7, "小明"), "绝命"))
    check("继续 <片名>：按片名找", p2.title == "绝命毒师 第一季" and room2.video.vod.episode == 1
          and room2.playback.position == 300.0)
    e = err(lambda: svc.continue_vod(Creator(9, 7, "小明")))
    check("没看过：no_progress", e is not None and e.code == "no_progress" and "还没有" in e.message)
    e = err(lambda: svc.continue_vod(Creator(5, 7, "小明"), "不存在"))
    check("片名对不上：no_progress，带片名", e is not None and e.code == "no_progress" and "不存在" in e.message)
    svc2, *_ = make(shows=[show("别的", "zz")], progress=prog)
    e = err(lambda: svc2.continue_vod(Creator(5, 7, "小明")))
    check("资源站上没了：show_gone", e is not None and e.code == "show_gone" and "老友记" in e.message)
    prog.record(5, "k4", Progress("短剧", 7, 50.0, 40.0))
    svc3, _, server3, _ = make(shows=[show("短剧", "k4", eps=3)], progress=prog)
    room3, _ = asyncio.run(svc3.continue_vod(Creator(5, 7, "小明")))
    check("那一集下架了：从第 1 集开头", room3.video.vod.episode == 0 and room3.playback.position == 0.0)
    svc4, *_ = make(progress=prog, vod=False)
    e = err(lambda: svc4.continue_vod(Creator(5, 7, "小明")))
    check("没有资源站：search_off", e is not None and e.code == "search_off")


if __name__ == "__main__":
    test_search_caches_and_expires()
    test_search_seen_uses_channel()
    test_search_seen_app_scope_and_creator()
    test_search_errors()
    test_match_tv()
    test_create_vod_app_room()
    test_create_vod_playlist_failed()
    test_create_tv_full()
    test_create_tv()
    test_create_link()
    test_add_request()
    test_continue_vod()
    passed = sum(r for _, r in results)
    print(f"\n{passed}/{len(results)} passed")
    sys.exit(0 if passed == len(results) else 1)

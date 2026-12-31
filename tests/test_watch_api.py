"""一起看 App 的 HTTP 接口（watch_api）：邀请码换令牌、搜索、开房、查房间、求片、AASA，以及管理后台的 App 用户。
服务层用假的资源站、假的 WatchServer 准备片源（同 test_watch_service），不联网、不连 Discord。

运行：python tests/test_watch_api.py
"""
import asyncio
import base64
import ipaddress
import json
import os
import sys
import types

from aiohttp.test_utils import TestClient, TestServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))

from app_users import AppUserStore  # noqa: E402
from geoip import BLOCKED_MSG, BlockLog, GeoDB  # noqa: E402
from tv_channels import Candidate, Channel, Match  # noqa: E402
from vod_playlist import PlaylistError, rewrite_media  # noqa: E402
from vod_search import Episode, Line, Show  # noqa: E402
from watch_progress import Progress, ProgressStore, seen_text  # noqa: E402
from watch_requests import KIND_NOT_LISTED, RequestStore  # noqa: E402
from watch_rooms import RoomManager, TvInfo, VodInfo, tv_video, vod_video  # noqa: E402
import watch_server as ws_mod  # noqa: E402
import watch_service  # noqa: E402
from watch_api import setup_api  # noqa: E402
from watch_service import WatchService  # noqa: E402

results = []
NS = types.SimpleNamespace
PUBLIC = "https://watch.example.com"
APP_ID = "ABCDE12345.au.com.pigdogie.watch"
DISCORD_ID = 123456789012345678
CHANNEL_ID = 987654321098765432


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


def show(title="绝命毒师 第一季", key="k1", eps=3):
    lines = [Line("量子", [Episode(f"第{i + 1}集", f"https://a.example.com/{i}.m3u8") for i in range(eps)])]
    return Show(key, title, 2008, "欧美剧", lines, pic="https://img.example.com/p.jpg")


def chan(name="湖南卫视"):
    return Channel(name, name, [Candidate("https://tv.example.com/a.m3u8", None, 0, False, True)])


class FakeVodSearch:
    def __init__(self, shows):
        self.shows = shows

    async def search(self, query):
        return self.shows


class FakeTable:
    def __init__(self, exact=None, partial=None):
        self.exact, self.partial = exact, partial or []

    def match(self, query):
        return Match(self.exact, list(self.partial))


class FakePrep:
    """服务层用的 WatchServer 替身：准备 vod / tv 片源。"""

    async def prepare_vod(self, show, episode, start_line=0, resume=None):
        return vod_video(VodInfo(show, episode, 0, resume), 2400.0), NS(duration=2400.0)

    def attach_playlist(self, room, playlist):
        pass

    async def prepare_tv(self, channel, order=None, start=0, bad=frozenset()):
        return tv_video(TvInfo(channel, channel.ordered(), 0))


class Env:
    def __init__(self, client, server, rooms, users, svc, reqs, progress):
        self.client, self.server, self.rooms, self.users = client, server, rooms, users
        self.svc, self.reqs, self.progress = svc, reqs, progress
        self.admin = {"X-Admin-Token": server.admin_token}

    async def new_user(self, name="小明"):
        r = await self.client.post("/admin/api/app-users", headers=self.admin,
                                   json={"name": name, "discord_user_id": str(DISCORD_ID),
                                         "channel_id": str(CHANNEL_ID)})
        return r.status, await r.json()

    async def new_unlinked(self, name="小红"):
        r = await self.client.post("/admin/api/app-users", headers=self.admin, json={"name": name})
        return r.status, await r.json()

    async def login_unlinked(self, name="小红"):
        _, d = await self.new_unlinked(name)
        r = await self.client.post("/api/auth/redeem", json={"code": d["invite_code"]})
        token = (await r.json())["token"]
        return d["user"]["id"], {"Authorization": f"Bearer {token}"}

    async def login(self, name="小明"):
        _, d = await self.new_user(name)
        r = await self.client.post("/api/auth/redeem", json={"code": d["invite_code"]})
        token = (await r.json())["token"]
        return d["user"]["id"], {"Authorization": f"Bearer {token}"}


async def make(apple_app_id=None, reqs=None, table=None, geo=None, blocks=None, shows=None,
               open_access=False):
    rooms = RoomManager()
    users = AppUserStore(None)
    progress = ProgressStore(None)
    reqs = reqs if reqs is not None else RequestStore(None)
    server = ws_mod.WatchServer(rooms, NS(), "127.0.0.1", 0, admin_key="k", app_users=users, geo=geo, blocks=blocks,
                                requests=reqs)
    svc = WatchService(rooms, FakePrep(), None, FakeVodSearch([show()] if shows is None else shows),
                       table if table is not None else FakeTable(), progress, reqs)
    setup_api(server.app, svc, users, PUBLIC, server._geo_block, apple_app_id, open_access=open_access)
    client = TestClient(TestServer(server.app))
    await client.start_server()
    return Env(client, server, rooms, users, svc, reqs, progress)


async def err_of(r):
    try:
        d = await r.json()
    except Exception:
        return r.status, None, None
    return r.status, d.get("error"), d.get("message")


async def test_api_requires_token():
    env = await make()
    try:
        r = await env.client.get("/api/search", params={"q": "绝命毒师"})
        check("没带令牌 search：401 unauthorized", await err_of(r) == (401, "unauthorized", "登录已失效，请重新输入邀请码"))
        for path in ("/api/me", "/api/search?q=x"):
            r = await env.client.get(path, headers={"Authorization": "Bearer nope"})
            check(f"令牌不对 {path}：401", (await err_of(r))[:2] == (401, "unauthorized"))
        r = await env.client.post("/api/rooms", json={"search": "x", "kind": "vod", "index": 0})
        check("没带令牌开房：401", (await err_of(r))[:2] == (401, "unauthorized"))
        r = await env.client.post("/api/requests", json={"query": "x", "kind": "miss"})
        check("没带令牌求片：401", (await err_of(r))[:2] == (401, "unauthorized"))
        r = await env.client.get("/api/me", headers={"Authorization": "Bearer \udcff"})
        check("令牌里有非法字符：401 不是 500", r.status == 401)
    finally:
        await env.client.close()


async def test_api_redeem_and_me():
    env = await make()
    try:
        status, d = await env.new_user()
        check("管理后台新建用户：200，返回 user 和 invite_code", status == 200 and d["user"]["name"] == "小明"
              and len(d["invite_code"]) == 8 and d["user"]["discord_user_id"] == str(DISCORD_ID)
              and d["user"]["channel_id"] == str(CHANNEL_ID) and d["user"]["revoked"] is False)
        r = await env.client.post("/api/auth/redeem", json={"code": d["invite_code"].upper()})
        body = await r.json()
        check("redeem：200 返回 token 和 name", r.status == 200 and body["name"] == "小明" and len(body["token"]) > 20
              and set(body) == {"token", "name"})
        r = await env.client.get("/api/me", headers={"Authorization": f"Bearer {body['token']}"})
        check("/api/me 返回 name", r.status == 200 and await r.json() == {"name": "小明", "guest": False})
        r = await env.client.post("/api/auth/redeem", json={"code": d["invite_code"]})
        check("邀请码只能用一次：400 invalid_code", await err_of(r) == (400, "invalid_code", "邀请码不对或已过期"))

        for bad in ([], "abc", {"code": 123}, {"code": None}, {}):
            r = await env.client.post("/api/auth/redeem", json=bad)
            check(f"redeem 请求体不对 {bad!r}：400 bad_request", (await err_of(r)) == (400, "bad_request", "请求不对"))
        r = await env.client.post("/api/auth/redeem", data=b"not json", headers={"Content-Type": "application/json"})
        check("redeem 不是 JSON：400 bad_request", (await err_of(r))[:2] == (400, "bad_request"))
        r = await env.client.post("/api/auth/redeem", data=b'{"code": "\\ud800abc"}',
                                  headers={"Content-Type": "application/json"})
        check("邀请码含单个代理字符：400 invalid_code 不是 500", (await err_of(r))[:2] == (400, "invalid_code"))

        snap = await (await env.client.get("/admin/api", headers=env.admin)).text()
        d2 = json.loads(snap)
        u = d2["app_users"][0]
        check("后台快照有 app_users，不含令牌和邀请码", set(u) == {"id", "name", "discord_user_id", "channel_id",
                                                               "created_at", "revoked"}
              and body["token"] not in snap and d["invite_code"] not in snap and "token_hash" not in snap)

        r = await env.client.post(f"/admin/api/app-users/{u['id']}/invite", headers=env.admin)
        code2 = (await r.json())["invite_code"]
        check("重新邀请：返回新邀请码", r.status == 200 and len(code2) == 8)
        r = await env.client.post("/api/auth/redeem", json={"code": code2})
        token2 = (await r.json())["token"]
        check("重新兑换：新令牌可用、旧令牌失效",
              (await env.client.get("/api/me", headers={"Authorization": f"Bearer {token2}"})).status == 200
              and (await env.client.get("/api/me", headers={"Authorization": f"Bearer {body['token']}"})).status == 401)

        r = await env.client.post("/admin/api/app-users", json={"name": "x", "discord_user_id": "1", "channel_id": "2"})
        check("后台接口没登录：401", r.status == 401)
        r = await env.client.post("/admin/api/app-users/nope/invite", headers=env.admin)
        check("重新邀请不存在的用户：404", r.status == 404)
        r = await env.client.post("/admin/api/app-users/nope/revoke", headers=env.admin)
        check("作废不存在的用户：404", r.status == 404)
        for bad in ({"name": "", "discord_user_id": "1", "channel_id": "2"},
                    {"name": "x", "discord_user_id": "abc", "channel_id": "2"},
                    {"name": "x", "discord_user_id": "1"}, {"name": 5, "discord_user_id": "1", "channel_id": "2"},
                    {"name": "x", "discord_user_id": True, "channel_id": "2"}, []):
            r = await env.client.post("/admin/api/app-users", headers=env.admin, json=bad)
            check(f"新建用户参数不对 {bad!r}：400", r.status == 400)
        r = await env.client.post("/admin/api/app-users", headers=env.admin,
                                  json={"name": "数字", "discord_user_id": 5, "channel_id": 6})
        check("新建用户 ID 给整数也行", r.status == 200 and (await r.json())["user"]["discord_user_id"] == "5")
    finally:
        await env.client.close()


async def test_api_unlinked_user_flow():
    env = await make()
    try:
        st, d = await env.new_unlinked()
        check("未关联：新建 200，两个 ID 都是 null", st == 200 and d["user"]["discord_user_id"] is None
              and d["user"]["channel_id"] is None)
        r = await env.client.post("/admin/api/app-users", headers=env.admin,
                                  json={"name": "空", "discord_user_id": None, "channel_id": ""})
        check("两个 ID 给 null / 空串也算未关联", r.status == 200 and (await r.json())["user"]["channel_id"] is None)
        snap = env.server.admin_snapshot()
        check("管理后台列表里未关联为 null", any(u["discord_user_id"] is None and u["channel_id"] is None
                                              for u in snap["app_users"]))
        for body in ({"name": "x", "discord_user_id": "1"}, {"name": "x", "channel_id": "2"},
                     {"name": "x", "discord_user_id": "1", "channel_id": ""},
                     {"name": "x", "discord_user_id": "", "channel_id": "2"},
                     {"name": "x", "discord_user_id": "abc"}):
            r = await env.client.post("/admin/api/app-users", headers=env.admin, json=body)
            check(f"只填一个 ID {body!r}：400", r.status == 400)

        uid, auth = await env.login_unlinked()
        r = await env.client.get("/api/search", params={"q": "绝命毒师"}, headers=auth)
        s = await r.json()
        check("未关联用户能搜索", r.status == 200 and len(s["shows"]) == 1)
        r = await env.client.post("/api/rooms", json={"search": s["token"], "kind": "vod", "index": 0}, headers=auth)
        c = await r.json()
        room = env.rooms.get(c.get("room_id"))
        check("未关联用户开 vod 房成功：app_user 是他、channel_id 为 0", r.status == 201 and room.app_user == uid
              and room.channel_id == 0 and room.creator_id == 0 and room.creator_name == "小红")
        check("房间信息里频道 0 不报错", env.server._room_info(room, env.rooms.clock())["channel"]["id"] == "0")
        key = room.owner_key
        a = env.rooms.connect(room.room_id, None, key)
        other = env.rooms.connect(room.room_id, None, None)
        env.rooms.disconnect(room.room_id, a.viewer_id)
        env.rooms.clock = lambda t=env.rooms.clock() + 10_000: t
        room.now = env.rooms.clock
        env.rooms.tick()
        check("断线超过宽限后房主转给别人", room.host_id == other.viewer_id)
        back = env.rooms.connect(room.room_id, a.viewer_id, key)
        check("未关联用户的房主链接能找回房主", room.host_id == back.viewer_id)
    finally:
        await env.client.close()


async def test_api_unlinked_progress_and_requests_separate():
    reqs = RequestStore(None, limit=1)
    env = await make(reqs=reqs)
    try:
        uid, auth = await env.login_unlinked()
        _, lauth = await env.login("小明")
        p = Progress("绝命毒师 第一季", 1, 300.0, 1000.0)
        env.progress.record(CHANNEL_ID, "k1", p)
        r = await env.client.get("/api/search", params={"q": "x"}, headers=auth)
        check("未关联：别人（关联频道）的进度看不到", (await r.json())["shows"][0]["seen"] is None)
        env.progress.record(f"app:{uid}", "k1", Progress("绝命毒师 第一季", 0, 100.0, 1.0))
        r = await env.client.get("/api/search", params={"q": "x"}, headers=auth)
        check("未关联：seen 来自 app:<id> 的进度", (await r.json())["shows"][0]["seen"] == "上次看到第 1 集")
        r = await env.client.get("/api/search", params={"q": "x"}, headers=lauth)
        check("关联用户 seen 仍按频道", (await r.json())["shows"][0]["seen"] == seen_text(p))

        reqs.add("老友记", KIND_NOT_LISTED, DISCORD_ID, "小明", CHANNEL_ID)
        r = await env.client.post("/api/requests", json={"query": "绝命毒师", "kind": "miss"}, headers=auth)
        d = await r.json()
        rec = reqs.all()[-1]
        check("未关联求片不受同名 Discord 用户次数影响", d["status"] == "ok" and rec.user_id == f"app:{uid}"
              and rec.channel_id == 0)
        r = await env.client.post("/api/requests", json={"query": "别的", "kind": "miss"}, headers=auth)
        check("未关联用户自己也有每日上限", (await r.json())["status"] == "limit")
    finally:
        await env.client.close()


async def test_api_redeem_rate_limit():
    env = await make()
    try:
        _, d = await env.new_user()
        for _ in range(10):
            r = await env.client.post("/api/auth/redeem", json={"code": "wrongcod"})
        check("错 10 次都是 400", r.status == 400)
        r = await env.client.post("/api/auth/redeem", json={"code": d["invite_code"]})
        check("第 11 次即使码对也 429 too_many_attempts",
              await err_of(r) == (429, "too_many_attempts", "试错太多次，请 15 分钟后再试"))
        r = await env.client.post("/api/auth/redeem", json={"code": d["invite_code"]},
                                  headers={"X-Forwarded-For": "1.2.3.4"})
        check("别的 IP 不受影响", r.status == 200)
    finally:
        await env.client.close()


async def test_api_redeem_success_clears_failures():
    env = await make()
    try:
        _, d = await env.new_user()
        for _ in range(9):
            await env.client.post("/api/auth/redeem", json={"code": "wrongcod"})
        r = await env.client.post("/api/auth/redeem", json={"code": d["invite_code"]})
        check("错 9 次后码对：200", r.status == 200)
        r = None
        for _ in range(9):
            r = await env.client.post("/api/auth/redeem", json={"code": "wrongcod"})
        check("成功后失败次数清零：再错 9 次还是 400", r.status == 400)
    finally:
        await env.client.close()


async def test_api_search_and_create_vod():
    exact, other = chan("湖南卫视"), chan("湖南经视")
    env = await make(table=FakeTable(exact=exact, partial=[other]), shows=[show(), show("老友记", "k2", 10)])
    try:
        uid, auth = await env.login()
        env.progress.record(CHANNEL_ID, "k1", Progress("绝命毒师 第一季", 1, 300.0, 1000.0))
        r = await env.client.get("/api/search", params={"q": "湖南卫视"}, headers=auth)
        d = await r.json()
        check("search 200：token、channels、shows", r.status == 200 and set(d) == {"token", "channels", "shows"}
              and isinstance(d["token"], str))
        check("台名精确匹配只放在 channels（排第一），不开房", d["channels"] == [{"index": 0, "name": "湖南卫视"},
                                                                   {"index": 1, "name": "湖南经视"}]
              and env.rooms.active() == [])
        s0 = d["shows"][0]
        check("shows 字段齐全", set(s0) == {"index", "title", "year", "type_name", "episode_count", "pic", "seen"}
              and s0["index"] == 0 and s0["title"] == "绝命毒师 第一季" and s0["year"] == 2008
              and s0["type_name"] == "欧美剧" and s0["episode_count"] == 3 and s0["pic"] == "https://img.example.com/p.jpg")
        check("seen：按关联频道的进度 seen_text，没看过是 null",
              s0["seen"] == seen_text(env.progress.get(CHANNEL_ID, "k1")) and d["shows"][1]["seen"] is None)

        r = await env.client.post("/api/rooms", json={"search": d["token"], "kind": "vod", "index": 1}, headers=auth)
        c = await r.json()
        rid = c.get("room_id")
        room = env.rooms.get(rid)
        check("开 vod 房间：201", r.status == 201 and set(c) == {"room_id", "title", "public_url", "host_url"})
        check("public_url / host_url", c["public_url"] == f"{PUBLIC}/r/{rid}"
              and c["host_url"].startswith(c["public_url"] + "?k=") and c["host_url"].endswith(room.owner_key))
        check("房间记上 App 用户和关联的 Discord 频道 / 用户", room.app_user == uid and room.channel_id == CHANNEL_ID
              and room.creator_name == "小明" and room.video.title == c["title"] and room.video.vod.show.key == "k2")

        r = await env.client.post("/api/rooms", json={"search": d["token"], "kind": "tv", "index": 0}, headers=auth)
        c2 = await r.json()
        room2 = env.rooms.get(c2.get("room_id"))
        check("开 tv 房间：201", r.status == 201 and room2.video.source == "tv" and room2.app_user == uid)

        r = await env.client.get("/api/search", params={"q": ""}, headers=auth)
        check("q 为空：400 bad_request", (await err_of(r))[:2] == (400, "bad_request"))
        r = await env.client.get("/api/search", params={"q": "x" * 51}, headers=auth)
        check("q 超过 50 字：400 bad_request", (await err_of(r))[:2] == (400, "bad_request"))
    finally:
        await env.client.close()


async def test_api_create_expired_search():
    env = await make()
    try:
        _, auth = await env.login()
        r = await env.client.post("/api/rooms", json={"search": "nosuchtoken", "kind": "vod", "index": 0}, headers=auth)
        check("搜索令牌过期：410 search_expired", (await err_of(r)) == (410, "search_expired", "搜索结果已过期，请重新搜索"))
    finally:
        await env.client.close()


async def test_api_create_bad_index():
    env = await make(table=FakeTable(partial=[chan()]))
    try:
        _, auth = await env.login()
        d = await (await env.client.get("/api/search", params={"q": "湖南"}, headers=auth)).json()
        tok = d["token"]
        for body in ({"search": tok, "kind": "vod", "index": 5}, {"search": tok, "kind": "vod", "index": -1},
                     {"search": tok, "kind": "tv", "index": 1}, {"search": tok, "kind": "link", "index": 0},
                     {"search": tok, "kind": "vod", "index": "0"}, {"search": tok, "kind": "vod", "index": True},
                     {"search": tok, "kind": "vod", "index": 0.0}, {"search": 5, "kind": "vod", "index": 0},
                     {"search": tok, "kind": "vod"}, [tok]):
            r = await env.client.post("/api/rooms", json=body, headers=auth)
            check(f"开房参数不对 {body!r}：400 bad_request", (await err_of(r)) == (400, "bad_request", "请求不对"))
        check("没开出房间", env.rooms.active() == [])
    finally:
        await env.client.close()


async def test_api_room_lookup_no_token():
    env = await make()
    try:
        _, auth = await env.login()
        d = await (await env.client.get("/api/search", params={"q": "绝命毒师"}, headers=auth)).json()
        c = await (await env.client.post("/api/rooms", json={"search": d["token"], "kind": "vod", "index": 0},
                                         headers=auth)).json()
        rid = c["room_id"]
        r = await env.client.get(f"/api/rooms/{rid}")
        info = await r.json()
        check("不带令牌查房间：200，只有 room_id / title / source", r.status == 200
              and info == {"room_id": rid, "title": c["title"], "source": "vod"})
        text = await (await env.client.get(f"/api/rooms/{rid}")).text()
        check("返回里没有成员、房主链接、房主密钥", "members" not in text and "host_url" not in text
              and "owner_key" not in text and env.rooms.get(rid).owner_key not in text)
        r = await env.client.get(f"/api/rooms/{rid[:3]}-{rid[3:].upper()}")
        check("房间号先规范化（大写、横线）", r.status == 200 and (await r.json())["room_id"] == rid)
        r = await env.client.get("/api/rooms/zzzzzz")
        check("不存在的房间：404 not_found", (await err_of(r)) == (404, "not_found", "房间不存在或已结束"))
    finally:
        await env.client.close()


async def test_api_revoked_token_401():
    env = await make()
    try:
        uid, auth = await env.login()
        check("作废前 /api/me 200", (await env.client.get("/api/me", headers=auth)).status == 200)
        r = await env.client.post(f"/admin/api/app-users/{uid}/revoke", headers=env.admin)
        check("作废：200", r.status == 200)
        r = await env.client.get("/api/me", headers=auth)
        check("作废后 /api/me 401 unauthorized", (await err_of(r))[:2] == (401, "unauthorized"))
        snap = await (await env.client.get("/admin/api", headers=env.admin)).json()
        check("后台显示已作废", snap["app_users"][0]["revoked"] is True)
        r = await env.client.post(f"/admin/api/app-users/{uid}/invite", headers=env.admin)
        check("已作废的用户不能重新邀请：404", r.status == 404)
    finally:
        await env.client.close()


async def test_api_request_shares_discord_quota():
    reqs = RequestStore(None, limit=1)
    env = await make(reqs=reqs)
    try:
        _, auth = await env.login()
        reqs.add("老友记", KIND_NOT_LISTED, DISCORD_ID, "小明", CHANNEL_ID)
        r = await env.client.post("/api/requests", json={"query": "绝命毒师", "kind": "miss"}, headers=auth)
        d = await r.json()
        check("和 Discord 共用次数：status == limit", r.status == 200 and d["status"] == "limit"
              and d["remaining"] == 0 and d["message"] == "你今天已经提了 1 次，明天再来吧。")
    finally:
        await env.client.close()

    reqs = RequestStore(None, limit=3)
    env = await make(reqs=reqs)
    try:
        _, auth = await env.login()
        r = await env.client.post("/api/requests", json={"query": " 绝命毒师 ", "kind": "want"}, headers=auth)
        d = await r.json()
        rec = reqs.all()[-1] if reqs.all() else None
        check("求片成功：status ok、message 是 recorded_text、记在 Discord ID 和频道上",
              r.status == 200 and d["status"] == "ok" and d["remaining"] == 2
              and d["message"] == "已记下「绝命毒师」，管理员会看到。你今天还能提 2 次（每天最多 3 次）。"
              and rec.user_id == DISCORD_ID and rec.channel_id == CHANNEL_ID and rec.kind == "no_results")
        r = await env.client.post("/api/requests", json={"query": "绝命毒师", "kind": "miss"}, headers=auth)
        d = await r.json()
        check("重复：status duplicate", d["status"] == "duplicate" and d["message"] == "你今天已经提过「绝命毒师」了。")
        for body in ({"query": "x", "kind": "other"}, {"query": 5, "kind": "miss"}, {"kind": "miss"},
                     {"query": "   ", "kind": "miss"}, "x"):
            r = await env.client.post("/api/requests", json=body, headers=auth)
            check(f"求片参数不对 {body!r}：400 bad_request", (await err_of(r))[:2] == (400, "bad_request"))
    finally:
        await env.client.close()


async def test_api_geo_blocked():
    def ip4(s):
        return int(ipaddress.IPv4Address(s))
    geo = GeoDB(None, allowed=("AU",))
    geo.set_ranges([(ip4("8.8.8.0"), ip4("8.8.8.255"), "US")], [], fetched_at=1.0)
    blocks = BlockLog(None)
    env = await make(geo=geo, blocks=blocks)
    try:
        _, auth = await env.login()
        us = {"X-Forwarded-For": "8.8.8.8"}
        for method, path, kw in (("get", "/api/me", {}), ("get", "/api/search?q=x", {}),
                                 ("get", "/api/rooms/abcdef", {}),
                                 ("post", "/api/auth/redeem", {"json": {"code": "x"}}),
                                 ("post", "/api/rooms", {"json": {}}), ("post", "/api/requests", {"json": {}})):
            r = await getattr(env.client, method)(path, headers={**auth, **us}, **kw)
            check(f"被 GeoIP 拦截 {method} {path}：403 blocked", (await err_of(r)) == (403, "blocked", BLOCKED_MSG))
        check("本机放行", (await env.client.get("/api/me", headers=auth)).status == 200)
        entry = blocks.entries.get("8.8.8.8")
        check("拦截记录里没有空房间号", entry is not None and entry.hits > 0 and "" not in entry.rooms and entry.rooms == [])
    finally:
        await env.client.close()


async def test_aasa():
    env = await make()
    try:
        r = await env.client.get("/.well-known/apple-app-site-association")
        check("没设 WATCH_APPLE_APP_ID：404", r.status == 404)
    finally:
        await env.client.close()
    env = await make(apple_app_id=APP_ID)
    try:
        r = await env.client.get("/.well-known/apple-app-site-association")
        d = json.loads(await r.text())
        check("设了：200 application/json", r.status == 200 and r.content_type == "application/json")
        check("appIDs 和路径", d == {"applinks": {"details": [{"appIDs": [APP_ID],
                                                                "components": [{"/": "/r/*"}, {"/": "/j"}]}]},
                                    "activitycontinuation": {"apps": [APP_ID]}})
    finally:
        await env.client.close()


async def test_api_open_access_off():
    env = await make()
    try:
        for path in ("/api/me", "/api/search?q=x"):
            r = await env.client.get(path)
            check(f"开放访问关着，不带头 {path}：401", (await err_of(r))[:2] == (401, "unauthorized"))
        r = await env.client.post("/api/rooms", json={"search": "x", "kind": "vod", "index": 0})
        check("开放访问关着，不带头开房：401", (await err_of(r))[:2] == (401, "unauthorized"))
    finally:
        await env.client.close()


async def test_api_open_access_on():
    reqs = RequestStore(None)
    env = await make(reqs=reqs, open_access=True)
    try:
        r = await env.client.get("/api/me")
        check("开放访问：不带头 /api/me 是访客", r.status == 200
              and await r.json() == {"name": "App 访客", "guest": True})
        r = await env.client.get("/api/me", headers={"Authorization": ""})
        check("开放访问：空的 Authorization 头也是访客", r.status == 200 and (await r.json())["guest"] is True)

        env.progress.record("app:guest", "k1", Progress("绝命毒师 第一季", 0, 100.0, 1.0))
        r = await env.client.get("/api/search", params={"q": "绝命毒师"})
        s = await r.json()
        check("访客能搜索，进度记在 app:guest", r.status == 200 and len(s["shows"]) == 1
              and s["shows"][0]["seen"] == "上次看到第 1 集")
        r = await env.client.post("/api/rooms", json={"search": s["token"], "kind": "vod", "index": 0})
        room = env.rooms.get((await r.json()).get("room_id"))
        check("访客能开房：app_user 是 guest", r.status == 201 and room.app_user == "guest"
              and room.channel_id == 0 and room.creator_id == 0 and room.creator_name == "App 访客")
        r = await env.client.post("/api/requests", json={"query": "老友记", "kind": "miss"})
        d = await r.json()
        rec = reqs.all()[-1] if reqs.all() else None
        check("访客能求片：记在 app:guest", r.status == 200 and d["status"] == "ok"
              and rec.user_id == "app:guest" and rec.channel_id == 0)

        for header in ("Bearer nope", "Bearer ", "Basic abc"):
            r = await env.client.get("/api/me", headers={"Authorization": header})
            check(f"开放访问：带了头 {header!r} 但无效，仍然 401", (await err_of(r))[:2] == (401, "unauthorized"))
        uid, auth = await env.login("小明")
        r = await env.client.get("/api/me", headers=auth)
        check("开放访问：真令牌是自己的账号", r.status == 200
              and await r.json() == {"name": "小明", "guest": False})
        env.users.revoke(uid)
        r = await env.client.get("/api/me", headers=auth)
        check("开放访问：作废的令牌仍然 401", (await err_of(r))[:2] == (401, "unauthorized"))

        check("访客不进用户表和后台列表", [u.id for u in env.users.all()] == [uid]
              and [u["id"] for u in env.server.admin_snapshot()["app_users"]] == [uid])
    finally:
        await env.client.close()


# 正片 + 一段广告（目录不同、很短、自带密钥）+ 换了密钥的正片：广告的密钥不该出现在下载结果里
M3U8 = """#EXTM3U
#EXT-X-KEY:METHOD=AES-128,URI="https://k.example.com/main1.key"
#EXTINF:100,
s0.ts
#EXT-X-DISCONTINUITY
#EXTINF:5,
#EXT-X-KEY:METHOD=AES-128,URI="https://k.example.com/ad.key"
https://ad.example.com/x/ad.ts
#EXT-X-DISCONTINUITY
#EXT-X-KEY:METHOD=AES-128,URI="https://k.example.com/main2.key"
#EXTINF:200,
s1.ts
#EXT-X-ENDLIST
"""
KEYS = {"https://k.example.com/main1.key": b"A" * 16, "https://k.example.com/main2.key": bytes(range(16))}


# 常见写法：广告的 KEY 行在 #EXTINF 前面，广告删掉后这行还在
M3U8_AD_KEY_FIRST = """#EXTM3U
#EXT-X-KEY:METHOD=AES-128,URI="https://k.example.com/main1.key"
#EXTINF:100,
s0.ts
#EXT-X-DISCONTINUITY
#EXT-X-KEY:METHOD=AES-128,URI="https://k.example.com/ad.key"
#EXTINF:5,
https://ad.example.com/x/ad.ts
#EXT-X-DISCONTINUITY
#EXT-X-KEY:METHOD=AES-128,URI="https://k.example.com/main2.key"
#EXTINF:200,
s1.ts
#EXTINF:200,
s2.ts
#EXT-X-DISCONTINUITY
#EXT-X-KEY:METHOD=AES-128,URI="https://k.example.com/ad2.key"
#EXTINF:6,
https://ad.example.com/x/tail.ts
#EXT-X-ENDLIST
"""


class FakeDownloadPrep(FakePrep):
    def __init__(self):
        self.m3u8, self.keys = M3U8, dict(KEYS)
        self.key_raises, self.key_hangs = None, False
        self.playlist_error = self.key_error = False
        self.hold = None                       # 设成 Event 就让 prepare_vod 等它
        self.started = asyncio.Event()
        self.prepared, self.fetched = [], []

    async def prepare_vod(self, show, episode, start_line=0, resume=None):
        self.prepared.append((show.key, episode, start_line))
        self.started.set()
        if self.hold is not None:
            await self.hold.wait()
        if self.playlist_error:
            raise PlaylistError("这一集暂时没有能播的片源", "来源1：超时")
        return None, rewrite_media(self.m3u8, "https://a.example.com/v/index.m3u8")

    async def fetch_vod_key(self, url):
        self.fetched.append(url)
        if self.key_hangs:
            await asyncio.Event().wait()
        if self.key_raises is not None:
            raise self.key_raises
        if self.key_error:
            raise PlaylistError("这一集暂时没有能播的片源", "密钥 HTTP 403（k.example.com）")
        return self.keys[url]


async def search_token(env, auth=None):
    r = await env.client.get("/api/search", params={"q": "绝命毒师"}, headers=auth or {})
    return (await r.json())["token"]


async def test_api_episodes():
    env = await make()
    try:
        _, auth = await env.login()
        token = await search_token(env, auth)
        r = await env.client.get("/api/episodes", params={"search": token, "index": "0"}, headers=auth)
        check("episodes：列出序号和名字", r.status == 200 and await r.json() == {
            "title": "绝命毒师 第一季",
            "episodes": [{"index": i, "name": f"第 {i + 1} 集"} for i in range(3)]})
        for params in ({"search": token, "index": "1"}, {"search": token, "index": "-1"},
                       {"search": token, "index": "x"}, {"search": token}, {"index": "0"}):
            r = await env.client.get("/api/episodes", params=params, headers=auth)
            check(f"episodes 参数不对 {sorted(params)} {params.get('index')!r}：400",
                  (await err_of(r))[:2] == (400, "bad_request"))
        r = await env.client.get("/api/episodes", params={"search": "nope", "index": "0"}, headers=auth)
        check("episodes 搜索过期：410", (await err_of(r))[:2] == (410, "search_expired"))
        r = await env.client.get("/api/episodes", params={"search": token, "index": "0"})
        check("episodes 不带令牌：401", (await err_of(r))[:2] == (401, "unauthorized"))
        r = await env.client.post("/api/downloads", json={"search": token, "index": 0, "episode": 0})
        check("downloads 不带令牌：401", (await err_of(r))[:2] == (401, "unauthorized"))
    finally:
        await env.client.close()


async def test_api_download():
    env = await make()
    prep = env.svc.server = FakeDownloadPrep()
    try:
        _, auth = await env.login()
        token = await search_token(env, auth)
        body = {"search": token, "index": 0, "episode": 1}
        rooms = len(env.rooms.rooms)
        r = await env.client.post("/api/downloads", json=body, headers=auth)
        d = await r.json()
        check("download：200 和字段", r.status == 200
              and set(d) == {"title", "episode_name", "duration", "playlist", "keys"}
              and d["title"] == "绝命毒师 第一季" and d["episode_name"] == "第 2 集" and d["duration"] == 300.0
              and prep.prepared == [("k1", 1, 0)])
        check("download：密钥是 key0/key1，广告和它的密钥去掉了，片段是绝对地址",
              'URI="key0"' in d["playlist"] and 'URI="key1"' in d["playlist"] and "key2" not in d["playlist"]
              and "ad.ts" not in d["playlist"] and "https://a.example.com/v/s1.ts" in d["playlist"]
              and "https://k.example.com" not in d["playlist"])
        check("download：keys 按序号解出来是对应的密钥，不取广告密钥",
              [base64.b64decode(k) for k in d["keys"]] == list(KEYS.values()) and sorted(prep.fetched) == sorted(KEYS))
        check("download：不开房间", len(env.rooms.rooms) == rooms == 0)

        for bad in ({**body, "episode": 3}, {**body, "episode": -1}, {**body, "episode": "1"},
                    {**body, "episode": True}, {**body, "index": 1}, {**body, "index": 0.0},
                    {"search": token, "index": 0}, {**body, "search": 5}, [1]):
            r = await env.client.post("/api/downloads", json=bad, headers=auth)
            check(f"download 请求不对 {bad!r}：400"[:80], (await err_of(r))[:2] == (400, "bad_request"))
        r = await env.client.post("/api/downloads", json={**body, "search": "nope"}, headers=auth)
        check("download 搜索过期：410", (await err_of(r))[:2] == (410, "search_expired"))

        prep.playlist_error = True
        r = await env.client.post("/api/downloads", json=body, headers=auth)
        check("download 没有能播的线路：502 playlist_failed", await err_of(r)
              == (502, "playlist_failed", "这一集暂时没有能播的片源（来源1：超时）"))
        prep.playlist_error, prep.key_error = False, True
        r = await env.client.post("/api/downloads", json=body, headers=auth)
        check("download 密钥取不到：502 中文提示", await err_of(r)
              == (502, "playlist_failed", "这一集的解密密钥取不到，暂时下载不了，请稍后再试"))
        prep.key_error = False
        r = await env.client.post("/api/downloads", json=body, headers=auth)
        check("download 出错后名额放开", r.status == 200)
    finally:
        await env.client.close()


async def test_api_download_busy():
    env = await make()
    prep = env.svc.server = FakeDownloadPrep()
    try:
        _, auth = await env.login()
        _, other = await env.login_unlinked()
        body = {"search": await search_token(env, auth), "index": 0, "episode": 0}
        prep.hold = asyncio.Event()
        first = asyncio.create_task(env.client.post("/api/downloads", json=body, headers=auth))
        await asyncio.wait_for(prep.started.wait(), 5)
        r = await env.client.post("/api/downloads", json=body, headers=auth)
        check("同一用户第二个下载请求：429 busy", await err_of(r) == (429, "busy", "上一集还在准备，请稍等"))
        prep.started.clear()
        second = asyncio.create_task(env.client.post("/api/downloads", json=body, headers=other))
        await asyncio.wait_for(prep.started.wait(), 5)
        check("别的用户不受影响", len(prep.prepared) == 2)
        prep.hold.set()
        check("两个请求都完成", (await first).status == 200 and (await second).status == 200)
        r = await env.client.post("/api/downloads", json=body, headers=auth)
        check("完成后可以再下", r.status == 200)
    finally:
        await env.client.close()


async def test_api_download_keys():
    env = await make()
    prep = env.svc.server = FakeDownloadPrep()
    key_failed = (502, "playlist_failed", "这一集的解密密钥取不到，暂时下载不了，请稍后再试")
    try:
        _, auth = await env.login()
        body = {"search": await search_token(env, auth), "index": 0, "episode": 0}

        async def post():
            return await env.client.post("/api/downloads", json=body, headers=auth)

        prep.m3u8 = M3U8_AD_KEY_FIRST
        r = await post()
        d = await r.json()
        check("广告 KEY 在 EXTINF 前：只返回正片用的密钥", r.status == 200
              and [base64.b64decode(k) for k in d["keys"]] == list(KEYS.values()))
        check("广告 KEY 在 EXTINF 前：不取广告密钥", sorted(prep.fetched) == sorted(KEYS))
        lines = d.get("playlist", "").split("\n")
        check("广告 KEY 在 EXTINF 前：只剩两行 KEY，编号 key0/key1",
              [ln for ln in lines if ln.startswith("#EXT-X-KEY")]
              == [f'#EXT-X-KEY:METHOD=AES-128,URI="key{n}"' for n in (0, 1)]
              and sum(ln.endswith(".ts") for ln in lines) == 3 and "#EXT-X-ENDLIST" in lines)

        prep.m3u8 = M3U8
        for size in (15, 17, 32):
            prep.keys = {**KEYS, "https://k.example.com/main2.key": b"x" * size}
            check(f"密钥 {size} 字节：502", await err_of(await post()) == key_failed)
        prep.keys = dict(KEYS)

        timeout, watch_service.KEYS_TIMEOUT = watch_service.KEYS_TIMEOUT, 0.05
        try:
            prep.key_hangs = True
            check("密钥超时：502", await err_of(await post()) == key_failed)
        finally:
            prep.key_hangs, watch_service.KEYS_TIMEOUT = False, timeout
        check("密钥超时后名额放开", (await post()).status == 200)

        prep.key_raises = RuntimeError("boom")
        check("取密钥出意外异常：500", (await err_of(await post()))[:2] == (500, "internal"))
        prep.key_raises = None
        check("意外异常后名额放开", (await post()).status == 200)
    finally:
        await env.client.close()


async def test_api_download_guest():
    env = await make(open_access=True)
    env.svc.server = FakeDownloadPrep()
    try:
        token = await search_token(env)
        r = await env.client.get("/api/episodes", params={"search": token, "index": "0"})
        check("访客能看选集", r.status == 200)
        r = await env.client.post("/api/downloads", json={"search": token, "index": 0, "episode": 0})
        check("访客能下载", r.status == 200 and len((await r.json())["keys"]) == 2)
    finally:
        await env.client.close()


async def main():
    await test_api_requires_token()
    await test_api_redeem_and_me()
    await test_api_unlinked_user_flow()
    await test_api_unlinked_progress_and_requests_separate()
    await test_api_redeem_rate_limit()
    await test_api_redeem_success_clears_failures()
    await test_api_search_and_create_vod()
    await test_api_create_expired_search()
    await test_api_create_bad_index()
    await test_api_room_lookup_no_token()
    await test_api_revoked_token_401()
    await test_api_request_shares_discord_quota()
    await test_api_geo_blocked()
    await test_aasa()
    await test_api_open_access_off()
    await test_api_open_access_on()
    await test_api_episodes()
    await test_api_download()
    await test_api_download_busy()
    await test_api_download_keys()
    await test_api_download_guest()


if __name__ == "__main__":
    asyncio.run(main())
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    sys.exit(1 if failed else 0)

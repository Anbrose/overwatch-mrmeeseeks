"""一起看 iOS App 的 HTTP 接口，挂在 WatchServer.app 上，调用 watch_service（和 Discord bot 同一个实例）。

路由（返回都是 JSON；出错统一 {"error": 英文代码, "message": 可直接显示的中文}）：
- POST /api/auth/redeem {"code"}             邀请码换令牌 → {"token", "name"}；码不对 400 invalid_code；
                                              同一 IP 在最近 REDEEM_LOCK_SECONDS 秒内失败满 REDEEM_MAX_FAILURES 次就被拒（429），
                                              直到最早的失败滑出窗口（滑动窗口，不是固定锁一段时间）
- GET  /api/me                                → {"name", "guest"}
- GET  /api/search?q=                         → {"token", "channels": [{index, name}], "shows": [{index, title, year,
                                              type_name, episode_count, pic, seen}]}；台名精确匹配也只放进 channels
- POST /api/rooms {"search", "kind": "vod"|"tv", "index"}   → 201 {"room_id", "title", "public_url", "host_url"}
- GET  /api/episodes?search=&index=           index 是 shows 里的序号 → {"title", "episodes": [{index, name}]}
- POST /api/downloads {"search", "index", "episode"}        离线下载一集（不开房间） → {"title", "episode_name",
                                              "duration", "playlist", "keys": [base64]}；playlist 是 m3u8 文本，
                                              密钥地址 key{n} 对应 keys[n]；同一用户同时只能准备一集（429 busy）
- GET  /api/rooms/{room_id}                   不要令牌 → {"room_id", "title", "source"}；不返回成员和房主密钥
- POST /api/requests {"query", "kind": "miss"|"want"}       → {"status", "remaining", "message"}
- GET  /.well-known/apple-app-site-association   WATCH_APPLE_APP_ID 没设时 404

除了 redeem、查房间和 AASA，都要 Authorization: Bearer <token>，否则 401 unauthorized。
开放访问（WATCH_APP_OPEN=1，默认关）时，不带 Authorization 头的请求按内置访客（id "guest"，不写进用户表）处理；
带了头的照常验证，令牌不对仍然 401。
被 GeoIP 拦截的请求一律 403 blocked。令牌、邀请码、房主链接不写日志。
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
from typing import Callable

from aiohttp import web

from app_users import AppUser, AppUserStore
from geoip import BLOCKED_MSG, client_ip
from watch_progress import seen_text
from watch_requests import (KIND_NO_RESULTS, KIND_NOT_LISTED, clean_query, duplicate_text, limit_text,
                            recorded_text)
from watch_server import normalize_code
from watch_service import BAD_REQUEST, Creator, ServiceError, WatchService

log = logging.getLogger("mrmeeseeks.watch_api")

REDEEM_MAX_FAILURES = 10
REDEEM_LOCK_SECONDS = 900
MAX_CODE_LEN = 64
INVALID_CODE = "邀请码不对或已过期"
TOO_MANY_ATTEMPTS = "试错太多次，请 15 分钟后再试"
UNAUTHORIZED = "登录已失效，请重新输入邀请码"
ROOM_NOT_FOUND = "房间不存在或已结束"
INTERNAL_ERROR = "出错了，请稍后再试"
REQUEST_KIND = {"miss": KIND_NOT_LISTED, "want": KIND_NO_RESULTS}      # 同 watch_ui.REQUEST_KIND
ROOM_KINDS = ("vod", "tv")
NO_STORE = {"Cache-Control": "no-store"}
GUEST_ID = "guest"
GUEST_NAME = "App 访客"


def _json(data, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers=NO_STORE, dumps=lambda o: json.dumps(o, ensure_ascii=False))


def _error(status: int, code: str, message: str) -> web.Response:
    return _json({"error": code, "message": message}, status)


def _bad_request() -> web.Response:
    return _error(400, "bad_request", BAD_REQUEST)


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


class WatchAPI:
    def __init__(self, service: WatchService, users: AppUserStore, public_url: str,
                 geo_block: Callable[[web.Request, str], dict | None], apple_app_id: str | None = None,
                 clock: Callable[[], float] = time.time, open_access: bool = False):
        self.service, self.users = service, users
        self.public_url = public_url.rstrip("/")
        self.geo_block = geo_block
        self.apple_app_id = apple_app_id or None
        self.clock = clock
        self.open_access = open_access
        self._redeem_failures: dict[str, list[float]] = {}     # ip -> 最近失败时间

    def register(self, app: web.Application) -> None:
        r = app.router
        r.add_post("/api/auth/redeem", self._guard(self._redeem))
        r.add_get("/api/me", self._guard(self._me, auth=True))
        r.add_get("/api/search", self._guard(self._search, auth=True))
        r.add_post("/api/rooms", self._guard(self._create_room, auth=True))
        r.add_get("/api/rooms/{room_id}", self._guard(self._room))
        r.add_get("/api/episodes", self._guard(self._episodes, auth=True))
        r.add_post("/api/downloads", self._guard(self._download, auth=True))
        r.add_post("/api/requests", self._guard(self._request, auth=True))
        r.add_get("/.well-known/apple-app-site-association", self._aasa)

    # ---------------- 公共 ----------------
    def _guard(self, handler, auth: bool = False):
        """地区限制 → （需要时）令牌 → 调处理函数；ServiceError 按它的状态码返回，其它异常 500。"""
        async def wrapped(request: web.Request) -> web.StreamResponse:
            room_id = normalize_code(request.match_info.get("room_id", ""))
            if self.service.rooms.get(room_id) is None:
                room_id = ""        # 只把真实存在的房间记进拦截日志
            if self.geo_block(request, room_id) is not None:
                return _error(403, "blocked", BLOCKED_MSG)
            args = ()
            if auth:
                user = self._user(request)
                if user is None:
                    return _error(401, "unauthorized", UNAUTHORIZED)
                args = (user,)
            try:
                return await handler(request, *args)
            except ServiceError as e:
                return _error(e.status, e.code, e.message)
            except web.HTTPException:
                raise
            except Exception:
                log.exception("watch api %s %s failed", request.method, request.path)
                return _error(500, "internal", INTERNAL_ERROR)
        return wrapped

    def _user(self, request: web.Request) -> AppUser | None:
        header = request.headers.get("Authorization", "")
        if self.open_access and not header:
            return AppUser(GUEST_ID, GUEST_NAME, None, None, 0.0)      # 只在内存里现造，不进 AppUserStore
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        try:
            return self.users.verify(token.strip())
        except UnicodeError:          # 头里有解不开的字节（surrogateescape 出来的单个代理字符）
            return None

    @staticmethod
    async def _body(request: web.Request) -> dict | None:
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            return None
        return body if isinstance(body, dict) else None

    # ---------------- 邀请码 ----------------
    def _redeem_locked(self, ip: str) -> bool:
        now = self.clock()
        fails = [t for t in self._redeem_failures.get(ip, ()) if now - t < REDEEM_LOCK_SECONDS]
        if fails:
            self._redeem_failures[ip] = fails
        else:
            self._redeem_failures.pop(ip, None)
        return len(fails) >= REDEEM_MAX_FAILURES

    async def _redeem(self, request: web.Request) -> web.StreamResponse:
        ip = client_ip(request) or "?"
        if self._redeem_locked(ip):
            return _error(429, "too_many_attempts", TOO_MANY_ATTEMPTS)
        body = await self._body(request)
        code = body.get("code") if body is not None else None
        if not isinstance(code, str):
            return _bad_request()
        got = None
        if len(code) <= MAX_CODE_LEN:
            try:
                got = self.users.redeem(code)
            except UnicodeError:      # 单个代理字符编码不了，按码不对算
                got = None
        if got is None:
            self._redeem_failures.setdefault(ip, []).append(self.clock())
            log.info("watch app invite redeem failed from %s", ip)
            return _error(400, "invalid_code", INVALID_CODE)
        self._redeem_failures.pop(ip, None)
        user, token = got
        log.info("watch app user %s (%s) redeemed an invite from %s", user.id, user.name, ip)
        return _json({"token": token, "name": user.name})

    async def _me(self, request: web.Request, user: AppUser) -> web.StreamResponse:
        # 真实用户的 id 是 8 位随机串，不会和 "guest" 撞上
        return _json({"name": user.name, "guest": user.id == GUEST_ID})

    # ---------------- 搜索、开房 ----------------
    async def _search(self, request: web.Request, user: AppUser) -> web.StreamResponse:
        q = request.query.get("q", "")
        channels = []
        match = self.service.match_tv(q)
        if match is not None:
            if match.exact is not None:
                channels.append(match.exact)
            channels += [c for c in match.partial if match.exact is None or c.key != match.exact.key]
        result = await self.service.search(q, user.channel_id if user.linked else f"app:{user.id}", channels)
        return _json({
            "token": result.token,
            "channels": [{"index": i, "name": c.name} for i, c in enumerate(result.channels)],
            "shows": [{"index": i, "title": s.title, "year": s.year, "type_name": s.type_name,
                       "episode_count": s.episode_count, "pic": s.pic,
                       "seen": seen_text(result.seen[s.key]) if s.key in result.seen else None}
                      for i, s in enumerate(result.shows)],
        })

    async def _create_room(self, request: web.Request, user: AppUser) -> web.StreamResponse:
        body = await self._body(request)
        if body is None:
            return _bad_request()
        token, kind, index = body.get("search"), body.get("kind"), body.get("index")
        if not isinstance(token, str) or kind not in ROOM_KINDS or not _is_int(index):
            return _bad_request()
        result = self.service.get_search(token)
        items = result.shows if kind == "vod" else result.channels
        if not 0 <= index < len(items):
            return _bad_request()
        if user.linked:
            creator = Creator(user.channel_id, user.discord_user_id, user.name, user.id)
        else:
            creator = Creator(0, 0, user.name, user.id)
        if kind == "vod":
            room = await self.service.create_vod(items[index], creator)
        else:
            room = await self.service.create_tv(items[index], creator)
        log.info("watch app user %s opened room %s (%s %r)", user.id, room.room_id, kind, room.video.title)
        public_url = f"{self.public_url}/r/{room.room_id}"
        return _json({"room_id": room.room_id, "title": room.video.title, "public_url": public_url,
                      "host_url": f"{public_url}?k={room.owner_key}"}, 201)

    async def _room(self, request: web.Request) -> web.StreamResponse:
        room = self.service.rooms.get(normalize_code(request.match_info["room_id"]))
        if room is None:
            return _error(404, "not_found", ROOM_NOT_FOUND)
        return _json({"room_id": room.room_id, "title": room.video.title, "source": room.video.source})

    # ---------------- 离线下载 ----------------
    async def _episodes(self, request: web.Request, user: AppUser) -> web.StreamResponse:
        token, index = request.query.get("search"), request.query.get("index", "")
        if not token or not re.fullmatch(r"[0-9]{1,9}", index):
            return _bad_request()
        show, _, names = self.service.episodes(token, int(index))
        return _json({"title": show.title, "episodes": [{"index": i, "name": n} for i, n in enumerate(names)]})

    async def _download(self, request: web.Request, user: AppUser) -> web.StreamResponse:
        body = await self._body(request)
        if body is None:
            return _bad_request()
        token, index, episode = body.get("search"), body.get("index"), body.get("episode")
        if not isinstance(token, str) or not _is_int(index) or not _is_int(episode):
            return _bad_request()
        who = user.discord_user_id if user.linked else f"app:{user.id}"
        d = await self.service.prepare_download(token, index, episode, who)
        log.info("watch app user %s prepared download %r episode %d", user.id, d.title, episode)
        return _json({"title": d.title, "episode_name": d.episode_name, "duration": float(d.duration),
                      "playlist": d.playlist, "keys": [base64.b64encode(k).decode("ascii") for k in d.keys]})

    # ---------------- 求片 ----------------
    async def _request(self, request: web.Request, user: AppUser) -> web.StreamResponse:
        body = await self._body(request)
        if body is None:
            return _bad_request()
        query, kind = body.get("query"), body.get("kind")
        if not isinstance(query, str) or not isinstance(kind, str) or kind not in REQUEST_KIND:
            return _bad_request()
        who, where = (user.discord_user_id, user.channel_id) if user.linked else (f"app:{user.id}", 0)
        res = self.service.add_request(query, REQUEST_KIND[kind], who, user.name, where)
        limit = self.service.requests.limit
        if res.status == "ok":
            message = recorded_text(clean_query(query), res.remaining, limit)
        elif res.status == "duplicate":
            message = duplicate_text(clean_query(query))
        else:
            message = limit_text(limit)
        return _json({"status": res.status, "remaining": res.remaining, "message": message})

    # ---------------- Universal Links ----------------
    async def _aasa(self, request: web.Request) -> web.StreamResponse:
        if self.apple_app_id is None:
            raise web.HTTPNotFound()
        return web.json_response({
            "applinks": {"details": [{"appIDs": [self.apple_app_id],
                                      "components": [{"/": "/r/*"}, {"/": "/j"}]}]},
            "activitycontinuation": {"apps": [self.apple_app_id]},
        })


def setup_api(app: web.Application, service: WatchService, users: AppUserStore, public_url: str,
              geo_block: Callable[[web.Request, str], dict | None], apple_app_id: str | None,
              open_access: bool = False) -> WatchAPI:
    """在 app 上注册 /api/* 和 AASA 路由（要在服务器启动前调用）。"""
    api = WatchAPI(service, users, public_url, geo_block, apple_app_id, open_access=open_access)
    if open_access:
        log.warning("WATCH_APP_OPEN is on: anyone can use the app API without an invite code "
                    "(search, open rooms, send requests)")
    api.register(app)
    return api

"""一起看的服务层：按片名 / 台名搜索、开房间。Discord bot 和 App 的 HTTP 接口都调用它，这里不碰 Discord。

出错抛 ServiceError：code 给程序看，message 是可以直接展示给用户的中文（和 bot 一直以来的回复一样），
status 是 HTTP 接口用的状态码。意料之外的异常照常往外抛，由调用方记日志、给通用提示。
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from typing import Callable, Sequence

from tv_channels import Channel, ChannelTable, Match
from vod_playlist import PlaylistError
from vod_search import SearchUnavailable, Show, VodSearch
from watch_progress import Progress, ProgressStore
from watch_requests import AddResult, RequestStore
from watch_rooms import Room, RoomManager, RoomsFull, TvRoomsFull
from watch_server import TvUnavailable, WatchServer
from watch_sources import Sources, VideoUnavailable

SEARCH_TTL = 600            # 搜索结果保留多久（秒），过期后选不了
MAX_QUERY_LEN = 50

SEARCH_OFF = "按片名搜索没有启用"
SEARCH_EXPIRED = "搜索结果已过期，请重新搜索"
BAD_REQUEST = "请求不对"
REQUESTS_OFF = "这个功能没有启用。"


class ServiceError(Exception):
    def __init__(self, code: str, message: str, status: int):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def rooms_full_text(limit: int) -> str:
    return f"B 站房间已满（最多 {limit} 个），请稍后再试或换 YouTube 视频"


@dataclass
class Creator:
    """开房的人。Discord 开的房间 app_user 为空；App 开的房间记上 App 用户，用来找回房主。"""
    channel_id: int
    user_id: int
    name: str
    app_user: str | None = None

    @property
    def progress_scope(self) -> int | str:
        """没关联 Discord 的 App 用户（channel_id 为 0）按用户记进度，其余按频道。"""
        if self.app_user and self.channel_id == 0:
            return f"app:{self.app_user}"
        return self.channel_id


@dataclass
class SearchResult:
    token: str
    query: str
    channels: list[Channel]
    shows: list[Show]
    seen: dict[str, Progress] = field(default_factory=dict)     # show.key -> 这个频道（或没关联的 App 用户）上次看到哪
    at: float = 0.0


class WatchService:
    def __init__(self, rooms: RoomManager, server: WatchServer | None, sources: Sources | None,
                 vod_search: VodSearch | None, tv_table: ChannelTable | None, progress: ProgressStore | None,
                 requests: RequestStore | None, clock: Callable[[], float] = time.time):
        self.rooms, self.server, self.sources = rooms, server, sources
        self.vod_search, self.tv_table, self.progress, self.requests = vod_search, tv_table, progress, requests
        self.clock = clock
        self._searches: dict[str, SearchResult] = {}

    @property
    def search_enabled(self) -> bool:
        """按片名搜影视要有资源站，也要有 WatchServer（准备片源）。"""
        return self.vod_search is not None and self.server is not None

    # ---------------- 搜索 ----------------
    def match_tv(self, query: str) -> Match | None:
        """按台名找台；没有台表（或没有 WatchServer）、查询不足 2 个字时返回 None。"""
        if self.tv_table is None or self.server is None or len(query.strip()) < 2:
            return None
        return self.tv_table.match(query)

    async def search(self, query: str, scope: int | str, channels: Sequence[Channel] = ()) -> SearchResult:
        """搜影视；channels 是已经按台名找到的台，一起放进结果。资源站查不了但有台时只给台。"""
        channels = list(channels)
        if not self.search_enabled and not channels:
            raise ServiceError("search_off", SEARCH_OFF, 503)
        if not 1 <= len(query) <= MAX_QUERY_LEN:
            raise ServiceError("bad_request", BAD_REQUEST, 400)
        shows: list[Show] = []
        if self.search_enabled:
            try:
                shows = await self.vod_search.search(query)
            except SearchUnavailable as e:
                if not channels:
                    raise ServiceError("search_unavailable", e.message, 503) from e
        seen: dict[str, Progress] = {}
        if self.progress is not None:
            for s in shows:
                p = self.progress.get(scope, s.key)
                if p is not None:
                    seen[s.key] = p
        now = self.clock()
        self._prune(now)
        result = SearchResult(secrets.token_urlsafe(12), query, channels, list(shows), seen, now)
        self._searches[result.token] = result
        return result

    def get_search(self, token: str) -> SearchResult:
        result = self._searches.get(token)
        if result is None or self.clock() - result.at > SEARCH_TTL:
            self._searches.pop(token, None)
            raise ServiceError("search_expired", SEARCH_EXPIRED, 410)
        return result

    def _prune(self, now: float) -> None:
        for token in [t for t, r in self._searches.items() if now - r.at > SEARCH_TTL]:
            del self._searches[token]

    # ---------------- 开房间 ----------------
    async def create_vod(self, show: Show, creator: Creator) -> Room:
        """从第 1 集开始；这个频道看过的话带上续看快照。"""
        resume = self.progress.get(creator.progress_scope, show.key) if self.progress is not None else None
        try:
            video, playlist = await self.server.prepare_vod(show, 0, show.start_line(), resume=resume)
            room = self.rooms.create(creator.channel_id, creator.user_id, creator.name, video,
                                     app_user=creator.app_user)
        except PlaylistError as e:
            raise ServiceError("playlist_failed", e.text, 502) from e      # 带上每条线路不能播的原因
        except RoomsFull as e:
            raise ServiceError("rooms_full", rooms_full_text(e.limit), 409) from e
        self.server.attach_playlist(room, playlist)
        return room

    def check_tv(self) -> None:
        """直播名额已满就抛 tv_full。探测要等一会儿，先查一次免得白等。"""
        try:
            self.rooms.check_tv()
        except TvRoomsFull as e:
            raise ServiceError("tv_full", str(e), 409) from e

    async def create_tv(self, channel: Channel, creator: Creator) -> Room:
        self.check_tv()
        try:
            video = await self.server.prepare_tv(channel)
            room = self.rooms.create(creator.channel_id, creator.user_id, creator.name, video,
                                     app_user=creator.app_user)      # create 还会再查一次名额（防并发）
        except TvUnavailable as e:
            raise ServiceError("tv_unavailable", e.message, 502) from e
        except TvRoomsFull as e:
            raise ServiceError("tv_full", str(e), 409) from e
        return room

    async def create_link(self, text: str, creator: Creator) -> Room:
        """B 站 / YouTube 链接开房，只给 Discord 用。"""
        try:
            video = await self.sources.resolve(text)
            return self.rooms.create(creator.channel_id, creator.user_id, creator.name, video,
                                     app_user=creator.app_user)
        except VideoUnavailable as e:
            raise ServiceError("link_unavailable", str(e), 422) from e
        except RoomsFull as e:
            raise ServiceError("rooms_full", rooms_full_text(e.limit), 409) from e

    # ---------------- 求片 ----------------
    def add_request(self, query: str, kind: str, user_id: int | str, user_name: str, channel_id: int) -> AddResult:
        if self.requests is None:
            raise ServiceError("requests_off", REQUESTS_OFF, 503)
        try:
            return self.requests.add(query, kind, user_id, user_name, channel_id)
        except ValueError as e:
            raise ServiceError("bad_request", BAD_REQUEST, 400) from e

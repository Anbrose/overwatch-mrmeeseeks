"""一起看的服务层：按片名 / 台名搜索、开房间。Discord bot 和 App 的 HTTP 接口都调用它，这里不碰 Discord。

出错抛 ServiceError：code 给程序看，message 是可以直接展示给用户的中文（和 bot 一直以来的回复一样），
status 是 HTTP 接口用的状态码。意料之外的异常照常往外抛，由调用方记日志、给通用提示。
"""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Callable, Sequence

from tv_channels import Channel, ChannelTable, Match
from vod_playlist import NO_PLAYABLE, PlaylistError
from vod_search import SearchUnavailable, Show, VodSearch, normalize_title
from watch_progress import Progress, ProgressStore, resume_target
from watch_requests import AddResult, RequestStore
from watch_rooms import Playback, Room, RoomManager, RoomsFull, TvRoomsFull
from watch_server import TvUnavailable, WatchServer
from watch_sources import Sources, VideoUnavailable

log = logging.getLogger("mrmeeseeks.watch_service")

SEARCH_TTL = 600            # 搜索结果保留多久（秒），过期后选不了
MAX_QUERY_LEN = 50

SEARCH_OFF = "按片名搜索没有启用"
SEARCH_EXPIRED = "搜索结果已过期，请重新搜索"
BAD_REQUEST = "请求不对"
REQUESTS_OFF = "这个功能没有启用。"
NO_PROGRESS = "这里还没有一起看过的剧，先用 `@mrmeeseeks 一起看 <片名>` 开一个。"
NO_PROGRESS_MATCH = "这里没有看过片名里带「{query}」的剧。"
SHOW_GONE = "资源站上找不到「{title}」了，试试 `@mrmeeseeks 一起看 {title}` 重新搜。"
DOWNLOAD_BUSY = "上一集还在准备，请稍等"
KEY_FAILED = "这一集的解密密钥取不到，暂时下载不了，请稍后再试"

KEYS_TIMEOUT = 45           # 下载时取齐一集所有密钥的总时限（秒）
KEYS_CONCURRENCY = 8
AES_KEY_BYTES = 16
_KEY_REF = re.compile(r'^(#EXT-X-KEY:.*?URI=")key(\d+)(")', re.MULTILINE)


def _drop_unused_keys(text: str) -> str:
    """去掉没有管到任何片段的 #EXT-X-KEY 行（到下一个 KEY 行或列表结尾之前没有片段地址）。
    广告块删掉后，它写在 #EXTINF 前面的 KEY 行还留着。"""
    out: list[str] = []
    pending: int | None = None          # 还没遇到片段的 KEY 行在 out 里的位置
    for line in text.split("\n"):
        if line.startswith("#EXT-X-KEY:"):
            if pending is not None:
                del out[pending]
            pending = len(out)
        elif line and not line.startswith("#"):
            pending = None
        out.append(line)
    if pending is not None:
        del out[pending]
    return "\n".join(out)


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


@dataclass
class Download:
    """离线下载一集要用的东西。playlist 里的密钥地址是 key{n}，对应 keys[n]。"""
    title: str
    episode_name: str
    duration: float
    playlist: str
    keys: list[bytes]


class WatchService:
    def __init__(self, rooms: RoomManager, server: WatchServer | None, sources: Sources | None,
                 vod_search: VodSearch | None, tv_table: ChannelTable | None, progress: ProgressStore | None,
                 requests: RequestStore | None, clock: Callable[[], float] = time.time):
        self.rooms, self.server, self.sources = rooms, server, sources
        self.vod_search, self.tv_table, self.progress, self.requests = vod_search, tv_table, progress, requests
        self.clock = clock
        self._searches: dict[str, SearchResult] = {}
        self._downloading: set[int | str] = set()      # 正在准备下载的用户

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

    # ---------------- 离线下载 ----------------
    def episodes(self, token: str, index: int) -> tuple[Show, int, list[str]]:
        """搜索结果里第 index 部剧：返回 (剧, 参照线路, 每一集的名字)。集的序号和开房用的一样。"""
        result = self.get_search(token)
        if not 0 <= index < len(result.shows):
            raise ServiceError("bad_request", BAD_REQUEST, 400)
        show = result.shows[index]
        line = show.start_line()
        return show, line, [show.episode_name(line, i) for i in range(show.episode_total(line))]

    async def prepare_download(self, token: str, index: int, episode: int, who: int | str) -> Download:
        """找能播的线路，取播放列表和全部密钥；不开房间。同一个 who 同时只能准备一集。"""
        show, line, names = self.episodes(token, index)
        if not 0 <= episode < len(names):
            raise ServiceError("bad_request", BAD_REQUEST, 400)
        if who in self._downloading:
            raise ServiceError("busy", DOWNLOAD_BUSY, 429)
        self._downloading.add(who)
        try:
            try:
                _, playlist = await self.server.prepare_vod(show, episode, line)
            except PlaylistError as e:
                raise ServiceError("playlist_failed", e.text, 502) from e
            # 被去掉的广告可能带自己的密钥：只取还引用着的，按原顺序重新从 0 编号
            text = _drop_unused_keys(playlist.text)
            used = sorted({int(m[2]) for m in _KEY_REF.finditer(text)})
            text = _KEY_REF.sub(lambda m: f"{m[1]}key{used.index(int(m[2]))}{m[3]}", text)
            keys = await self._fetch_keys([playlist.keys[n] for n in used])
            return Download(show.title, names[episode], playlist.duration, text, keys)
        finally:
            self._downloading.discard(who)

    async def _fetch_keys(self, urls: list[str]) -> list[bytes]:
        limit = asyncio.Semaphore(KEYS_CONCURRENCY)

        async def one(url: str) -> bytes:
            async with limit:
                key = await self.server.fetch_vod_key(url)
            if len(key) != AES_KEY_BYTES:
                raise PlaylistError(NO_PLAYABLE, f"密钥长度是 {len(key)} 字节，不是 {AES_KEY_BYTES}")
            return key

        tasks = [asyncio.ensure_future(one(u)) for u in urls]
        try:
            return await asyncio.wait_for(asyncio.gather(*tasks), KEYS_TIMEOUT)
        except (PlaylistError, asyncio.TimeoutError) as e:
            log.warning("download key unavailable: %s", e.detail if isinstance(e, PlaylistError) else "timeout")
            raise ServiceError("playlist_failed", KEY_FAILED, 502) from e
        finally:
            for t in tasks:
                t.cancel()

    # ---------------- 开房间 ----------------
    async def create_vod(self, show: Show, creator: Creator, line: int | None = None, episode: int = 0) -> Room:
        """默认从第 1 集开始（追更提醒的「开房」给出新集所在的线路和集数）；这个频道看过的话带上续看快照。"""
        resume = self.progress.get(creator.progress_scope, show.key) if self.progress is not None else None
        if line is None or not 0 <= line < len(show.lines) or not 0 <= episode < len(show.lines[line].episodes):
            line, episode = show.start_line(), 0
        try:
            video, playlist = await self.server.prepare_vod(show, episode, line, resume=resume)
            room = self.rooms.create(creator.channel_id, creator.user_id, creator.name, video,
                                     app_user=creator.app_user)
        except PlaylistError as e:
            raise ServiceError("playlist_failed", e.text, 502) from e      # 带上每条线路不能播的原因
        except RoomsFull as e:
            raise ServiceError("rooms_full", rooms_full_text(e.limit), 409) from e
        self.server.attach_playlist(room, playlist)
        return room

    async def continue_vod(self, creator: Creator, query: str = "") -> tuple[Room, Progress]:
        """接着上次看：这个频道（或没关联的 App 用户）最近看的一部（query 非空时只找片名带它的），
        重新搜到同一部，开在上次那一集、停在上次的位置（暂停）。返回 (房间, 用的进度)。"""
        if not self.search_enabled or self.progress is None:
            raise ServiceError("search_off", SEARCH_OFF, 503)
        found = self.progress.latest(creator.progress_scope, query)
        if found is None:
            if query:
                raise ServiceError("no_progress", NO_PROGRESS_MATCH.format(query=query), 404)
            raise ServiceError("no_progress", NO_PROGRESS, 404)
        key, p = found
        try:
            shows = await self.vod_search.search(p.title)
        except SearchUnavailable as e:
            raise ServiceError("search_unavailable", e.message, 503) from e
        title = normalize_title(p.title)
        show = (next((s for s in shows if s.key == key), None)
                or next((s for s in shows if normalize_title(s.title) == title), None))
        if show is None:
            raise ServiceError("show_gone", SHOW_GONE.format(title=p.title), 404)
        return await self._open_resumed(show, creator, p), p

    async def open_show(self, show: Show, creator: Creator) -> Room:
        """约好的片到点开房：这里看过就开在上次那一集、停在上次的位置，没看过从第 1 集开始。"""
        p = self.progress.get(creator.progress_scope, show.key) if self.progress is not None else None
        if p is None:
            return await self.create_vod(show, creator)
        return await self._open_resumed(show, creator, p)

    async def _open_resumed(self, show: Show, creator: Creator, p: Progress) -> Room:
        hit = resume_target(show, show.start_line(), p)       # 找不到上次那一集（下架了）就从头放
        line, episode = hit or (show.start_line(), 0)
        try:
            video, playlist = await self.server.prepare_vod(show, episode, line, resume=p)
            room = self.rooms.create(creator.channel_id, creator.user_id, creator.name, video,
                                     app_user=creator.app_user)
        except PlaylistError as e:
            raise ServiceError("playlist_failed", e.text, 502) from e
        except RoomsFull as e:
            raise ServiceError("rooms_full", rooms_full_text(e.limit), 409) from e
        self.server.attach_playlist(room, playlist)
        pos = p.position if hit is not None else 0.0
        if video.duration is not None:
            pos = min(pos, video.duration)
        room.playback = Playback(False, max(0.0, pos), self.rooms.clock())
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

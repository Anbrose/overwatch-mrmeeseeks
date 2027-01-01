"""一起看网页服务：房间页、WebSocket 同步协议、B 站 DASH 转流、资源站剧集的 m3u8。

路由：
- GET /                                        首页：输房间号进房（电视浏览器用）；GET /j?c=<房间号> 规范化后 303 到 /r/，没有就 404
- POST /device {device: 令牌|null}               绑定电视用（见 watch_tvs）：电视网页每隔几秒问一次。没绑定 →
                                               {paired: false, code, expires_in}；绑定了 → {paired: true, name, channel,
                                               owner, room, rooms}（rooms 是电视绑的频道里还没结束的房间，最新的在前；
                                               room 是其中第一个或 null）。
                                               令牌没带或不认识时回复里多一个 device（新令牌，网页存起来）；没配 tv_devices 时 404
- GET /r/{room_id}                          房间页（index.html）；房间不存在 → 404 页面
- GET /static/{name}                        watch_web 下白名单里的文件
- GET /ws/{room_id}                         WebSocket（协议见 watch_web/player.js）
- GET /bili/{room_id}/{version}/manifest.mpd   本服务器生成的 MPD
- GET /bili/{room_id}/{version}/{video|audio}  转发 B 站 CDN（只请求 Sources 给的地址）
- GET /vod/{room_id}/{version}/index.m3u8      改写过（去广告、地址绝对）的 vod 播放列表；
                                               片段由浏览器直接从资源站 CDN 取，本服务器只取房间当前集的 m3u8
- GET /admin                                   管理后台：没登录显示输入密钥的页面，登录后是 admin.html（房间、观众、
                                               「想看但没有」的片、被拦的 IP、服务器资源）。没配密钥时 404
- POST /admin/login（表单字段 key、password）  密钥 + 密码都对 → 写 cookie（值是两者派生的令牌）、303 回 /admin；
                                               错 → 登录页带提示（401）；同一 IP 错太多次 429
- GET /admin/logout                            清 cookie
- GET /admin/api                               后台页面轮询的 JSON（令牌放 cookie 或 X-Admin-Token 头），没登录 401
- POST /admin/api/app-users {name, discord_user_id?, channel_id?}   新建 App 用户（两个 ID 要么都填要么都不填） → {user, invite_code}
- POST /admin/api/app-users/{id}/invite        重新发邀请码 → {invite_code}；没有这个用户或已作废 404
- POST /admin/api/app-users/{id}/revoke        作废（令牌和邀请码一起失效）；没有这个用户 404
                                               （这三个和 /admin/api 一样要登录；没配 app_users 时 404）
- GET /vod/{room_id}/{version}/key{n}          播放列表里第 n 把 AES 密钥，由本服务器向资源站取后中转
                                               （有些地区连不上资源站的密钥域名；见 vod_playlist）

vod 房间额外的客户端消息（当前视频不是 vod 时一律忽略）：
- {"type": "episode", "index": int}   房主选集（从 0 开始），停在开头、暂停，优先用当前片源线路
- {"type": "next_line"}               房主换一个片源：同一集、下一条线路（绕圈），保持当前位置和播放/暂停状态
- {"type": "resume"}                  房主或有控制权的人：跳到建房时的进度快照（需要时先换集），暂停
任何房间都接受 {"type": "report", "detail": str, "url": str, "env": str, "kind": str?}：网页端的回报，只记 WARNING 日志
（带房间号、成员公开 id、当前视频地址、播放器模式和浏览器 UA），不改房间状态。kind 省略是播放失败，
kind == "jump" 是「画面自己前跳了几秒」的诊断（不是网页 seek 的）；两种各自每个连接最多 MAX_REPORTS 条。
{"type": "health", "level": "green"|"yellow"|"red", "note": str}：网页自报的网络状况（卡顿次数、落后秒数），
存在连接上、随 members 发给房间里所有人；level 变了才重新广播。
{"type": "stall", "detail": str}：观众报告卡顿：记 WARNING 日志，并给房主推 {"type": "notice", "message": str}
（房主可据此换片源）；每个连接最多 MAX_REPORTS 条。
members 发给房间里所有人（含房主，带 is_host），每人附 health / health_note。
播完（rooms 的 "finished" 事件）自动换下一集并开始播放；期间有人手动换过就作废（按版本号）。
准备一集（找线路、取 m3u8、探测片段）整体最多 VOD_PREPARE_TIMEOUT 秒，超时按“没有能播的片源”处理。

地区限制（geo 不为 None 时）：房间页照常打开；WebSocket 连上后先按客户端 IP 查国家，不在放行名单里就只发一条
{"type": "blocked", "id", "country", "message"} 然后关闭（不进房、不算人数），/bili、/vod、/tv 的媒体路由返回 403；
被拦的 IP、编号、推测国家记在 BlockLog，管理后台能看。地区数据还没加载好时不拦。
电视直播（source == "tv"）：
- GET /tv/{room_id}/{version}/index.m3u8      改写过的直播媒体列表（只含本站路径，见 tv_relay）
- GET /tv/{room_id}/{version}/s/{n}           按编号转发分片；没发过的编号 404，不碰上游
  房间不存在 / 不是 tv / 版本号不是当前的 → 404；上游失败 → 502；所有 /tv 响应都带 nosniff、no-store。
  每次请求后流若已判死（dead_reason），后台自动换源（按版本号，换过就作废）。
- {"type": "tv_next"}                 房主手动换下一个源（绕圈；绕回开头时清空坏源记录）
- {"type": "tv_stall", "version": v}  在场的人报告卡住；v 必须是当前版本，每个房间 STALL_COOLDOWN 秒内最多换一次
换源每个房间同一时刻只跑一个；成功后所有人收到 notice（TV_SWITCHED），自动换源找不到源时所有人收到 NO_TV_SOURCE。
"""
from __future__ import annotations

import asyncio
import datetime
import functools
import json
import logging
import math
import hashlib
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from xml.sax.saxutils import escape, quoteattr

import aiohttp
from aiohttp import web

from app_users import AppUser, AppUserStore
from watch_tvs import TvDeviceStore
import tv_net
import tv_relay
import tv_stream
from geoip import BLOCKED_MSG, BlockLog, GeoDB, client_ip
from live_watch import USER_AGENT
from sysstats import SystemStats
from tv_channels import Candidate, Channel
from vod_playlist import NO_PLAYABLE, Playlist, PlaylistError, fetch_key, fetch_playlist, find_playable
from vod_search import SearchUnavailable, Show, VodSearch
from watch_progress import ProgressRecorder, resume_line, resume_target, seen_text
from watch_requests import KIND_LABEL, RequestStore
from watch_rooms import QUEUE_MAX, Room, RoomManager, TvInfo, Video, VodInfo, tv_video, vod_video
from watch_sources import BILI_REFERER, DashStreams, Sources, VideoUnavailable

log = logging.getLogger(__name__)

TICK_SECONDS = 5
_ROOM_ID_RE = re.compile(r"[0-9a-z]{1,12}")     # 日志里只写像房间号的东西
HELLO_TIMEOUT = 10
REFRESH_MARGIN = 60          # 地址过期前多少秒就重新取
CHUNK = 64 * 1024
VOD_PREPARE_TIMEOUT = 45     # 准备一集的总时限（秒）；网页端的“正在准备…”要比它久
SEND_QUEUE_MAX = 256         # 单个连接积压的待发消息上限，超过就断开
MAX_REPORTS = 5
HEALTH_LEVELS = ("green", "yellow", "red")              # 每个连接最多记几条网页端的失败回报
REPORT_MAX_CHARS = 500
STATIC_FILES = {
    "index.html": "text/html",
    "player.js": "application/javascript",
    "cast.js": "application/javascript",
    "style.css": "text/css",          # admin.html
    "player.css": "text/css",         # index.html（房间页）
    "admin.js": "application/javascript",
}
ADMIN_COOKIE = "watch_admin"
APP_USER_NAME_MAX = 40
ADMIN_LOGIN_MAX_FAILURES = 10        # 同一 IP 连续输错这么多次就锁
ADMIN_LOGIN_LOCK_SECONDS = 900       # 锁 15 分钟
ADMIN_LOGIN_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>一起看 · 管理后台</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0f1115;color:#e6e6e6;
font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
form{background:#1a1d24;padding:24px 28px;border-radius:10px;display:flex;flex-direction:column;gap:12px;min-width:260px}
h1{font-size:16px;margin:0;font-weight:600}input{font:inherit;color:inherit;background:#0f1115;border:1px solid #2a2f3a;
border-radius:6px;padding:8px 10px}input:focus{border-color:#7c8cff;outline:none}
button{font:inherit;background:#7c8cff;color:#0f1115;border:0;border-radius:6px;padding:8px;cursor:pointer;font-weight:600}
.err{color:#e5676b;font-size:13px;margin:0}</style></head>
<body><form method="post" action="/admin/login"><h1>🎬 一起看 · 管理后台</h1>
<input type="text" name="key" placeholder="密钥" autofocus autocomplete="username" required>
{password_field}<button type="submit">进入</button>{error}</form></body></html>
"""
ADMIN_PASSWORD_FIELD = ('<input type="password" name="password" placeholder="密码" '
                        'autocomplete="current-password" required>' + chr(10))
ADMIN_WRONG_KEY = '<p class="err">密钥或密码不对</p>'
ADMIN_LOCKED = '<p class="err">输错太多次了，请 15 分钟后再试</p>'
STATS_MIN_INTERVAL = 2.0     # 资源用量采样的最短间隔（秒）
SOURCE_LABEL = {"bilibili": "B 站", "youtube": "YouTube", "vod": "片源", "tv": "直播"}
NOT_FOUND_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>一起看</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#0f1115;color:#e6e6e6;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}</style>
</head><body><p>房间不存在或已经结束</p></body></html>
"""
JOIN_ERROR = '<p class="err">没有这个房间，看看房间号有没有输错</p>'
_CODE_JUNK = re.compile(r"[^a-z0-9]")
CHANGING_MSG = "正在换视频，请稍候"
HOST_CHANGED = "房主现在是「{name}」"
HOST_RETURNED = "房主回来了"
NO_TV_SOURCE = "这个台暂时没有能播的源"
TV_SWITCHED = "已切换片源"
SEARCH_RESULTS_MAX = 12      # 房间里搜片：最多给几条结果
SEARCH_MIN_INTERVAL = 2.0    # 同一个连接两次搜片至少隔几秒
SEARCH_MAX_LEN = 50
QUEUE_ADD_MSG = {"ok": "已加入片单：「{title}」", "dup": "「{title}」已经在片单里了",
                 "full": "片单满了（最多 {limit} 部）", "denied": "只有能控制播放的人才能加片"}
SWITCHED_SHOW = "换片：「{title}」"
QUEUE_NEXT = "片单：接着放「{title}」"
QUEUE_SKIPPED = "片单里的「{title}」没找到能播的线路，跳过了"
TV_PREPARE_TIMEOUT = 20.0    # 开一个台（依次探测候选源）的总时限（秒）
STALL_COOLDOWN = 15.0        # tv_stall 引起的换源：每个房间至少隔这么久（秒）
TV_HEADERS = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}


class TvUnavailable(Exception):
    """这个台没有能播的源（都探测失败，或超过准备时限）。"""

    def __init__(self, message: str = NO_TV_SOURCE):
        super().__init__(message)
        self.message = message


def normalize_code(raw: str) -> str:
    """电视遥控器输的房间号：去空格和横线、不分大小写。"""
    return _CODE_JUNK.sub("", (raw or "").strip().lower())[:12]


def build_mpd(s: DashStreams, room_id: str, version: int) -> str:
    """静态 MPD：video、audio 各一个 Representation，BaseURL 指向本服务器的转流地址。"""
    base = f"/bili/{room_id}/{version}"
    dur = f"PT{max(0.0, float(s.duration or 0)):.3f}S"

    def rep(kind, mime, attrs, init, index):
        attr_s = " ".join(f"{k}={quoteattr(str(v))}" for k, v in attrs.items())
        return (f'  <AdaptationSet contentType="{kind}" mimeType="{mime}" segmentAlignment="true" startWithSAP="1">\n'
                f'   <Representation {attr_s}>\n'
                f'    <BaseURL>{escape(base + "/" + kind)}</BaseURL>\n'
                f'    <SegmentBase indexRange={quoteattr(index)}>'
                f'<Initialization range={quoteattr(init)}/></SegmentBase>\n'
                f'   </Representation>\n'
                f'  </AdaptationSet>\n')

    video = rep("video", "video/mp4", {
        "id": "video", "bandwidth": s.video_bandwidth, "codecs": s.video_codecs,
        "width": s.width, "height": s.height, "frameRate": s.frame_rate,
    }, s.video_init, s.video_index)
    audio = rep("audio", "audio/mp4", {
        "id": "audio", "bandwidth": s.audio_bandwidth, "codecs": s.audio_codecs,
    }, s.audio_init, s.audio_index)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" profiles="urn:mpeg:dash:profile:isoff-on-demand:2011"'
            f' type="static" mediaPresentationDuration="{dur}" minBufferTime="PT1.5S">\n'
            ' <Period start="PT0S">\n' + video + audio + ' </Period>\n</MPD>\n')


def _one_line(text: str, limit: int) -> str:
    """日志里用：压成一行、截断。"""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _finite(v) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)


def load_admin_key(path: Path | None, configured: str | None = None) -> str:
    """管理后台密钥：.env 里的 WATCH_ADMIN_KEY 优先；没配就生成一个存在 path（重启后链接不变），存不了就只在内存里。"""
    if configured and configured.strip():
        return configured.strip()
    if path is not None:
        try:
            key = Path(path).read_text(encoding="utf-8").strip()
            if key:
                return key
        except OSError:
            pass
    key = secrets.token_urlsafe(24)
    if path is not None:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            Path(path).write_text(key, encoding="utf-8")
        except OSError:
            log.warning("Could not save the watch admin key to %s; it will change on restart", path)
    return key


def _key_matches(given, expected: str) -> bool:
    return (isinstance(given, str) and bool(expected)
            and secrets.compare_digest(given.encode("utf-8", "surrogatepass"),
                                       expected.encode("utf-8", "surrogatepass")))


@dataclass(eq=False)
class _Conn:
    """一个 WebSocket 连接；消息经队列由单独的任务按顺序发出，监听回调里不阻塞。"""
    ws: web.WebSocketResponse
    room_id: str
    viewer_id: str
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(SEND_QUEUE_MAX))
    last_you: tuple | None = None
    writer: asyncio.Task | None = None
    busy: asyncio.Task | None = None     # 正在处理的切换（episode / next_line / resume / tv_next）
    reports: int = 0                     # 已记录的失败回报数
    jumps: int = 0                       # 已记录的「画面前跳」诊断数
    stalls: int = 0                      # 已转发的卡顿报告数
    ua: str = ""                         # 浏览器 User-Agent，只在失败回报的日志里用
    health: str = ""                     # 网页自报的网络状况：green / yellow / red，空是还没报
    health_note: str = ""                # 一句话说明（卡顿次数、落后秒数），只给人看
    results: list = field(default_factory=list)   # 这个连接上次搜片的结果（Show），按下标选
    searching: asyncio.Task | None = None
    searched_at: float = float("-inf")    # 上次搜片的时刻（monotonic）

    def push(self, msg: dict | None) -> None:
        try:
            self.queue.put_nowait(msg)
        except asyncio.QueueFull:
            log.warning("watch ws send queue full, dropping connection (room=%s)", self.room_id)
            # 清空后只留关闭信号
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(None)


class WatchServer:
    def __init__(self, rooms: RoomManager, sources: Sources, host: str, port: int,
                 web_dir: Path = Path(__file__).parent / "watch_web", origin: str = "",
                 recorder: ProgressRecorder | None = None, allow_http: bool = False,
                 vod_prepare_timeout: float = VOD_PREPARE_TIMEOUT,
                 tv_session_factory: Callable[[], aiohttp.ClientSession] = tv_net.make_session,
                 ip_allowed=tv_net.is_public_ip, tv_prepare_timeout: float = TV_PREPARE_TIMEOUT,
                 admin_key: str | None = None,
                 requests: RequestStore | None = None, stats: SystemStats | None = None,
                 channel_name: Callable[[int], str | None] | None = None,
                 geo: GeoDB | None = None, blocks: BlockLog | None = None, admin_password: str | None = None,
                 room_store=None, app_users: AppUserStore | None = None,
                 tv_devices: TvDeviceStore | None = None, vod_search: VodSearch | None = None):
        """origin = WATCH_PUBLIC_URL（探测片段跨域用）；recorder 自己注册监听，这里只定时调 tick()。
        allow_http 仅供测试（连本地 http 假上游），生产不要传；vod_prepare_timeout 测试里调小。
        tv_session_factory / ip_allowed 仅供测试放行 127.0.0.1，生产用默认（只连公网地址）。
        admin_key 为空时没有管理后台（/admin 一律 404）；admin_password 配了就要密钥 + 密码一起输。
        requests、stats、channel_name 只给管理后台用。
        geo 为 None 时不限制地区；blocks 记被拦的 IP。
        room_store（watch_store.RoomStore）：每个 tick 和关闭时存一次房间，重启后由 bot 恢复。
        app_users（app_users.AppUserStore）：管理后台管 App 用户；/api/* 由 watch_api.setup_api 另外挂上。
        vod_search：房间里搜片（换片、片单）；None 时网页上没有搜索框。"""
        self.vod_search = vod_search
        self.app_users = app_users
        self.tv_devices = tv_devices          # 绑定的电视（watch_tvs）；None 时 /device 404
        self.room_store = room_store
        self.geo = geo
        self.blocks = blocks
        self.rooms = rooms
        self.sources = sources
        self.host = host
        self.port = port
        self.web_dir = Path(web_dir)
        self.origin = origin
        self.recorder = recorder
        self.allow_http = allow_http
        self.vod_prepare_timeout = vod_prepare_timeout
        self.admin_key = admin_key or None
        self.admin_password = (admin_password or None) if self.admin_key else None
        # 登录后 cookie 里存的令牌：由密钥和密码派生，只知道密钥拼不出来
        self.admin_token = (hashlib.sha256((self.admin_key + "\n" + (self.admin_password or ""))
                                           .encode("utf-8", "surrogatepass")).hexdigest()
                            if self.admin_key else None)
        self.requests = requests
        self.stats = stats
        self.channel_name = channel_name
        self.started_at = time.time()
        self._stats_cache: dict | None = None
        self._stats_at = float("-inf")
        self.tv_session_factory = tv_session_factory
        self.ip_allowed = ip_allowed
        self.tv_prepare_timeout = tv_prepare_timeout
        self.conns: dict[str, set[_Conn]] = {}
        self._closing = False
        self._streams: dict[tuple[str, int], DashStreams] = {}
        self._stream_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self._playlists: dict[tuple[str, int], Playlist] = {}
        self._keys: dict[tuple[str, int, int], bytes] = {}      # (room, version, n) → 密钥
        self._playlist_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()     # 自动下一集、直播换源的后台任务
        self._tv_streams: dict[tuple[str, int], tv_relay.LiveStream] = {}
        self._tv_dead_seen: set[tuple[str, int]] = set()   # 已经因为断流发起过自动换源的 (房间, 版本)
        self._tv_switching: set[str] = set()                # 正在换源的房间
        self._tv_last_switch: dict[str, float] = {}         # 房间 → 上次换源成功的时间（monotonic）
        self._session: aiohttp.ClientSession | None = None
        self._vod_session: aiohttp.ClientSession | None = None
        self._tv_session: aiohttp.ClientSession | None = None
        self._runner: web.AppRunner | None = None
        self.bili_bytes = 0          # 当天（UTC）转流字节数
        rooms.listeners.append(self._on_room_event)

        self.app = web.Application()
        self.app.router.add_get("/", self._join_page)
        self.app.router.add_get("/j", self._join)
        self.app.router.add_post("/device", self._device)
        self.app.router.add_get("/r/{room_id}", self._page)
        self.app.router.add_get("/static/{name}", self._static)
        self.app.router.add_get("/ws/{room_id}", self._ws)
        self.app.router.add_get("/bili/{room_id}/{version}/{name}", self._bili)
        self.app.router.add_get("/vod/{room_id}/{version}/index.m3u8", self._vod)
        self.app.router.add_get("/admin", self._admin_page)
        self.app.router.add_post("/admin/login", self._admin_login)
        self.app.router.add_get("/admin/logout", self._admin_logout)
        self.app.router.add_get("/admin/api", self._admin_api)
        self.app.router.add_post("/admin/api/app-users", self._admin_app_user_create)
        self.app.router.add_post("/admin/api/app-users/{user_id}/invite", self._admin_app_user_invite)
        self.app.router.add_post("/admin/api/app-users/{user_id}/revoke", self._admin_app_user_revoke)
        self._login_failures: dict[str, list[float]] = {}     # ip -> 最近失败时间
        self.app.router.add_get("/tv/{room_id}/{version}/index.m3u8", self._tv_playlist)
        self.app.router.add_get("/tv/{room_id}/{version}/s/{n}", self._tv_segment)
        self.app.router.add_get(r"/vod/{room_id}/{version}/key{index:\d+}", self._vod_key)
        self._sockets: set[web.WebSocketResponse] = set()
        self.app.on_shutdown.append(self._shutdown)
        self.app.on_cleanup.append(self._cleanup)

    # ---------------- 生命周期 ----------------
    async def start(self) -> None:
        # 不要 access log：每个转流分片都会记一行，而且房主链接的 ?k= 密钥会被写进日志
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        log.info("watch server listening on %s:%s", self.host, self.port)

    async def close(self) -> None:
        self.save_rooms(force=True)          # 先存盘：这时成员还算在线，重启后给他们留着身份
        if self._runner is not None:
            await self._runner.cleanup()     # 依次触发 on_shutdown、等处理函数结束、on_cleanup
            self._runner = None

    def save_rooms(self, force: bool = False) -> None:
        """把房间存盘（没配 room_store 就什么都不做）。关闭开始后不再存：连接一断成员就都成了离线。"""
        if self.room_store is None or self._closing:
            return
        if force:
            self._closing = True
        try:
            self.room_store.flush(force)
        except Exception:
            log.exception("watch rooms save failed")

    async def _shutdown(self, _app) -> None:
        """先关掉所有 WebSocket，否则 AppRunner.cleanup() 会等到 shutdown_timeout 才继续。"""
        for conns in list(self.conns.values()):
            for c in list(conns):
                c.push(None)
        sockets = [ws for ws in self._sockets if not ws.closed]
        if sockets:
            await asyncio.wait([asyncio.ensure_future(ws.close(code=aiohttp.WSCloseCode.GOING_AWAY,
                                                               message=b"server shutdown"))
                                for ws in sockets], timeout=2)

    async def _cleanup(self, _app) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        for name in ("_session", "_vod_session", "_tv_session"):
            session = getattr(self, name)
            if session is not None:
                await session.close()
                setattr(self, name, None)

    async def run(self) -> None:
        """每 TICK_SECONDS 秒 rooms.tick() 和 recorder.tick()；每天 UTC 0 点记一次 B 站转流字节数。"""
        day = datetime.datetime.now(datetime.timezone.utc).date()
        while True:
            await asyncio.sleep(TICK_SECONDS)
            try:
                self.rooms.tick()
            except Exception:
                log.exception("watch rooms tick failed")
            if self.recorder is not None:
                try:
                    self.recorder.tick()
                except Exception:
                    log.exception("watch progress tick failed")
            self.save_rooms()
            try:
                self._stats_now()      # 定期采样，后台页面打开时 CPU、网速马上有数
            except Exception:
                log.exception("system stats sample failed")
            today = datetime.datetime.now(datetime.timezone.utc).date()
            if today != day:
                log.info("一起看 B 站转流 %s：%d 字节（%.1f MiB）", day.isoformat(), self.bili_bytes,
                         self.bili_bytes / 1048576)
                self.bili_bytes = 0
                day = today

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                auto_decompress=False,
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30))
        return self._session

    def _vod_http(self) -> aiohttp.ClientSession:
        """取 m3u8 用：要自动解压（_http() 为了原样转流关掉了解压）；超时由 vod_playlist 按请求设置。"""
        if self._vod_session is None or self._vod_session.closed:
            self._vod_session = aiohttp.ClientSession()
        return self._vod_session

    def _tv_http(self) -> aiohttp.ClientSession:
        """直播探测和中继共用；解析器只放行 ip_allowed 的地址（见 tv_net）。"""
        if self._tv_session is None or self._tv_session.closed:
            self._tv_session = self.tv_session_factory()
        return self._tv_session

    # ---------------- 页面 ----------------
    # 首页就是「输房间号进房」：给电视、盒子的浏览器用，不用输长网址，也不需要 JS。
    async def _join_page(self, request: web.Request) -> web.StreamResponse:
        return self._join_html("")

    async def _device(self, request: web.Request) -> web.StreamResponse:
        if self.tv_devices is None:
            raise web.HTTPNotFound()
        try:
            body = await request.json()
        except Exception:
            body = None
        token = body.get("device") if isinstance(body, dict) else None
        issued, device, pending = self.tv_devices.poll(token if isinstance(token, str) else None)
        out: dict = {"paired": device is not None}
        if issued is not None:
            out["device"] = issued
        if device is not None:
            rooms = self._tv_rooms(device.channel_id)
            out.update(name=device.name, channel=device.channel_name, owner=device.user_name,
                       room=rooms[0] if rooms else None, rooms=rooms)
        elif pending is not None:
            out.update(code=pending.code, expires_in=max(0, round(pending.expires - self.tv_devices.clock())))
        else:
            out["code"] = None      # 等配对的电视太多了，稍后再试
        return web.json_response(out, headers={"Cache-Control": "no-store"})

    def _tv_rooms(self, channel_id: int) -> list[dict]:
        """电视绑的频道里还没结束的房间（不管谁开的），最新开的在前。只有一个时电视自动进去；好几个时电视首页
        列出来让人选（live：直播；people：在场的手机、电脑数，不算电视）。"""
        mine = sorted((r for r in self.rooms.active() if channel_id and r.channel_id == channel_id),
                      key=lambda r: r.created_at, reverse=True)
        return [{"id": r.room_id, "title": r.video.title, "live": r.video.tv is not None,
                 "people": sum(1 for m in r.present() if not m.tv)} for r in mine]

    async def _join(self, request: web.Request) -> web.StreamResponse:
        code = normalize_code(request.query.get("c", ""))
        if not code:
            return self._join_html("")
        if self.rooms.get(code) is None:
            return self._join_html(JOIN_ERROR, status=404)
        raise web.HTTPSeeOther(f"/r/{code}")

    def _join_html(self, error: str, status: int = 200) -> web.Response:
        html = (self.web_dir / "join.html").read_text(encoding="utf-8").replace("<!--ERROR-->", error)
        return web.Response(status=status, text=html, content_type="text/html",
                            headers={"Cache-Control": "no-store"})

    async def _page(self, request: web.Request) -> web.StreamResponse:
        if self.rooms.get(request.match_info["room_id"]) is None:
            return web.Response(status=404, text=NOT_FOUND_HTML, content_type="text/html")
        return web.Response(body=(self.web_dir / "index.html").read_bytes(), content_type="text/html",
                            charset="utf-8", headers={"Cache-Control": "no-store"})

    async def _static(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        ctype = STATIC_FILES.get(name)
        if ctype is None:
            raise web.HTTPNotFound()
        return web.Response(body=(self.web_dir / name).read_bytes(), content_type=ctype, charset="utf-8",
                            headers={"Cache-Control": "no-cache"})

    # ---------------- 地区限制 ----------------
    def _geo_block(self, request: web.Request, room_id: str) -> dict | None:
        """被拦返回 {"id", "country"}（并记一笔），放行 / 没开限制 / 数据没加载返回 None。"""
        if self.geo is None:
            return None
        ip = client_ip(request)
        verdict = self.geo.check(ip)
        if verdict.allowed is not False:
            return None
        entry_id = ""
        if self.blocks is not None:
            entry_id = self.blocks.record(ip, verdict.country, room_id).id
        log.info("watch geo-blocked ip=%s country=%s room=%s id=%s", ip, verdict.country, room_id, entry_id)
        return {"id": entry_id, "country": verdict.country}

    # ---------------- 管理后台 ----------------
    def _admin_ok(self, request: web.Request) -> bool:
        if self.admin_token is None:
            return False
        for given in (request.headers.get("X-Admin-Token"), request.cookies.get(ADMIN_COOKIE)):
            if _key_matches(given, self.admin_token):
                return True
        return False

    def _credentials_ok(self, key, password) -> bool:
        if not _key_matches(key, self.admin_key):
            return False
        return self.admin_password is None or _key_matches(password, self.admin_password)

    def _set_admin_cookie(self, resp: web.StreamResponse) -> None:
        resp.set_cookie(ADMIN_COOKIE, self.admin_token, path="/admin", httponly=True, samesite="Strict",
                        secure=self.origin.startswith("https"), max_age=30 * 86400)

    def _login_locked(self, ip: str) -> bool:
        now = time.time()
        fails = [t for t in self._login_failures.get(ip, ()) if now - t < ADMIN_LOGIN_LOCK_SECONDS]
        if fails:
            self._login_failures[ip] = fails
        else:
            self._login_failures.pop(ip, None)
        return len(fails) >= ADMIN_LOGIN_MAX_FAILURES

    def _login_page(self, error: str = "", status: int = 200) -> web.Response:
        # 模板里有 CSS 的花括号，不能用 str.format
        html = (ADMIN_LOGIN_HTML.replace("{error}", error)
                .replace("{password_field}", ADMIN_PASSWORD_FIELD if self.admin_password else ""))
        return web.Response(text=html, status=status, content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store"})

    async def _admin_page(self, request: web.Request) -> web.StreamResponse:
        if self.admin_key is None:
            raise web.HTTPNotFound()
        if not self._admin_ok(request):
            return self._login_page()
        return web.Response(body=(self.web_dir / "admin.html").read_bytes(), content_type="text/html",
                            charset="utf-8", headers={"Cache-Control": "no-store"})

    async def _admin_login(self, request: web.Request) -> web.StreamResponse:
        if self.admin_key is None:
            raise web.HTTPNotFound()
        ip = client_ip(request) or "?"
        if self._login_locked(ip):
            return self._login_page(ADMIN_LOCKED, status=429)
        form = await request.post()
        if not self._credentials_ok(form.get("key"), form.get("password")):
            self._login_failures.setdefault(ip, []).append(time.time())
            log.info("watch admin login failed from %s", ip)
            return self._login_page(ADMIN_WRONG_KEY, status=401)
        self._login_failures.pop(ip, None)
        resp = web.HTTPSeeOther("/admin")
        self._set_admin_cookie(resp)
        return resp

    async def _admin_logout(self, request: web.Request) -> web.StreamResponse:
        resp = web.HTTPSeeOther("/admin")
        resp.del_cookie(ADMIN_COOKIE, path="/admin")
        return resp

    async def _admin_api(self, request: web.Request) -> web.StreamResponse:
        if self.admin_key is None:
            raise web.HTTPNotFound()
        if not self._admin_ok(request):
            raise web.HTTPUnauthorized()
        return web.json_response(self.admin_snapshot(), headers={"Cache-Control": "no-store"},
                                 dumps=lambda o: json.dumps(o, ensure_ascii=False))

    # ---------------- 管理后台：App 用户 ----------------
    def _check_app_admin(self, request: web.Request) -> AppUserStore:
        if self.admin_key is None or self.app_users is None:
            raise web.HTTPNotFound()
        if not self._admin_ok(request):
            raise web.HTTPUnauthorized()
        return self.app_users

    @staticmethod
    def _app_user_info(u: AppUser) -> dict:
        # Discord 的 ID 超过 JS 能精确表示的整数范围，按字符串给
        return {"id": u.id, "name": u.name,
                "discord_user_id": str(u.discord_user_id) if u.discord_user_id is not None else None,
                "channel_id": str(u.channel_id) if u.channel_id is not None else None, "created_at": u.created_at, "revoked": u.revoked}

    @staticmethod
    def _snowflake(v) -> int | None:
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            return v if v > 0 else None
        if isinstance(v, str) and v.strip().isascii() and v.strip().isdigit() and len(v.strip()) <= 20:
            n = int(v.strip())
            return n if n > 0 else None
        return None

    async def _admin_app_user_create(self, request: web.Request) -> web.StreamResponse:
        users = self._check_app_admin(request)
        try:
            body = await request.json()
        except (ValueError, UnicodeError):
            body = None
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="请求不对")
        name = body.get("name")
        name = name.strip() if isinstance(name, str) else ""
        raw_ids = [body.get("discord_user_id"), body.get("channel_id")]
        blank = [v is None or (isinstance(v, str) and not v.strip()) for v in raw_ids]
        discord_id, channel_id = (None, None) if all(blank) else (self._snowflake(v) for v in raw_ids)
        if (not name or len(name) > APP_USER_NAME_MAX or any(blank) != all(blank)
                or (not all(blank) and (discord_id is None or channel_id is None))):
            raise web.HTTPBadRequest(text="名字要填；Discord 用户 ID 和频道 ID 要么都填（数字），要么都不填")
        user, code = users.create(name, discord_id, channel_id)
        log.info("watch admin created app user %s (%s)", user.id, user.name)
        return web.json_response({"user": self._app_user_info(user), "invite_code": code}, headers={"Cache-Control": "no-store"},
                                 dumps=lambda o: json.dumps(o, ensure_ascii=False))

    async def _admin_app_user_invite(self, request: web.Request) -> web.StreamResponse:
        users = self._check_app_admin(request)
        user_id = request.match_info["user_id"]
        code = users.reinvite(user_id)
        if code is None:
            raise web.HTTPNotFound()
        log.info("watch admin re-invited app user %s", user_id)
        return web.json_response({"invite_code": code}, headers={"Cache-Control": "no-store"})

    async def _admin_app_user_revoke(self, request: web.Request) -> web.StreamResponse:
        users = self._check_app_admin(request)
        user_id = request.match_info["user_id"]
        if not users.revoke(user_id):
            raise web.HTTPNotFound()
        log.info("watch admin revoked app user %s", user_id)
        return web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})

    def _stats_now(self) -> dict | None:
        if self.stats is None:
            return None
        now = time.monotonic()
        if self._stats_cache is None or now - self._stats_at >= STATS_MIN_INTERVAL:
            self._stats_cache, self._stats_at = self.stats.sample(), now
        return self._stats_cache

    def _channel(self, channel_id: int) -> dict:
        name = None
        if self.channel_name is not None:
            try:
                name = self.channel_name(channel_id)
            except Exception:
                log.exception("channel_name lookup failed for %s", channel_id)
        return {"id": str(channel_id), "name": name}

    def _room_info(self, room: Room, now: float) -> dict:
        v, vod = room.video, room.video.vod
        pos = room.playback.position_at(now, v.duration)
        if vod is not None and 0 <= vod.line < len(vod.show.lines):
            source = f"片源：{vod.show.lines[vod.line].name}"
        else:
            source = SOURCE_LABEL.get(v.source, v.source)
        return {
            "room_id": room.room_id,
            "url": f"/r/{room.room_id}",
            "channel": self._channel(room.channel_id),
            "title": v.title,
            "source": v.source,
            "source_label": source,
            "show_title": vod.show.title if vod is not None else None,
            "episode": vod.episode if vod is not None else None,
            "episode_count": vod.show.episode_total(vod.line) if vod is not None else None,
            "playing": room.playback.playing,
            "finished": bool(v.duration and pos >= v.duration),
            "position": pos,
            "duration": v.duration,
            "viewers": [{"name": m.name, "is_host": m.viewer_id == room.host_id, "can_control": m.can_control,
                         "online": m.connections > 0} for m in room.present()],
            "host": room.host_name() if room.present() else None,
            "creator": room.creator_name,
            "app_user": room.app_user,
            "created_at": room.created_at,
            "age": max(0.0, self.rooms.clock() - room.created_at),
            "version": room.version,
        }

    def admin_snapshot(self) -> dict:
        """后台页面轮询的全部内容。房主密钥和 viewer_id 都不在里面。"""
        now = time.time()
        rooms = [self._room_info(r, now) for r in sorted(self.rooms.active(), key=lambda r: r.created_at)]
        requests = []
        if self.requests is not None:
            requests = [{"query": r.query, "key": r.key, "kind": r.kind, "kind_label": KIND_LABEL.get(r.kind, r.kind),
                         "user_name": r.user_name, "channel": self._channel(r.channel_id), "at": r.at}
                        for r in self.requests.all()]
        return {
            "server_time": now,
            "started_at": self.started_at,
            "summary": {"rooms": len(rooms), "viewers": sum(len(r["viewers"]) for r in rooms),
                        "bili_rooms": sum(1 for r in rooms if r["source"] == "bilibili"),
                        "bili_bytes_today": self.bili_bytes},
            "rooms": rooms,
            "requests": requests,
            "request_limit": self.requests.limit if self.requests is not None else None,
            "stats": self._stats_now(),
            "geo": {"enabled": True, **self.geo.status()} if self.geo is not None else {"enabled": False},
            "blocked": [{"ip": e.ip, "id": e.id, "country": e.country, "rooms": list(e.rooms), "hits": e.hits,
                         "first_at": e.first_at, "last_at": e.last_at}
                        for e in self.blocks.all()] if self.blocks is not None else [],
            "app_users": [self._app_user_info(u) for u in sorted(self.app_users.all(), key=lambda u: u.created_at)]
            if self.app_users is not None else [],
        }

    # ---------------- 推送 ----------------
    def _state_msg(self, room: Room) -> dict:
        v = room.video
        now = time.time()
        video = {"source": v.source, "id": v.id, "title": v.title, "duration": v.duration,
                 "version": room.version,
                 "mpd": f"/bili/{room.room_id}/{room.version}/manifest.mpd" if v.source == "bilibili" else None,
                 "hls": f"/vod/{room.room_id}/{room.version}/index.m3u8" if v.vod is not None else None,
                 "live": False}
        position = room.playback.position_at(now, v.duration)
        if v.tv is not None:
            # 直播没有进度：位置永远是 0
            video.update(hls=f"/tv/{room.room_id}/{room.version}/index.m3u8", live=True,
                         line_count=len(v.tv.order), line=v.tv.index)
            position = 0
        resume = None
        if v.vod is not None:
            show = v.vod.show
            # episodes：带名字的分段（综艺的「第3期上」之类）给出当前线路每一段的副标题，选集表按它画；
            # 按顺序编号的剧是 None，选集表画数字。episode 都是当前线路上的序号。
            video.update(episode=v.vod.episode, episode_count=show.episode_total(v.vod.line),
                         episodes=show.episode_labels(v.vod.line),
                         episode_id=show.episode_id(v.vod.line, v.vod.episode),
                         line=v.vod.line, line_count=len(show.lines), show_title=show.title)
            snap = v.vod.resume
            target = resume_target(show, v.vod.line, snap) if snap is not None else None
            if target is not None:
                # 快照在别的线路上时 episode 是 None：网页端据此知道“还没到快照那一集”
                resume = {"episode": target[1] if target[0] == v.vod.line else None, "position": snap.position,
                          "text": resume_line(snap, show.episode_count)}
        return {
            "type": "state",
            "video": video,
            "playing": room.playback.playing,
            "position": position,
            "server_time": now,
            "auto": room.playback.auto,
            "resume": resume,
        }

    def _you(self, room: Room, viewer_id: str) -> tuple[bool, bool]:
        member = room.members.get(viewer_id)
        is_host = room.host_id is not None and room.host_id == viewer_id
        return is_host, bool(is_host or (member is not None and member.can_control))

    def _members_msg(self, room: Room) -> dict:
        """发给房间里所有人。只用公开 id；viewer_id 是重连凭据，只在 welcome 里发给本人。
        health 是各人网页自报的网络状况（同一人多个连接时取任意一个报过的）。"""
        health: dict[str, tuple[str, str]] = {}
        for c in self.conns.get(room.room_id, ()):
            if c.health and c.viewer_id not in health:
                health[c.viewer_id] = (c.health, c.health_note)
        return {"type": "members", "members": [
            {"id": m.public_id, "name": m.name, "can_control": m.can_control,
             "is_host": m.viewer_id == room.host_id, "tv": m.tv,
             "health": health.get(m.viewer_id, ("", ""))[0], "health_note": health.get(m.viewer_id, ("", ""))[1]}
            for m in room.present()]}

    @staticmethod
    def _queue_msg(room: Room) -> dict:
        return {"type": "queue", "items": [
            {"id": i.item_id, "title": i.show.title, "year": i.show.year, "episodes": i.show.episode_count,
             "by": i.by} for i in room.queue]}

    def _notice(self, room_id: str, message: str) -> None:
        msg = {"type": "notice", "message": message}
        for c in self.conns.get(room_id, ()):
            c.push(msg)

    def _send_you(self, room: Room, conn: _Conn, force: bool = False) -> None:
        you = self._you(room, conn.viewer_id)
        if force or you != conn.last_you:
            conn.last_you = you
            conn.push({"type": "you", "is_host": you[0], "can_control": you[1]})

    def _send_members(self, room: Room) -> None:
        conns = list(self.conns.get(room.room_id, ()))
        if conns:
            msg = self._members_msg(room)
            for c in conns:
                c.push(msg)

    def _on_room_event(self, room: Room, kind: str) -> None:
        """RoomManager 的同步回调：只往各连接的发送队列里放消息，不阻塞。"""
        conns = list(self.conns.get(room.room_id, ()))
        if kind in ("playback", "video"):
            if kind == "video":
                self._evict(room.room_id, keep=room.version)
            msg = self._state_msg(room)
            for c in conns:
                c.push(msg)
        elif kind in ("permissions", "host"):
            for c in conns:
                self._send_you(room, c)
            self._send_members(room)
        elif kind == "members":
            self._send_members(room)
        elif kind == "queue":
            msg = self._queue_msg(room)
            for c in conns:
                c.push(msg)
        elif kind == "closed":
            for c in conns:
                c.push({"type": "ended"})
                c.push(None)
            self.conns.pop(room.room_id, None)
            self._evict(room.room_id)
        elif kind == "finished":
            self._start_auto_next(room)

    def _evict(self, room_id: str, keep: int | None = None) -> None:
        """清掉这个房间除 keep 版本以外的 B 站地址、vod 播放列表、密钥和直播流缓存；keep 为 None（关房）全清。"""
        for cache in (self._streams, self._stream_locks, self._playlists, self._playlist_locks, self._keys,
                      self._tv_streams):
            for key in [k for k in cache if k[0] == room_id and k[1] != keep]:
                cache.pop(key, None)
        self._tv_dead_seen = {k for k in self._tv_dead_seen if k[0] != room_id or k[1] == keep}
        if keep is None:
            self._tv_last_switch.pop(room_id, None)

    async def _writer(self, conn: _Conn) -> None:
        try:
            while True:
                msg = await conn.queue.get()
                if msg is None:
                    break
                await conn.ws.send_str(json.dumps(msg, ensure_ascii=False))
        except asyncio.CancelledError:
            raise
        except Exception:
            pass   # 连接已断开
        finally:
            if not conn.ws.closed:
                try:
                    await conn.ws.close()
                except Exception:
                    pass

    # ---------------- WebSocket ----------------
    async def _ws(self, request: web.Request) -> web.StreamResponse:
        room_id = request.match_info["room_id"]
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=64 * 1024)
        await ws.prepare(request)
        self._sockets.add(ws)
        try:
            blocked = self._geo_block(request, room_id) if self.rooms.get(room_id) is not None else None
            return await self._ws_session(ws, room_id, request.headers.get("User-Agent", ""), blocked)
        finally:
            self._sockets.discard(ws)

    async def _ws_session(self, ws: web.WebSocketResponse, room_id: str, ua: str = "",
                          blocked: dict | None = None) -> web.WebSocketResponse:
        async def end(msg: dict | None = None):
            try:
                await ws.send_str(json.dumps(msg or {"type": "ended"}, ensure_ascii=False))
                await ws.close()
            except (ConnectionResetError, aiohttp.ClientError):
                pass   # 客户端已经走了

        if self.rooms.get(room_id) is None:
            log.info("watch ws: room %s does not exist (closed, or lost in a restart); told the page it ended",
                     room_id if _ROOM_ID_RE.fullmatch(room_id) else "<malformed id>")
            await end()
            return ws
        if blocked is not None:
            # 地区不在放行名单：告诉他编号和原因就断开，不进房、不发房间状态
            await end({"type": "blocked", "id": blocked["id"], "country": blocked["country"], "message": BLOCKED_MSG})
            return ws
        try:
            first = await ws.receive(timeout=HELLO_TIMEOUT)
        except asyncio.TimeoutError:
            await ws.close()
            return ws
        hello = self._parse(first)
        if hello is None or hello.get("type") != "hello":
            await ws.close()
            return ws
        viewer_id = hello.get("viewer_id")
        key = hello.get("key")
        room = self.rooms.get(room_id)
        if room is None:
            await end()
            return ws
        prev_host = room.host_id
        was_owner = room.owner_viewer_id is not None and viewer_id == room.owner_viewer_id   # 第一次用房主链接不算「回来」
        member = self.rooms.connect(room_id, viewer_id if isinstance(viewer_id, str) else None,
                                    key if isinstance(key, str) else None, tv=hello.get("tv") is True)
        conn = _Conn(ws, room_id, member.viewer_id, ua=ua[:300])
        try:
            self.conns.setdefault(room_id, set()).add(conn)
            conn.writer = asyncio.get_running_loop().create_task(self._writer(conn))
            is_host, can_control = self._you(room, member.viewer_id)
            conn.last_you = (is_host, can_control)
            conn.push({"type": "welcome", "viewer_id": member.viewer_id, "name": member.name,
                       "is_host": is_host, "can_control": can_control, "search": self.vod_search is not None})
            conn.push(self._state_msg(room))
            conn.push(self._members_msg(room))
            conn.push(self._queue_msg(room))
            if (was_owner and room.owner_viewer_id == member.viewer_id
                    and prev_host is not None and prev_host != member.viewer_id and room.host_id == member.viewer_id):
                back = {"type": "notice", "message": HOST_RETURNED}     # 创建者回来，拿回自动交出去的房主
                for c in self.conns.get(room_id, ()):
                    c.push(back)
            async for msg in ws:
                data = self._parse(msg)
                if data is not None:
                    self._handle(conn, data)
        finally:
            room_conns = self.conns.get(room_id)
            if room_conns is not None:
                room_conns.discard(conn)
                if not room_conns:
                    self.conns.pop(room_id, None)
            if conn.busy is not None:
                conn.busy.cancel()
            if conn.searching is not None:
                conn.searching.cancel()
            conn.push(None)
            self.rooms.disconnect(room_id, member.viewer_id)
            if conn.writer is not None:
                try:
                    await asyncio.wait_for(conn.writer, timeout=5)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    conn.writer.cancel()
        return ws

    @staticmethod
    def _parse(msg) -> dict | None:
        if msg.type != aiohttp.WSMsgType.TEXT:
            return None
        try:
            data = json.loads(msg.data)
        except ValueError:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("type"), str):
            return None
        return data

    def _handle(self, conn: _Conn, data: dict) -> None:
        kind = data["type"]
        rid, vid = conn.room_id, conn.viewer_id
        if kind == "ping":
            if _finite(data.get("t")):
                conn.push({"type": "pong", "t": data["t"], "server_time": time.time()})
        elif kind == "control":
            action, pos = data.get("action"), data.get("position")
            if action in ("play", "pause", "seek") and _finite(pos):
                if not self.rooms.control(rid, vid, action, float(pos), auto=data.get("auto") is True):
                    room = self.rooms.get(rid)
                    if room is not None:
                        conn.push(self._state_msg(room))     # 被拒绝：让发送者撤回乐观更新
        elif kind == "duration":
            room = self.rooms.get(rid)
            if room is not None and self._you(room, vid)[1] and _finite(data.get("value")):
                self.rooms.set_duration(rid, float(data["value"]))
        elif kind == "grant":
            target, allowed = data.get("target"), data.get("allowed")
            if isinstance(target, str) and isinstance(allowed, bool):
                self.rooms.set_permission(rid, vid, target, allowed)
        elif kind == "transfer":
            target = data.get("target")
            if isinstance(target, str):
                new_host = self.rooms.transfer_host(rid, vid, target)
                if new_host is not None:
                    msg = {"type": "notice", "message": HOST_CHANGED.format(name=new_host.name)}
                    for c in self.conns.get(rid, ()):
                        c.push(msg)
        elif kind in ("episode", "next_line", "resume"):
            self._handle_vod(conn, kind, data)
        elif kind in ("tv_next", "tv_stall"):
            self._handle_tv(conn, kind, data)
        elif kind in ("search", "switch_show", "queue_add", "queue_remove", "queue_move", "queue_play"):
            self._handle_queue(conn, kind, data)
        elif kind == "report":
            self._report(conn, data)
        elif kind == "health":
            self._health(conn, data)
        elif kind == "stall":
            self._stall(conn, data)

    def _report(self, conn: _Conn, data: dict) -> None:
        """网页端播放失败的回报：只记日志，让服务器日志里能看到是哪个房间、哪个视频、浏览器报了什么。"""
        detail = data.get("detail")
        jump = data.get("kind") == "jump"
        if not isinstance(detail, str) or (conn.jumps if jump else conn.reports) >= MAX_REPORTS:
            return
        if jump:
            conn.jumps += 1
        else:
            conn.reports += 1
        room = self.rooms.get(conn.room_id)
        member = room.members.get(conn.viewer_id) if room is not None else None
        url, env = data.get("url"), data.get("env")
        log.warning("watch client %s (room=%s member=%s video=%s src=%s env=%s ua=%s): %s",
                    "position jumped" if jump else "playback failed",
                    conn.room_id, member.public_id if member is not None else "?",
                    room.video.url if room is not None else "?",
                    _one_line(url, 300) if isinstance(url, str) else "",
                    _one_line(env, 300) if isinstance(env, str) else "", _one_line(conn.ua, 300),
                    _one_line(detail, REPORT_MAX_CHARS))

    def _health(self, conn: _Conn, data: dict) -> None:
        """网页自报的网络状况：存在连接上，level 变了就把 members 重新发给所有人。"""
        level, note = data.get("level"), data.get("note")
        if level not in HEALTH_LEVELS:
            return
        changed = level != conn.health
        conn.health = level
        conn.health_note = _one_line(note, 80) if isinstance(note, str) else ""
        room = self.rooms.get(conn.room_id)
        if changed and room is not None:
            self._send_members(room)

    def _stall(self, conn: _Conn, data: dict) -> None:
        """观众报告卡顿：记日志，提示房主（房主可以换片源）。每个连接最多 MAX_REPORTS 条。"""
        detail = data.get("detail")
        if not isinstance(detail, str) or conn.stalls >= MAX_REPORTS:
            return
        conn.stalls += 1
        room = self.rooms.get(conn.room_id)
        if room is None:
            return
        member = room.members.get(conn.viewer_id)
        detail = _one_line(detail, REPORT_MAX_CHARS)
        log.warning("watch client stall (room=%s member=%s video=%s): %s",
                    conn.room_id, member.public_id if member is not None else "?", room.video.url, detail)
        notice = {"type": "notice", "message": f"「{member.name if member is not None else '?'}」报告卡顿：{detail}"}
        for c in self.conns.get(room.room_id, ()):
            if c.viewer_id == room.host_id and c.viewer_id != conn.viewer_id:
                c.push(notice)

    def _start_busy(self, conn: _Conn, coro) -> None:
        """每个连接同一时刻只换一次视频；正在换就提示请稍候。"""
        if conn.busy is not None and not conn.busy.done():
            coro.close()
            conn.push({"type": "error", "message": CHANGING_MSG})
        else:
            conn.busy = asyncio.get_running_loop().create_task(coro)

    def _handle_vod(self, conn: _Conn, kind: str, data: dict) -> None:
        room = self.rooms.get(conn.room_id)
        if room is None or room.video.vod is None:
            return
        info = room.video.vod
        is_host, can_control = self._you(room, conn.viewer_id)
        if kind == "episode":
            index = data.get("index")
            if not (is_host and type(index) is int and 0 <= index < info.show.episode_total(info.line)):
                return
            self._start_busy(conn, self._vod_switch(conn, kind, index))
        elif kind == "next_line":
            if is_host:
                self._start_busy(conn, self._vod_switch(conn, kind))
        elif kind == "resume":
            snap = info.resume
            if (can_control and snap is not None and resume_target(info.show, info.line, snap) is not None
                    and _finite(snap.position)):
                self._start_busy(conn, self._vod_switch(conn, kind))

    # ---------------- 换片、片单 ----------------
    def _handle_queue(self, conn: _Conn, kind: str, data: dict) -> None:
        room = self.rooms.get(conn.room_id)
        if room is None:
            return
        rid, vid = conn.room_id, conn.viewer_id
        is_host, can_control = self._you(room, vid)
        if kind == "search":
            query = data.get("query")
            if not (can_control and self.vod_search is not None and isinstance(query, str)):
                return
            query = query.strip()[:SEARCH_MAX_LEN]
            now = time.monotonic()
            if not query or (conn.searching is not None and not conn.searching.done()):
                return
            if now - conn.searched_at < SEARCH_MIN_INTERVAL:
                conn.push({"type": "search_results", "query": query, "results": [], "error": "搜得太快了，稍等一下"})
                return
            conn.searched_at = now
            conn.searching = asyncio.get_running_loop().create_task(self._search(conn, query))
        elif kind in ("switch_show", "queue_add"):
            index = data.get("index")
            if type(index) is not int or not 0 <= index < len(conn.results):
                return
            show = conn.results[index]
            if kind == "switch_show":
                if is_host:
                    self._start_busy(conn, self._show_switch(conn, show))
                return
            status = self.rooms.queue_add(rid, vid, show)
            text = QUEUE_ADD_MSG[status].format(title=show.title, limit=QUEUE_MAX)
            conn.push({"type": "notice" if status == "ok" else "error", "message": text})
        else:
            item_id = data.get("id")
            if not isinstance(item_id, str):
                return
            if kind == "queue_remove":
                self.rooms.queue_remove(rid, vid, item_id)
            elif kind == "queue_move":
                delta = data.get("delta")
                if type(delta) is int:
                    self.rooms.queue_move(rid, vid, item_id, delta)
            elif is_host:
                item = self.rooms.queue_item(rid, item_id)
                if item is not None:
                    self._start_busy(conn, self._show_switch(conn, item.show, item_id))

    async def _search(self, conn: _Conn, query: str) -> None:
        try:
            shows = (await self.vod_search.search(query))[:SEARCH_RESULTS_MAX]
        except SearchUnavailable as e:
            conn.push({"type": "search_results", "query": query, "results": [], "error": e.message})
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("watch room search failed")
            conn.push({"type": "search_results", "query": query, "results": [], "error": "搜索失败，请稍后再试"})
            return
        room = self.rooms.get(conn.room_id)
        store = self.recorder.store if self.recorder is not None else None
        conn.results = list(shows)
        results = []
        for s in shows:
            p = store.get(room.progress_scope(), s.key) if store is not None and room is not None else None
            results.append({"title": s.title, "year": s.year, "type_name": s.type_name,
                            "episodes": s.episode_count, "seen": seen_text(p) if p is not None else None})
        conn.push({"type": "search_results", "query": query, "results": results})

    def _snapshot(self, room: Room, show: Show):
        store = self.recorder.store if self.recorder is not None else None
        return store.get(room.progress_scope(), show.key) if store is not None else None

    async def _show_switch(self, conn: _Conn, show: Show, item_id: str | None = None) -> None:
        """房主换片（搜索结果或片单里的一部）：从第 1 集开始、暂停；这里看过的话带上续看快照。"""
        rid, vid = conn.room_id, conn.viewer_id
        try:
            room = self.rooms.get(rid)
            if room is None:
                return
            video, playlist = await self.prepare_vod(show, 0, show.start_line(), self._snapshot(room, show))
            room = self.rooms.get(rid)
            if room is None or not self.rooms.change_video(rid, vid, video):
                return
            self.attach_playlist(room, playlist)
            if item_id is not None:
                self.rooms.queue_take(rid, item_id)
            self._notice(rid, SWITCHED_SHOW.format(title=show.title))
        except PlaylistError as e:
            conn.push({"type": "error", "message": e.message, "detail": e.detail})
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("watch show switch failed")
            conn.push({"type": "error", "message": "换片失败，请稍后再试"})

    # ---------------- vod ----------------
    async def prepare_vod(self, show: Show, episode: int, start_line: int = 0,
                          resume: object | None = None, ref_line: int | None = None) -> tuple[Video, Playlist]:
        """从 start_line 起找能播这一集的线路，返回 (vod 视频, 改写过的播放列表)；
        都不能播或超过 vod_prepare_timeout 秒抛 PlaylistError。建房、选集、换片源、续看、自动下一集都走这里。
        episode 是 ref_line（默认 start_line）上的序号；落到别的线路时换算成那条线路上的序号（Show.locate）。"""
        if ref_line is None:
            ref_line = start_line % len(show.lines) if show.lines else 0
        try:
            line, playlist = await asyncio.wait_for(
                find_playable(self._vod_http(), show, episode, start_line, self.origin, self.allow_http, ref_line),
                self.vod_prepare_timeout)
        except asyncio.TimeoutError:
            log.info("watch vod prepare timed out (%r episode %d)", show.title, episode)
            raise PlaylistError(NO_PLAYABLE, f"{self.vod_prepare_timeout:g} 秒内没找到能播的线路，资源站太慢") from None
        return vod_video(VodInfo(show, show.locate(ref_line, episode, line), line, resume), playlist.duration), playlist

    async def fetch_vod_key(self, url: str) -> bytes:
        """取一把密钥（离线下载用）；失败抛 PlaylistError。"""
        return await fetch_key(self._vod_http(), url, self.allow_http)

    def attach_playlist(self, room: Room, playlist: Playlist) -> None:
        """把播放列表缓存在房间当前版本下；每次换视频成功后都要调用。"""
        self._playlists[(room.room_id, room.version)] = playlist

    async def _vod_switch(self, conn: _Conn, kind: str, index: int | None = None) -> None:
        rid, vid = conn.room_id, conn.viewer_id
        try:
            room = self.rooms.get(rid)
            if room is None or room.video.vod is None:
                return
            info, version = room.video.vod, room.version
            if kind == "resume" and info.resume is None:
                return
            target = resume_target(info.show, info.line, info.resume) if kind == "resume" else None
            if kind == "resume" and target is None:
                return
            if kind == "resume" and target == (info.line, info.episode):
                # 已经在快照那一集：不重新取播放列表，沿用当前版本的缓存
                playlist = self._playlists.get((rid, version))
                if self.rooms.resume(rid, vid, room.video, info.resume.position) and playlist is not None:
                    self.attach_playlist(room, playlist)
                return
            if kind == "episode":
                video, playlist = await self.prepare_vod(info.show, index, info.line, info.resume)
            elif kind == "next_line":
                video, playlist = await self.prepare_vod(info.show, info.episode, info.line + 1, info.resume,
                                                         ref_line=info.line)
            else:
                video, playlist = await self.prepare_vod(info.show, target[1], target[0], info.resume)
            room = self.rooms.get(rid)
            if room is None or room.video.vod is None:
                return
            if kind == "episode":
                ok = self.rooms.change_video(rid, vid, video)
            elif kind == "next_line":
                if room.version != version:
                    return      # 取片源期间已经换了集，这条线路的播放列表已经不对了
                pos = room.playback.position_at(self.rooms.clock(), room.video.duration)
                ok = self.rooms.change_video(rid, vid, video, position=pos, playing=room.playback.playing)
            else:
                ok = self.rooms.resume(rid, vid, video, info.resume.position)
            if ok:
                self.attach_playlist(room, playlist)
        except PlaylistError as e:
            conn.push({"type": "error", "message": e.message, "detail": e.detail})
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("watch vod %s failed", kind)
            conn.push({"type": "error", "message": "换视频失败，请稍后再试"})

    def _start_auto_next(self, room: Room) -> None:
        """rooms 的同步回调里调用：记下当前版本号，后台准备下一集；已经是最后一集就接着放片单。"""
        info = room.video.vod
        if info is None:
            return
        last = info.episode + 1 >= info.show.episode_total(info.line)
        if last and not room.queue:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.warning("watch auto-next skipped: no running event loop (room=%s)", room.room_id)
            return
        coro = (self._auto_queue(room.room_id, room.version) if last
                else self._auto_next(room.room_id, room.version, info))
        task = loop.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _auto_next(self, room_id: str, expected_version: int, info: VodInfo) -> None:
        try:
            video, playlist = await self.prepare_vod(info.show, info.episode + 1, info.line, info.resume)
        except PlaylistError as e:
            log.info("watch auto-next: no playable source for next episode (room=%s): %s", room_id, e.detail)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("watch auto-next failed (room=%s)", room_id)
            return
        room = self.rooms.get(room_id)
        if room is not None and self.rooms.advance(room_id, expected_version, video):
            self.attach_playlist(room, playlist)

    async def _auto_queue(self, room_id: str, expected_version: int) -> None:
        """片单接力：依次试片单里的片，第一部能播的从第 1 集开始放；放不了的跳过并拿掉。"""
        while True:
            room = self.rooms.get(room_id)
            if room is None or room.version != expected_version or not room.queue:
                return
            item = room.queue[0]
            try:
                video, playlist = await self.prepare_vod(item.show, 0, item.show.start_line(),
                                                         self._snapshot(room, item.show))
            except PlaylistError as e:
                log.info("watch queue: no playable source for %r (room=%s): %s", item.show.title, room_id, e.detail)
                if self.rooms.queue_take(room_id, item.item_id):
                    self._notice(room_id, QUEUE_SKIPPED.format(title=item.show.title))
                continue
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("watch queue auto-play failed (room=%s)", room_id)
                return
            room = self.rooms.get(room_id)
            if room is not None and self.rooms.advance(room_id, expected_version, video):
                self.attach_playlist(room, playlist)
                self.rooms.queue_take(room_id, item.item_id)
                self._notice(room_id, QUEUE_NEXT.format(title=item.show.title))
            return

    async def _vod_lookup(self, request: web.Request) -> tuple[Room, int, Playlist]:
        """/vod/{room}/{version}/… 共用：房间必须存在、是 vod、版本是当前版本；播放列表没缓存就取一次。
        不满足 → 404；取不到 → 502，正文是给用户看的原因。"""
        room = self.rooms.get(request.match_info["room_id"])
        try:
            version = int(request.match_info["version"])
        except ValueError:
            raise web.HTTPNotFound()
        if room is None or room.video.vod is None or version != room.version:
            raise web.HTTPNotFound()
        if self._geo_block(request, room.room_id) is not None:
            raise web.HTTPForbidden(text=BLOCKED_MSG)
        key = (room.room_id, version)
        playlist = self._playlists.get(key)
        if playlist is None:
            lock = self._playlist_locks.setdefault(key, asyncio.Lock())
            async with lock:
                playlist = self._playlists.get(key)
                if playlist is None:
                    try:
                        playlist = await fetch_playlist(self._vod_http(), room.video.url, self.allow_http)
                    except PlaylistError as e:
                        log.warning("watch vod playlist unavailable (room=%s): %s", room.room_id, e.detail)
                        raise web.HTTPBadGateway(text=e.text)
                    if room.closed or room.version != version:
                        raise web.HTTPNotFound()
                    self._playlists[key] = playlist
        return room, version, playlist

    async def _vod(self, request: web.Request) -> web.StreamResponse:
        _room, _version, playlist = await self._vod_lookup(request)
        # Chromecast 的接收端（Google 的页面）跨域来取这份列表，所以要放开 CORS；
        # 列表里没有任何秘密，片段地址本来就在资源站 CDN 上。
        return web.Response(text=playlist.text, content_type="application/vnd.apple.mpegurl",
                            headers={"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"})

    # ---------------- 电视直播 ----------------
    async def prepare_tv(self, channel: Channel, order: list[Candidate] | None = None,
                         start: int = 0, bad: set[int] = frozenset()) -> Video:
        """从 order[start] 起依次（绕圈、跳过 bad、每个最多一次）探测，第一个能播的做成 tv 视频；
        都不能播或超过 tv_prepare_timeout 秒抛 TvUnavailable。建房、手动换源、自动换源都走这里。
        这次探测失败的源也记进返回的 TvInfo.bad，之后自动换源不再先去探它们（手动绕回开头时才清空）。"""
        order = list(channel.ordered() if order is None else order)
        bad = set(bad)

        async def find() -> int | None:
            probe = functools.partial(tv_stream.probe, self._tv_http(), ip_allowed=self.ip_allowed)
            n = len(order)
            for k in range(n):
                i = (start + k) % n
                if i in bad:
                    continue
                if await probe(order[i]):
                    return i
                bad.add(i)
            return None

        try:
            index = await asyncio.wait_for(find(), self.tv_prepare_timeout)
        except asyncio.TimeoutError:
            log.info("watch tv prepare timed out (%r)", channel.name)
            index = None
        if index is None:
            raise TvUnavailable()
        return tv_video(TvInfo(channel, order, index, bad))

    def _tv_conns(self, room_id: str, host_only: bool = False) -> list[_Conn]:
        room = self.rooms.get(room_id)
        conns = list(self.conns.get(room_id, ()))
        if host_only:
            conns = [c for c in conns if room is not None and c.viewer_id == room.host_id]
        return conns

    def _handle_tv(self, conn: _Conn, kind: str, data: dict) -> None:
        room = self.rooms.get(conn.room_id)
        if room is None or room.video.tv is None:
            return
        if kind == "tv_next":
            if self._you(room, conn.viewer_id)[0] and len(room.video.tv.order) > 1:
                if not self._start_tv_switch(room.room_id, room.version, manual=True):
                    conn.push({"type": "error", "message": CHANGING_MSG})
            return
        version = data.get("version")
        if type(version) is not int or version != room.version or conn.viewer_id not in room.members:
            return
        last = self._tv_last_switch.get(room.room_id)
        if last is not None and time.monotonic() - last < STALL_COOLDOWN:
            return
        self._start_tv_switch(room.room_id, version, manual=False)

    def _start_tv_switch(self, room_id: str, version: int, manual: bool) -> bool:
        """后台换源；同一房间已经在换就不再开（返回 False）。占位在同步代码里做，两条消息挨着到也只开一个。"""
        if room_id in self._tv_switching:
            return False
        self._tv_switching.add(room_id)
        task = asyncio.get_running_loop().create_task(self._tv_switch(room_id, version, manual))
        self._tasks.add(task)

        def done(t: asyncio.Task) -> None:
            # 用回调而不是 finally 清占位：任务还没开始就被取消时 finally 不会跑
            self._tasks.discard(t)
            self._tv_switching.discard(room_id)
        task.add_done_callback(done)
        return True

    async def _tv_switch(self, room_id: str, version: int, manual: bool) -> None:
        room = self.rooms.get(room_id)
        if room is None or room.video.tv is None or room.version != version:
            return
        info = room.video.tv
        if manual:
            if len(info.order) <= 1:
                return
            start = info.index + 1
            if start == len(info.order):
                start, bad = 0, set()      # 绕回开头：之前判坏的源也再给一次机会
            else:
                bad = set(info.bad)
        else:
            start, bad = info.index + 1, info.bad | {info.index}
        try:
            if len(bad) >= len(info.order):
                raise TvUnavailable()
            video = await self.prepare_tv(info.channel, info.order, start=start, bad=bad)
        except TvUnavailable as e:
            log.info("watch tv switch: no playable source (room=%s, manual=%s)", room_id, manual)
            room = self.rooms.get(room_id)
            if room is None or room.version != version or room.video.tv is None:
                return      # 找源期间房间关了或视频换了：这条错误已经过时
            if not manual:
                # 失败的自动换源也计入冷却，否则全坏的台每次 tv_stall 都会重新探测、重复广播错误
                self._tv_last_switch[room_id] = time.monotonic()
            msg = {"type": "error", "message": e.message}
            for c in self._tv_conns(room_id, host_only=manual):
                c.push(msg)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("watch tv switch failed (room=%s)", room_id)
            return
        if manual and video.tv.index == info.index:
            # 别的源全都不行，绕一圈又回到正在播的这个：不换版本、不说“已切换”，只告诉房主
            log.info("watch tv switch: no other playable source (room=%s)", room_id)
            room = self.rooms.get(room_id)
            if room is None or room.version != version or room.video.tv is None:
                return
            msg = {"type": "error", "message": NO_TV_SOURCE}
            for c in self._tv_conns(room_id, host_only=True):
                c.push(msg)
            return
        if self.rooms.switch_tv(room_id, version, video):
            self._tv_last_switch[room_id] = time.monotonic()
            log.info("watch tv switched (room=%s, manual=%s): line %d → %d",
                     room_id, manual, info.index, video.tv.index)
            msg = {"type": "notice", "message": TV_SWITCHED}
            for c in self._tv_conns(room_id):
                c.push(msg)

    def _tv_stream(self, request: web.Request) -> tuple[Room, int, tv_relay.LiveStream]:
        """校验房间和版本，取（没有就建）这个版本的直播流；不合法一律 404。"""
        room = self.rooms.get(request.match_info["room_id"])
        try:
            version = int(request.match_info["version"])
        except ValueError:
            raise web.HTTPNotFound(headers=TV_HEADERS)
        if room is None or room.video.tv is None or version != room.version:
            raise web.HTTPNotFound(headers=TV_HEADERS)
        if self._geo_block(request, room.room_id) is not None:
            raise web.HTTPForbidden(text=BLOCKED_MSG, headers=TV_HEADERS)
        key = (room.room_id, version)
        stream = self._tv_streams.get(key)
        if stream is None:
            info = room.video.tv
            stream = self._tv_streams[key] = tv_relay.LiveStream(
                self._tv_http(), info.order[info.index], f"/tv/{room.room_id}/{version}",
                ip_allowed=self.ip_allowed)
        return room, version, stream

    def _check_dead(self, room: Room, version: int, stream: tv_relay.LiveStream) -> None:
        """流判死了：每个 (房间, 版本) 只发起一次自动换源（不受 tv_stall 冷却限制）。"""
        key = (room.room_id, version)
        if stream.dead_reason is None or key in self._tv_dead_seen:
            return
        if room.closed or room.version != version:
            return
        if self._start_tv_switch(room.room_id, version, manual=False):
            self._tv_dead_seen.add(key)

    async def _tv_playlist(self, request: web.Request) -> web.StreamResponse:
        room, version, stream = self._tv_stream(request)
        try:
            text = await stream.playlist()
        except tv_stream.StreamError:
            raise web.HTTPBadGateway(headers=TV_HEADERS)
        finally:
            self._check_dead(room, version, stream)
        return web.Response(text=text, content_type="application/vnd.apple.mpegurl", headers=TV_HEADERS)

    async def _tv_segment(self, request: web.Request) -> web.StreamResponse:
        room, version, stream = self._tv_stream(request)
        try:
            n = int(request.match_info["n"])
        except ValueError:
            raise web.HTTPNotFound(headers=TV_HEADERS)
        try:
            body, ctype = await stream.segment(n)
        except KeyError:
            raise web.HTTPNotFound(headers=TV_HEADERS)
        except tv_stream.StreamError:
            raise web.HTTPBadGateway(headers=TV_HEADERS)
        finally:
            self._check_dead(room, version, stream)
        return web.Response(body=body, content_type=ctype, headers=TV_HEADERS)
    async def _vod_key(self, request: web.Request) -> web.StreamResponse:
        """播放列表里第 n 把密钥：按 (房间, 版本, n) 缓存，只向播放列表里记下的地址取。"""
        room, version, playlist = await self._vod_lookup(request)
        index = int(request.match_info["index"])
        if index >= len(playlist.keys):
            raise web.HTTPNotFound()
        cache_key = (room.room_id, version, index)
        data = self._keys.get(cache_key)
        if data is None:
            try:
                data = await fetch_key(self._vod_http(), playlist.keys[index], self.allow_http)
            except PlaylistError as e:
                log.warning("watch vod key unavailable (room=%s): %s", room.room_id, e.detail)
                raise web.HTTPBadGateway(text=e.text)
            self._keys[cache_key] = data
        return web.Response(body=data, content_type="application/octet-stream",
                            headers={"Cache-Control": "no-store"})

    # ---------------- B 站转流 ----------------
    async def _get_streams(self, room: Room, version: int, stale: DashStreams | None = None) -> DashStreams:
        """取 (room, version) 的播放地址缓存；过期（或是 stale 那份）就重新取，同一时刻只取一次。"""
        key = (room.room_id, version)
        lock = self._stream_locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._streams.get(key)
            if cached is not None and cached is not stale and time.time() < cached.expires_at - REFRESH_MARGIN:
                return cached
            fresh = await self.sources.bili_streams(room.video)
            if room.closed or room.version != version:
                raise VideoUnavailable("视频已更换")
            self._streams[key] = fresh
            return fresh

    async def _bili(self, request: web.Request) -> web.StreamResponse:
        room = self.rooms.get(request.match_info["room_id"])
        name = request.match_info["name"]
        try:
            version = int(request.match_info["version"])
        except ValueError:
            raise web.HTTPNotFound()
        if (room is None or room.video.source != "bilibili" or version != room.version
                or name not in ("manifest.mpd", "video", "audio")):
            raise web.HTTPNotFound()
        if self._geo_block(request, room.room_id) is not None:
            raise web.HTTPForbidden(text=BLOCKED_MSG)
        try:
            streams = await self._get_streams(room, version)
        except VideoUnavailable as e:
            log.warning("watch bili streams unavailable (room=%s): %s", room.room_id, e)
            raise web.HTTPBadGateway(text=e.message)
        if name == "manifest.mpd":
            return web.Response(text=build_mpd(streams, room.room_id, version), content_type="application/dash+xml",
                                headers={"Cache-Control": "no-store"})
        return await self._proxy(request, room, version, name, streams)

    async def _open_upstream(self, streams: DashStreams, kind: str, headers: dict):
        urls = ([streams.video_url, *streams.video_backup] if kind == "video"
                else [streams.audio_url, *streams.audio_backup])
        session = self._http()
        for url in urls:
            if not url:
                continue
            try:
                return await session.get(url, headers=headers, allow_redirects=True)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.info("watch bili upstream connect failed (%s), trying next", type(e).__name__)
        return None

    async def _proxy(self, request: web.Request, room: Room, version: int, kind: str,
                     streams: DashStreams) -> web.StreamResponse:
        headers = {"Referer": BILI_REFERER, "User-Agent": USER_AGENT}
        rng = request.headers.get("Range")
        if rng:
            headers["Range"] = rng
        upstream = await self._open_upstream(streams, kind, headers)
        if upstream is not None and upstream.status == 403:
            upstream.release()
            try:
                streams = await self._get_streams(room, version, stale=streams)
            except VideoUnavailable:
                raise web.HTTPBadGateway()
            upstream = await self._open_upstream(streams, kind, headers)
        if upstream is None:
            raise web.HTTPBadGateway()
        try:
            resp = web.StreamResponse(status=upstream.status)
            for h in ("Content-Range", "Content-Length", "Content-Type", "Accept-Ranges"):
                if h in upstream.headers:
                    resp.headers[h] = upstream.headers[h]
            await resp.prepare(request)
            async for chunk in upstream.content.iter_chunked(CHUNK):
                await resp.write(chunk)
                self.bili_bytes += len(chunk)
            await resp.write_eof()
            return resp
        except (ConnectionResetError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            log.debug("watch bili proxy aborted: %s", type(e).__name__)
            return resp
        finally:
            upstream.release()

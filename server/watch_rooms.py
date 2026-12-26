"""一起看视频的房间状态（与 Discord、网络层无关，便于单独测试）。

规则：进房默认只能看；只有房主能开关别人的控制权、换视频；控制权 = 播放、暂停、拖进度条。
房主交接：房主不在时自动交给最早进来的人，电视（Member.tv）排在手机、电脑后面；自动交出去的房主
（host_auto）遇到用过房主链接的人（owner_viewer_id）回来、或有手机电脑进来顶替电视时会让出来。
房主亲手交出去的（transfer_host）不会被抢回。
片单（Room.queue）：有控制权的人往里加片，房主删、调顺序；当前这部播完最后一集，网络层接着放片单第一部。
网络层通过 RoomManager.listeners 订阅状态变化（kind: members/playback/video/permissions/host/queue/closed/finished）；
finished = 在线的 vod 房间播到结尾（只通知一次，由网络层决定要不要自动下一集）。
"""
from __future__ import annotations

import logging
import math
import random
import secrets
import time
from dataclasses import dataclass, field
from typing import Callable

from tv_channels import Candidate, Channel
from vod_search import Show

log = logging.getLogger(__name__)

GRACE_SECONDS = 30        # 断线宽限（按 viewer_id，同一浏览器多个标签页算一个人）
EMPTY_TTL_SECONDS = 600   # 空房保留时间
QUEUE_MAX = 20            # 片单最多几部
_ROOM_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
_ROOM_ID_LEN = 6

_ADJECTIVES = ["快乐的", "安静的", "勇敢的", "好奇的", "迷糊的", "优雅的", "机灵的", "淡定的", "害羞的", "活泼的",
               "慵懒的", "热情的", "神秘的", "善良的", "调皮的", "敏捷的", "温柔的", "傲娇的", "可爱的", "沉稳的"]
_ANIMALS = ["企鹅", "海豚", "熊猫", "狐狸", "兔子", "刺猬", "松鼠", "水獭", "考拉", "猫头鹰",
            "柴犬", "鲸鱼", "海豹", "浣熊", "鸭子", "羊驼", "河马", "仓鼠", "蜜蜂", "章鱼"]


class RoomsFull(Exception):
    """同时在播 B 站的房间已达上限。"""

    def __init__(self, limit: int):
        super().__init__(f"B 站房间已满（上限 {limit}）")
        self.limit = limit


class TvRoomsFull(Exception):
    """同时在播直播的房间已达上限。"""

    def __init__(self, limit: int):
        super().__init__(f"直播房间已满（最多 {limit} 个），请稍后再试")
        self.limit = limit


@dataclass
class VodInfo:
    show: Show
    episode: int                   # 从 0 开始；line 这条线路上的序号（带名字的分段各线路顺序不同，见 Show.numbered）
    line: int                      # show.lines 的下标
    resume: object | None = None   # 建房时的观看进度快照（Progress），房间只存不改


def vod_title(show: Show, episode: int, line: int = 0) -> str:
    if show.episode_count == 1:
        return show.title
    return f"{show.title} · {show.episode_name(line, episode)}"


def vod_video(info: VodInfo, duration: float) -> Video:
    return Video(source="vod", id=info.show.key, page=info.episode + 1,
                 title=vod_title(info.show, info.episode, info.line),
                 duration=duration, url=info.show.lines[info.line].episodes[info.episode].url, vod=info)


@dataclass
class TvInfo:
    channel: Channel
    order: list[Candidate]         # 建房时 channel.ordered() 的快照；换源就沿着它往下走
    index: int                     # order 的下标
    bad: set[int] = field(default_factory=set)


def tv_video(info: TvInfo) -> Video:
    return Video(source="tv", id=info.channel.key, page=1, title=info.channel.name, duration=None,
                 url=info.order[info.index].url, tv=info)


@dataclass
class Video:
    source: str          # "bilibili" | "youtube" | "vod" | "tv"
    id: str
    page: int
    title: str
    duration: float | None
    url: str
    vod: VodInfo | None = None   # source == "vod" 时才有
    tv: TvInfo | None = None     # source == "tv" 时才有


@dataclass
class QueueItem:
    show: Show
    by: str              # 谁加的（房间里的名字，只给人看）
    item_id: str = field(default_factory=lambda: secrets.token_urlsafe(6))


@dataclass
class Member:
    viewer_id: str       # 凭据：只发给本人（welcome），拿着它就能以这个身份重连
    name: str
    joined_at: float
    can_control: bool = False
    connections: int = 0
    gone_since: float | None = None
    public_id: str = field(default_factory=lambda: secrets.token_urlsafe(8))   # 公开 id：members 列表、grant 用
    tv: bool = False     # 绑定过的电视（网页自报）：自动交房主时排最后


@dataclass
class Playback:
    playing: bool
    position: float
    at: float
    auto: bool = False   # 房主网页卡顿恢复后自动发的 seek（不是人手动操作）：观众网页不跟着跳

    def position_at(self, now: float, duration: float | None) -> float:
        """播放中按时间推进，夹到 [0, duration]。"""
        pos = self.position + (max(0.0, now - self.at) if self.playing else 0.0)
        if duration is not None:
            pos = min(pos, duration)
        return max(0.0, pos)


@dataclass
class Room:
    room_id: str
    channel_id: int
    creator_id: int
    creator_name: str
    owner_key: str
    video: Video
    playback: Playback
    members: dict[str, Member] = field(default_factory=dict)
    host_id: str | None = None
    key_used: bool = False
    message_id: int | None = None
    empty_since: float | None = None
    closed: bool = False
    version: int = 0                      # 每次换视频 +1
    finished_version: int | None = None   # 已经通知过 finished 的 version
    owner_viewer_id: str | None = None    # 用房主链接拿回房主身份的人；他断线超过宽限期再回来仍认得
    host_auto: bool = False               # 现在的房主是自动交接来的（不是房主链接、也不是亲手交的）
    app_user: str | None = None           # App 用户 id；Discord 开的房间为 None（App 房间的房主密钥可反复找回房主）
    created_at: float = 0.0               # 建房时间（clock），管理后台显示「开了多久」
    queue: list[QueueItem] = field(default_factory=list)   # 片单：当前这部播完后依次放
    now: Callable[[], float] = field(default=time.time, repr=False)

    def progress_scope(self) -> int | str:
        """续看进度记在哪：没关联 Discord 的 App 房间（channel_id 为 0）按 App 用户，其余按频道。"""
        if self.app_user and self.channel_id == 0:
            return f"app:{self.app_user}"
        return self.channel_id

    def present(self) -> list[Member]:
        """在房间里的人：有连接，或断线还在宽限期内；按进房顺序。"""
        now = self.now()
        out = [m for m in self.members.values()
               if m.connections > 0 or (m.gone_since is not None and now - m.gone_since < GRACE_SECONDS)]
        return sorted(out, key=lambda m: m.joined_at)

    def viewer_count(self) -> int:
        return len(self.present())

    def host_name(self) -> str:
        """房主是用过房主链接的人 / 没房主 → 发起人名字；否则是房主的随机名字。"""
        host = self.members.get(self.host_id) if self.host_id else None
        if host is None or host.viewer_id == self.owner_viewer_id:
            return self.creator_name
        return host.name


def random_name(taken: set[str], rng: random.Random | None = None) -> str:
    """随机名字，如“快乐的企鹅”；taken 里已有的不重复，组合用完就加数字后缀。"""
    rng = rng or random
    free = [a + b for a in _ADJECTIVES for b in _ANIMALS if a + b not in taken]
    if free:
        return rng.choice(free)
    base = rng.choice(_ADJECTIVES) + rng.choice(_ANIMALS)
    n = 2
    while f"{base}{n}" in taken:
        n += 1
    return f"{base}{n}"


class RoomManager:
    def __init__(self, clock: Callable[[], float] = time.time, max_bili_rooms: int = 2,
                 max_tv_rooms: int = 2):
        self.clock = clock
        self.max_bili_rooms = max_bili_rooms
        self.max_tv_rooms = max_tv_rooms
        self.rooms: dict[str, Room] = {}
        self.listeners: list[Callable[[Room, str], None]] = []

    # ---------------- 内部 ----------------
    def _notify(self, room: Room, kind: str) -> None:
        for fn in list(self.listeners):
            try:
                fn(room, kind)
            except Exception:
                log.exception("watch room listener failed (kind=%s)", kind)

    def _bili_count(self, exclude: Room | None = None) -> int:
        return sum(1 for r in self.rooms.values()
                   if not r.closed and r is not exclude and r.video.source == "bilibili")

    def _check_bili(self, video: Video, exclude: Room | None = None) -> None:
        if video.source == "bilibili" and self._bili_count(exclude) >= self.max_bili_rooms:
            raise RoomsFull(self.max_bili_rooms)

    def _tv_count(self, exclude: Room | None = None) -> int:
        return sum(1 for r in self.rooms.values()
                   if not r.closed and r is not exclude and r.video.source == "tv")

    def _check_tv(self, video: Video, exclude: Room | None = None) -> None:
        if video.source == "tv" and self._tv_count(exclude) >= self.max_tv_rooms:
            raise TvRoomsFull(self.max_tv_rooms)

    def check_tv(self) -> None:
        """直播名额已满就抛 TvRoomsFull。bot 在探测前先查一次，免得白等；create 仍然再查（防并发）。"""
        if self._tv_count() >= self.max_tv_rooms:
            raise TvRoomsFull(self.max_tv_rooms)

    def _ensure_host(self, room: Room) -> bool:
        """房主不在房间里就交给最早进来的人（电视排最后）；自动交给电视的房主，有手机电脑在时让给他们；
        房间空了就没有房主。返回房主是否变了。"""
        present = room.present()
        old = room.host_id
        people = [m for m in present if not m.tv]
        host = room.members.get(old) if old else None
        if not present:
            room.host_id = None
            room.host_auto = False
        elif host is None or host not in present:
            room.host_id = (people or present)[0].viewer_id
            room.host_auto = True
        elif host.tv and room.host_auto and people:
            room.host_id = people[0].viewer_id
        return room.host_id != old

    def _is_host(self, room: Room, viewer_id: str) -> bool:
        return room.host_id is not None and room.host_id == viewer_id

    # ---------------- 对外 ----------------
    def create(self, channel_id, creator_id, creator_name, video: Video, app_user: str | None = None) -> Room:
        self._check_bili(video)
        self._check_tv(video)
        now = self.clock()
        while True:
            room_id = "".join(secrets.choice(_ROOM_ALPHABET) for _ in range(_ROOM_ID_LEN))
            if room_id not in self.rooms:
                break
        room = Room(room_id=room_id, channel_id=channel_id, creator_id=creator_id, creator_name=creator_name,
                    owner_key=secrets.token_urlsafe(16), video=video,
                    playback=Playback(False, 0.0, now), empty_since=now, created_at=now, now=self.clock,
                    app_user=app_user)
        self.rooms[room_id] = room
        log.info("watch room %s created: %s %r (channel %s)", room_id, video.source, video.title, channel_id)
        return room

    def adopt(self, room: Room) -> bool:
        """把重启前存盘的房间接回来（见 watch_store）。不查 B 站 / 直播名额：它们重启前就占着了。
        房间号已经在用返回 False。"""
        if room.room_id in self.rooms:
            return False
        self.rooms[room.room_id] = room
        log.info("watch room %s restored: %s %r (channel %s, %d member(s) expected back)", room.room_id,
                 room.video.source, room.video.title, room.channel_id, len(room.present()))
        return True

    def get(self, room_id: str) -> Room | None:
        room = self.rooms.get(room_id)
        return room if room and not room.closed else None

    def active(self) -> list[Room]:
        return [r for r in self.rooms.values() if not r.closed]

    def connect(self, room_id, viewer_id: str | None, key: str | None, tv: bool = False) -> Member:
        """tv：网页说自己是绑定过的电视。用过房主链接的人回来（同一个 viewer_id，哪怕断线已经超过宽限期）
        拿回自动交出去的房主。"""
        room = self.get(room_id)
        if room is None:
            raise KeyError(room_id)
        now = self.clock()
        # 先判断房主链接再改状态；key 来自网络，非 str 当作没带，按字节比较避免非 ASCII 抛异常
        claim = (isinstance(key, str) and (not room.key_used or room.app_user is not None)
                 and secrets.compare_digest(key.encode("utf-8", "surrogatepass"), room.owner_key.encode("utf-8", "surrogatepass")))
        member = room.members.get(viewer_id) if isinstance(viewer_id, str) else None
        if member is None:
            # 房主断线超过宽限期被清掉了：viewer_id 只发给过本人，凭它认回来
            owner_back = isinstance(viewer_id, str) and viewer_id == room.owner_viewer_id
            vid = viewer_id if owner_back else secrets.token_urlsafe(12)
            name = random_name({m.name for m in room.members.values()})
            member = room.members[vid] = Member(vid, name, now)
        member.tv = bool(tv)
        member.connections += 1
        member.gone_since = None
        room.empty_since = None
        if claim:
            room.key_used = True
            room.owner_viewer_id = member.viewer_id
        if claim or (member.viewer_id == room.owner_viewer_id
                     and (room.host_auto or room.host_id not in room.members)):
            room.host_id = member.viewer_id
            room.host_auto = False
        self._ensure_host(room)
        self._notify(room, "members")
        self._notify(room, "host")
        return member

    def disconnect(self, room_id, viewer_id) -> None:
        room = self.get(room_id)
        member = room.members.get(viewer_id) if room else None
        if member is None or member.connections <= 0:
            return
        member.connections -= 1
        if member.connections == 0:
            member.gone_since = self.clock()
        self._notify(room, "members")

    def control(self, room_id, viewer_id, action: str, position: float | None, auto: bool = False) -> bool:
        """auto：房主网页自动把房间拉到自己位置的 seek；只有房主的 seek 才算，别的一律当手动。"""
        room = self.get(room_id)
        member = room.members.get(viewer_id) if room else None
        if member is None or not (member.can_control or self._is_host(room, viewer_id)):
            return False
        auto = bool(auto) and action == "seek" and self._is_host(room, viewer_id)
        if position is not None and (isinstance(position, bool) or not isinstance(position, (int, float))
                                     or not math.isfinite(position)):
            return False
        now = self.clock()
        pb = room.playback
        if room.video.source == "tv":
            # 直播没有进度：不能拖，播放/暂停时位置固定 0
            if action not in ("play", "pause"):
                return False
            room.playback = Playback(action == "play", 0.0, now)
            self._notify(room, "playback")
            return True
        if action == "seek":
            if position is None:
                return False
            playing, pos = pb.playing, position
        elif action in ("play", "pause"):
            playing = action == "play"
            pos = position if position is not None else pb.position_at(now, room.video.duration)
        else:
            return False
        if room.video.duration is not None:
            pos = min(pos, room.video.duration)
        room.playback = Playback(playing, max(0.0, float(pos)), now, auto)
        self._notify(room, "playback")
        return True

    def set_permission(self, room_id, actor_id, target_public_id, allowed: bool) -> bool:
        """actor_id 是房主的 viewer_id；目标用公开 id（public_id）指定。"""
        room = self.get(room_id)
        if room is None or not self._is_host(room, actor_id):
            return False
        target = next((m for m in room.members.values() if m.public_id == target_public_id), None)
        if target is None:
            return False
        target.can_control = bool(allowed)
        self._notify(room, "permissions")
        return True

    def transfer_host(self, room_id, actor_id, target_public_id) -> Member | None:
        """房主把房主身份交给房间里的另一个人（公开 id 指定，必须在场）。原房主保留控制权。
        成功返回新房主，否则 None。"""
        room = self.get(room_id)
        if room is None or not self._is_host(room, actor_id):
            return None
        target = next((m for m in room.present() if m.public_id == target_public_id), None)
        if target is None or target.viewer_id == actor_id:
            return None
        old = room.members.get(actor_id)
        if old is not None:
            old.can_control = True
        room.host_id = target.viewer_id
        room.host_auto = False
        self._notify(room, "host")
        return target

    def _set_video(self, room: Room, video: Video, position: float, playing: bool) -> None:
        room.video = video
        room.version += 1
        pos = max(0.0, float(position))
        if video.duration is not None:
            pos = min(pos, video.duration)
        room.playback = Playback(playing, pos, self.clock())
        self._notify(room, "video")

    @staticmethod
    def _valid_position(position) -> bool:
        return (not isinstance(position, bool) and isinstance(position, (int, float))
                and math.isfinite(position))

    def change_video(self, room_id, actor_id, video: Video, position: float = 0.0, playing: bool = False) -> bool:
        room = self.get(room_id)
        if room is None or not self._is_host(room, actor_id) or not self._valid_position(position):
            return False
        self._check_bili(video, exclude=room)
        self._check_tv(video, exclude=room)
        self._set_video(room, video, position, playing)
        return True

    def resume(self, room_id, actor_id, video: Video, position: float) -> bool:
        """房主或有控制权的人，在 vod 房间里换到指定集并停在指定位置（暂停）。"""
        room = self.get(room_id)
        member = room.members.get(actor_id) if room else None
        if member is None or not (member.can_control or self._is_host(room, actor_id)):
            return False
        if room.video.source != "vod" or not self._valid_position(position):
            return False
        self._set_video(room, video, position, False)
        return True

    def advance(self, room_id: str, expected_version: int, video: Video) -> bool:
        """自动下一集：不看人，只认版本号；版本变了（有人手动切过）就丢弃。"""
        room = self.get(room_id)
        if room is None or room.video.source != "vod" or room.version != expected_version:
            return False
        self._set_video(room, video, 0.0, True)
        return True

    def switch_tv(self, room_id: str, expected_version: int, video: Video) -> bool:
        """直播换片源：不看人，只认版本号；版本变了（别人已经切过）就丢弃。"""
        room = self.get(room_id)
        if room is None or room.video.source != "tv" or room.version != expected_version:
            return False
        self._set_video(room, video, 0.0, room.playback.playing)
        return True

    # ---------------- 片单 ----------------
    def queue_add(self, room_id, actor_id, show: Show) -> str:
        """有控制权的人（含房主）加片。返回 ok / denied / full / dup。"""
        room = self.get(room_id)
        member = room.members.get(actor_id) if room else None
        if member is None or not (member.can_control or self._is_host(room, actor_id)):
            return "denied"
        if any(i.show.key == show.key for i in room.queue):
            return "dup"
        if len(room.queue) >= QUEUE_MAX:
            return "full"
        room.queue.append(QueueItem(show, member.name))
        self._notify(room, "queue")
        return "ok"

    def queue_item(self, room_id, item_id) -> QueueItem | None:
        room = self.get(room_id)
        return next((i for i in room.queue if i.item_id == item_id), None) if room else None

    def queue_remove(self, room_id, actor_id, item_id) -> bool:
        """房主删片。"""
        room = self.get(room_id)
        if room is None or not self._is_host(room, actor_id):
            return False
        return self.queue_take(room_id, item_id)

    def queue_take(self, room_id, item_id) -> bool:
        """不看人：片单里的片开始放了（或放不了被跳过），把它拿掉。"""
        room = self.get(room_id)
        item = self.queue_item(room_id, item_id)
        if item is None:
            return False
        room.queue.remove(item)
        self._notify(room, "queue")
        return True

    def queue_move(self, room_id, actor_id, item_id, delta: int) -> bool:
        """房主调顺序：delta 为 -1（往前）或 1（往后）。"""
        room = self.get(room_id)
        item = self.queue_item(room_id, item_id)
        if item is None or not self._is_host(room, actor_id) or delta not in (-1, 1):
            return False
        i = room.queue.index(item)
        j = i + delta
        if not 0 <= j < len(room.queue):
            return False
        room.queue[i], room.queue[j] = room.queue[j], room.queue[i]
        self._notify(room, "queue")
        return True

    def set_duration(self, room_id: str, value: float) -> bool:
        """播放器报告时长：只在视频还没有时长时接受（有限正数）；直播没有时长，一律不收。"""
        room = self.get(room_id)
        if room is None or room.video.duration is not None or room.video.source == "tv":
            return False
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            return False
        room.video.duration = float(value)
        self._notify(room, "video")
        return True

    def tick(self) -> None:
        now = self.clock()
        for room in list(self.rooms.values()):
            if room.closed:
                continue
            expired = [m for m in room.members.values()
                       if m.connections <= 0 and m.gone_since is not None and now - m.gone_since >= GRACE_SECONDS]
            for m in expired:
                del room.members[m.viewer_id]
            if expired:
                self._notify(room, "members")
            if self._ensure_host(room):
                self._notify(room, "host")
            if (room.video.source == "vod" and room.playback.playing and room.video.duration is not None
                    and room.finished_version != room.version and room.present()
                    and room.playback.position_at(now, room.video.duration) >= room.video.duration):
                room.finished_version = room.version
                self._notify(room, "finished")
            if not room.present() and room.empty_since is None:
                # 从最后一个人宽限期结束的那一刻开始算
                room.empty_since = max((m.gone_since + GRACE_SECONDS for m in expired), default=now)
            if room.empty_since is not None and now - room.empty_since >= EMPTY_TTL_SECONDS:
                self.close(room.room_id, f"empty for {EMPTY_TTL_SECONDS} s")

    def close(self, room_id: str, reason: str = "") -> None:
        """关闭房间：标记 closed、通知 listener（kind="closed"），并从 rooms 里删掉。reason 只进日志。"""
        room = self.rooms.pop(room_id, None)
        if room is None or room.closed:
            return
        room.closed = True
        log.info("watch room %s closed: %s (open for %.0f s, %d present, %s %r)", room_id, reason or "no reason given",
                 self.clock() - room.created_at, len(room.present()), room.video.source, room.video.title)
        self._notify(room, "closed")

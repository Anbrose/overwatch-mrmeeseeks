"""一起看按频道记录的观看进度（只记按片名搜索的 vod 房间），用于下次续看。

存储形状：{"<channel_id>" 或 "app:<App 用户 id>"（没关联 Discord 的 App 用户）: {"<show key>": {"title", "episode", "position", "updated_at", "label"}}}
label 只有带名字的分段（综艺的「第3期上」之类，见 Show.numbered）才有：这类片子各线路顺序不同，
序号 episode 只在当时那条线路上有意义，续看要按 label 找回同一段。
本模块不依赖 watch_ui（watch_ui 会反过来用它），所以自带时间格式化。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from vod_search import Show
from watch_rooms import Room, RoomManager

log = logging.getLogger(__name__)

MIN_POSITION = 30.0       # 少于 30 秒不算看过
RECORD_INTERVAL = 30.0    # 播放中每隔这么久记一次
_TZ = ZoneInfo("Australia/Sydney")


@dataclass
class Progress:
    title: str
    episode: int       # 从 0 开始
    position: float
    updated_at: float
    label: str = ""    # 带名字的分段的副标题；按顺序编号的剧是 ""


APP_SCOPE_PREFIX = "app:"


def scope_key(scope) -> str:
    """进度的范围：int 是 Discord 频道；以 "app:" 开头的字符串是没关联 Discord 的 App 用户。其他都不行。"""
    if isinstance(scope, bool):
        raise ValueError(f"bad progress scope {scope!r}")
    if isinstance(scope, int):
        return str(scope)
    if isinstance(scope, str) and scope.startswith(APP_SCOPE_PREFIX) and len(scope) > len(APP_SCOPE_PREFIX):
        return scope
    raise ValueError(f"bad progress scope {scope!r}")


def _valid_key(key: str) -> bool:
    try:
        scope_key(key if key.startswith(APP_SCOPE_PREFIX) else int(key))
        return True
    except ValueError:
        return False


class ProgressStore:
    """path=None 时只在内存里。"""

    def __init__(self, path: Path | None):
        self.path = Path(path) if path is not None else None
        self.data: dict[str, dict[str, Progress]] = self._load()

    def _load(self) -> dict[str, dict[str, Progress]]:
        if self.path is None:
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return {scope_key(ch if ch.startswith(APP_SCOPE_PREFIX) else int(ch)): {str(k): Progress(str(v["title"]), int(v["episode"]),
                                                    float(v["position"]), float(v["updated_at"]),
                                                    str(v.get("label") or ""))
                                   for k, v in shows.items()}
                    for ch, shows in raw.items() if _valid_key(ch)}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            log.warning("Could not read %s; starting with no watch progress", self.path)
            return {}

    def _save(self) -> None:
        if self.path is None:
            return
        folder = os.path.dirname(os.path.abspath(self.path))
        try:
            os.makedirs(folder, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({ch: {k: {"title": p.title, "episode": p.episode, "position": p.position,
                                    "updated_at": p.updated_at, **({"label": p.label} if p.label else {})}
                                for k, p in shows.items()}
                           for ch, shows in self.data.items()}, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            log.exception("Could not write watch progress to %s", self.path)

    def get(self, scope: int | str, key: str) -> Progress | None:
        return self.data.get(scope_key(scope), {}).get(key)

    def latest(self, scope: int | str, query: str = "") -> tuple[str, Progress] | None:
        """这个范围里最近看的一部：(show key, 进度)。query 非空时只看片名包含它的（不分大小写、忽略空格）。"""
        q = "".join(query.split()).lower()
        shows = [(k, p) for k, p in self.data.get(scope_key(scope), {}).items()
                 if not q or q in "".join(p.title.split()).lower()]
        return max(shows, key=lambda kp: kp[1].updated_at, default=None)

    def record(self, scope: int | str, key: str, p: Progress) -> bool:
        k = scope_key(scope)
        if not p.position >= MIN_POSITION:
            return False
        self.data.setdefault(k, {})[key] = p
        self._save()
        return True


class ProgressRecorder:
    """只在房间里有人时记录：没人后服务器上的播放时钟还在走（空房保留 10 分钟），
    那段时间没人在看，不能算进度。最后一个人的断线宽限期结束（rooms 发 "members"、房间变空）时记最后一次。"""

    def __init__(self, rooms: RoomManager, store: ProgressStore, interval: float = RECORD_INTERVAL):
        self.rooms = rooms
        self.store = store
        self.interval = interval
        self._last: dict[str, float] = {}   # room_id -> 上次记录时间
        self._empty: set[str] = set()       # 已经因为变空记过一次的房间
        rooms.listeners.append(self.on_event)

    def _record(self, room: Room) -> None:
        vod = room.video.vod
        if vod is None:
            return
        now = self.rooms.clock()
        self._last[room.room_id] = now
        pos = room.playback.position_at(now, room.video.duration)
        label = "" if vod.show.numbered else vod.show.episode_name(vod.line, vod.episode)
        self.store.record(room.progress_scope(), vod.show.key, Progress(vod.show.title, vod.episode, pos, now, label))

    def on_event(self, room: Room, kind: str) -> None:
        if kind == "playback":
            self._record(room)
        elif kind == "members":
            if room.present():
                self._empty.discard(room.room_id)
            elif room.room_id not in self._empty:
                self._empty.add(room.room_id)
                self._record(room)      # 最多晚 GRACE_SECONDS 秒
        elif kind == "closed":
            if room.present():
                self._record(room)
            self._last.pop(room.room_id, None)
            self._empty.discard(room.room_id)

    def tick(self) -> None:
        now = self.rooms.clock()
        for room in self.rooms.active():
            if room.video.vod is None or not room.playback.playing or not room.present():
                continue
            last = self._last.get(room.room_id)
            if last is None or now - last >= self.interval:
                self._record(room)


def _fmt_time(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def fmt_position(seconds: float) -> str:
    """播放位置，如 12:34 / 1:02:03。"""
    return _fmt_time(seconds)


def resume_line(p: Progress, show_episode_count: int) -> str:
    d = datetime.fromtimestamp(p.updated_at, _TZ)
    ep = "" if show_episode_count == 1 else f"{p.label} " if p.label else f"第 {p.episode + 1} 集 "
    return f"上次一起看到 {ep}{_fmt_time(p.position)}（{d.month}月{d.day}日）"


def seen_text(p: Progress) -> str:
    """搜索结果选单里的「上次看到…」。"""
    return f"上次看到 {p.label}" if p.label else f"上次看到第 {p.episode + 1} 集"


def resume_target(show: Show, line: int, p: Progress) -> tuple[int, int] | None:
    """进度快照对应现在的哪条线路、第几个：(线路, 序号)；找不到返回 None。
    带名字的分段按副标题找，先看当前线路 line，再看别的线路；
    没有副标题（按顺序编号的剧，或旧记录）就按序号落在当前线路上。"""
    if p.label and not show.numbered:
        for i in [line, *(k for k in range(len(show.lines)) if k != line)]:
            at = show.find_label(i, p.label)
            if at is not None:
                return i, at
        return None
    return (line, p.episode) if 0 <= p.episode < show.episode_total(line) else None

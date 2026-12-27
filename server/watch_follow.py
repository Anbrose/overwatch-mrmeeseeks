"""追更：频道里近 FOLLOW_DAYS 天一起看过的剧，每天悉尼时间 CHECK_HOUR 点查一次有没有出新集。
不碰 Discord：发消息由调用方传进来的 post 负责。

- 追哪些：ProgressStore 里 Discord 频道（int 范围）近 FOLLOW_DAYS 天有进度的剧，不用手动订阅；
  App 用户（"app:" 范围）不追。`追更 关 <片名>` 关掉某一部（FollowStore 记下），`追更 开 <片名>` 恢复。
- 怎么算新集：每部剧记下上次查到的集数（各线路里最多的那条）。第一次查只记数、不提醒；以后集数变多就提醒，
  集数变少（资源站换了）就按新的数重新记。同一部剧在几个频道都追着时只搜一次。
- 提醒消息上的「开房」按钮要知道开哪一部、从哪一集开始：FollowStore 存最新的整部 Show 和第一集新集的位置，
  按钮的 custom_id 里只有一个随机 token（见 watch_ui.FollowButton），重启后照样能点。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import secrets
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from vod_search import Show, normalize_title
from watch_progress import ProgressStore
from watch_store import _dump_show, _load_show

log = logging.getLogger("mrmeeseeks.watch_follow")

TZ = ZoneInfo("Australia/Sydney")
FOLLOW_DAYS = 30
CHECK_HOUR = 18               # 每天悉尼时间几点查
SEARCH_GAP = 3.0              # 两次搜资源站之间隔几秒，别给资源站压力
NAMES_MAX = 3                 # 提醒里最多列几集的名字


@dataclass
class Followed:
    channel_id: int
    key: str
    title: str
    count: int | None = None      # 上次查到的集数；None = 还没查过
    muted: bool = False
    token: str = ""               # 「开房」按钮用
    show: Show | None = None      # 上次提醒时的整部剧（按钮开房用）
    line: int = 0                 # 第一集新集在 show 的哪条线路、第几集
    episode: int = 0


def next_check(now: float, hour: int = CHECK_HOUR) -> float:
    """下一次检查的时刻（epoch 秒）：今天悉尼时间 hour 点，过了就明天。"""
    base = dt.datetime.fromtimestamp(now, TZ)
    for d in (0, 1, 2):
        date = (base + dt.timedelta(days=d)).date()
        at = dt.datetime.combine(date, dt.time(hour), TZ).timestamp()
        if at > now:
            return at
    return now + 86400


def longest_line(show: Show) -> int:
    return max(range(len(show.lines)), key=lambda i: len(show.lines[i].episodes), default=0)


def new_names(show: Show, old: int, new: int) -> str:
    """提醒里写的新集：编号的剧「第 13 集」「第 12–14 集」；带名字的分段列副标题（最多 NAMES_MAX 个）。"""
    line = longest_line(show)
    if show.numbered:
        return f"第 {new} 集" if new - old == 1 else f"第 {old + 1}–{new} 集"
    labels = [e.label for e in show.lines[line].episodes[old:new]] if show.lines else []
    text = "、".join(labels[-NAMES_MAX:])
    return text + (f" 等 {len(labels)} 个" if len(labels) > NAMES_MAX else "")


class FollowStore:
    """path=None 时只在内存里。key 是 (频道, 剧的 key)。"""

    def __init__(self, path: Path | None):
        self.path = Path(path) if path is not None else None
        self.items: dict[tuple[int, str], Followed] = self._load()

    def _load(self) -> dict[tuple[int, str], Followed]:
        if self.path is None:
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            log.warning("Could not read %s; starting with no followed shows", self.path)
            return {}
        out = {}
        for d in raw.get("follows", []) if isinstance(raw, dict) else []:
            try:
                f = Followed(int(d["channel_id"]), str(d["key"]), str(d["title"]),
                             None if d.get("count") is None else int(d["count"]), bool(d.get("muted")),
                             str(d.get("token") or ""), _load_show(d["show"]) if d.get("show") else None,
                             int(d.get("line") or 0), int(d.get("episode") or 0))
            except (KeyError, TypeError, ValueError):
                log.warning("Skipped a bad followed show in %s", self.path)
                continue
            out[(f.channel_id, f.key)] = f
        return out

    def _save(self) -> None:
        if self.path is None:
            return
        folder = os.path.dirname(os.path.abspath(self.path))
        data = {"follows": [{"channel_id": f.channel_id, "key": f.key, "title": f.title, "count": f.count,
                             "muted": f.muted, "token": f.token, "show": _dump_show(f.show) if f.show else None,
                             "line": f.line, "episode": f.episode} for f in self.items.values()]}
        try:
            os.makedirs(folder, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            log.exception("Could not write followed shows to %s", self.path)

    def get(self, channel_id: int, key: str) -> Followed | None:
        return self.items.get((int(channel_id), key))

    def ensure(self, channel_id: int, key: str, title: str) -> Followed:
        f = self.items.get((int(channel_id), key))
        if f is None:
            f = Followed(int(channel_id), key, title)
            self.items[(f.channel_id, key)] = f
        return f

    def by_token(self, token: str) -> Followed | None:
        return next((f for f in self.items.values() if token and f.token == token), None)

    def save(self) -> None:
        self._save()

    def set_muted(self, channel_id: int, titles: dict[str, str], query: str, muted: bool) -> list[str]:
        """titles: 这个频道追着的 {key: 片名}。片名包含 query（不分大小写、忽略空格）的都开 / 关，返回改了的片名。"""
        q = "".join(query.split()).lower()
        hit = []
        for key, title in titles.items():
            if q and q in "".join(title.split()).lower():
                self.ensure(channel_id, key, title).muted = muted
                hit.append(title)
        if hit:
            self._save()
        return hit


def followed_in(progress: ProgressStore, channel_id: int, now: float, days: int = FOLLOW_DAYS) -> dict[str, str]:
    """这个频道近 days 天看过的剧 {key: 片名}，最近看的在前。"""
    shows = progress.data.get(str(int(channel_id)), {})
    recent = [(k, p) for k, p in shows.items() if now - p.updated_at <= days * 86400]
    recent.sort(key=lambda kp: kp[1].updated_at, reverse=True)
    return {k: p.title for k, p in recent}


def candidates(progress: ProgressStore, now: float, days: int = FOLLOW_DAYS) -> list[tuple[int, str, str]]:
    """所有 Discord 频道近 days 天看过的剧：[(频道, key, 片名)]。"""
    out = []
    for scope in progress.data:
        if not scope.lstrip("-").isdigit():
            continue                       # App 用户不追
        for key, title in followed_in(progress, int(scope), now, days).items():
            out.append((int(scope), key, title))
    return out


PostFn = Callable[[Followed, Show, int, int], Awaitable[bool]]


async def check(store: FollowStore, progress: ProgressStore, search: Callable[[str], Awaitable[list[Show]]],
                post: PostFn, now: float, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> int:
    """查一遍，返回发了几条提醒。post(追更项, 最新的剧, 旧集数, 新集数) 返回是否发出去了。"""
    found: dict[str, Show | None] = {}
    sent = 0
    first = True
    for channel_id, key, title in candidates(progress, now):
        f = store.ensure(channel_id, key, title)
        if f.muted:
            continue
        if key not in found:
            if not first:
                await sleep(SEARCH_GAP)
            first = False
            try:
                shows = await search(title)
            except Exception as e:             # 资源站查不了：这部今天跳过
                log.info("Follow check: search for %r failed: %s", title, e)
                shows = None
            if shows is None:
                found[key] = None
            else:
                norm = normalize_title(title)
                found[key] = (next((s for s in shows if s.key == key), None)
                              or next((s for s in shows if normalize_title(s.title) == norm), None))
        show = found[key]
        if show is None or not show.lines:
            continue
        count = show.episode_count
        old = f.count
        if old is not None and count > old:
            line = longest_line(show)
            f.show, f.line, f.episode = show, line, min(old, len(show.lines[line].episodes) - 1)
            f.token = f.token or secrets.token_urlsafe(9)
            try:
                ok = await post(f, show, old, count)
            except Exception:
                log.exception("Follow check: could not post the update for %r in %s", title, channel_id)
                ok = False
            if not ok:
                continue                       # 没发出去：集数不更新，明天再试
            sent += 1
        f.count, f.title = count, show.title
    store.save()
    return sent


async def run_daily(store: FollowStore, progress: ProgressStore, search, post,
                    clock: Callable[[], float] = time.time,
                    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
    """每天 CHECK_HOUR 点查一次，一直跑。"""
    while True:
        await sleep(max(1.0, next_check(clock()) - clock()))
        try:
            n = await check(store, progress, search, post, clock(), sleep)
            log.info("Follow check done: %d update(s) posted", n)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Follow check failed")

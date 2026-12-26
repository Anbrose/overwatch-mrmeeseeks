"""约片：`@mrmeeseeks 约 今晚8点 绝命毒师`。这里只管解析时间和存约定，不碰 Discord、不开房。

- 时间一律按悉尼时间（Australia/Sydney）理解和显示。parse_when 从文本开头读出时间，剩下的是片名。
  只写钟点（「8点」）时取最近的将来：还没到早上 8 点就是今天 8 点，过了就看晚上 8 点，再过了就是明天
  （1–6 点先看下午）。
  写了「晚上 / 下午 / 今晚」的按下午算。最远 MAX_AHEAD_DAYS 天，最近 MIN_LEAD 秒以后。
- ScheduleStore（STATE_DIR/watch_schedules.json）存还没开始的约定：谁约的、哪一部（整部 Show，到点直接开房，
  不用再搜）、几点、谁点了「我要来」、提醒过没有。到点由 bot 取出来开房后删掉。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import secrets
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from vod_search import Show
from watch_store import _dump_show, _load_show      # 和房间存盘同一种 Show 格式

log = logging.getLogger("mrmeeseeks.watch_schedule")

TZ = ZoneInfo("Australia/Sydney")
MAX_AHEAD_DAYS = 7
MIN_LEAD = 60                 # 至少约在 1 分钟以后
REMIND_BEFORE = 300           # 开始前 5 分钟 @ 要来的人
LATE_LIMIT = 1800             # 到点时 bot 不在（重启）：晚了不到 30 分钟照样开房，再晚就算错过
MAX_PER_CHANNEL = 5
_WEEKDAYS = "一二三四五六日"
_CN = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

_NUM = r"\d{1,2}|[零一二两三四五六七八九十]{1,3}"
_WHEN = re.compile(
    r"^\s*(?P<day>今天|今晚|明天|明晚|后天|(?:周|星期|礼拜)[一二三四五六日天])?\s*"
    r"(?P<period>早上|早晨|上午|中午|下午|傍晚|晚上|凌晨)?\s*"
    r"(?:(?P<h3>\d{1,2})(?:[:：](?P<m3>\d{2}))?\s*(?P<ampm>am|pm)"
    r"|(?P<h1>\d{1,2})\s*[:：]\s*(?P<m1>\d{2})"
    # 「点」后面紧跟的分钟：数字，或「二十」「三十五」这样带十的中文（「8点一人之下」的「一」不算分钟）
    rf"|(?P<h2>{_NUM})\s*(?:点|时)(?:(?P<half>半)|(?P<m2>\d{{1,2}}|[一二三四五]?十[一二三四五六七八九]?)"
    r"(?:分|(?=\s|$|[，,])))?)", re.IGNORECASE)


def cn_number(s: str) -> int | None:
    """「8」「八」「十二」「二十」「三十五」→ 数字；认不出返回 None。"""
    if s.isdigit():
        return int(s)
    if not s or any(c not in _CN and c != "十" for c in s):
        return None
    if "十" not in s:
        return _CN[s] if len(s) == 1 else None
    tens, _, ones = s.partition("十")
    if len(tens) > 1 or len(ones) > 1 or (tens and tens not in _CN) or (ones and ones not in _CN):
        return None
    return (_CN[tens] if tens else 1) * 10 + (_CN[ones] if ones else 0)


@dataclass
class When:
    at: float            # epoch 秒
    rest: str            # 时间后面剩下的文本（片名）


class WhenError(ValueError):
    """给用户看的中文原因。"""


def parse_when(text: str, now: float) -> When | None:
    """从开头读时间。开头不是时间返回 None；是时间但不能用（过去了、太远、钟点不对）抛 WhenError。"""
    m = _WHEN.match(text)
    if m is None:
        return None
    rest = re.sub(r"^(?:一起)?看\s*", "", text[m.end():].lstrip(" ，,　").strip())     # 「今晚8点看X」
    hour = cn_number(m["h1"] or m["h2"] or m["h3"])
    minute_s = m["m1"] or m["m2"] or m["m3"]
    minute = 30 if m["half"] else (cn_number(minute_s) if minute_s else 0)
    if hour is None or minute is None or not 0 <= hour <= 24 or not 0 <= minute < 60:
        raise WhenError("时间看不懂，写成 `今晚8点`、`明天20:30` 这样")
    day, period, ampm = m["day"] or "", m["period"] or "", (m["ampm"] or "").lower()
    pm = period in ("下午", "傍晚", "晚上") or day in ("今晚", "明晚") or ampm == "pm"
    if ampm:
        if not 1 <= hour <= 12:
            raise WhenError("时间看不懂，写成 `今晚8点`、`明天20:30` 这样")
        hour = hour % 12 + (12 if pm else 0)
        hours = [hour]
    elif period == "中午":
        hours = [hour + 12 if 1 <= hour <= 3 else hour]
    elif pm:
        hours = [hour + 12 if hour < 12 else hour]
    elif period in ("凌晨", "早上", "早晨", "上午"):
        hours = [0 if hour == 12 and period == "凌晨" else hour]
    else:
        # 只写钟点：上午、下午都可能，取最近的将来；1–6 点多半是下午，先看下午
        hours = ([hour + 12, hour] if hour <= 6 else [hour, hour + 12]) if 1 <= hour < 12 else [hour]
    hours = [h for h in hours if h <= 24]
    if hours and hours[0] == 24 and minute:
        hours = []
    if not hours:
        raise WhenError("时间看不懂，写成 `今晚8点`、`明天20:30` 这样")
    base = dt.datetime.fromtimestamp(now, TZ)
    if day in ("今天", "今晚", ""):
        days = [0] if day else [0, 1]
    elif day in ("明天", "明晚"):
        days = [1]
    elif day == "后天":
        days = [2]
    else:
        target = _WEEKDAYS.index("日" if day[-1] == "天" else day[-1])
        ahead = (target - base.weekday()) % 7
        days = [ahead, ahead + 7] if ahead == 0 else [ahead]
    for d in days:
        date = (base + dt.timedelta(days=d)).date()
        for h in hours:
            local = dt.datetime.combine(date, dt.time(0), TZ) + dt.timedelta(hours=h, minutes=minute)
            at = local.timestamp()
            if at >= now + MIN_LEAD:
                if at > now + MAX_AHEAD_DAYS * 86400:
                    raise WhenError(f"最多约 {MAX_AHEAD_DAYS} 天以内的")
                return When(at, rest)
    raise WhenError("这个时间已经过了")


def when_text(at: float, now: float) -> str:
    """「今天 20:00」「明天 08:30」「12月30日（周二）20:00」，悉尼时间。"""
    t = dt.datetime.fromtimestamp(at, TZ)
    today = dt.datetime.fromtimestamp(now, TZ).date()
    clock = t.strftime("%H:%M")
    delta = (t.date() - today).days
    if delta == 0:
        return f"今天 {clock}"
    if delta == 1:
        return f"明天 {clock}"
    if delta == 2:
        return f"后天 {clock}"
    return f"{t.month}月{t.day}日（周{_WEEKDAYS[t.weekday()]}）{clock}"


@dataclass
class Schedule:
    sched_id: str
    channel_id: int
    creator_id: int
    creator_name: str
    show: Show
    at: float
    attendees: list[int] = field(default_factory=list)
    message_id: int | None = None
    reminded: bool = False


class ScheduleFull(Exception):
    pass


class ScheduleStore:
    """path=None 时只在内存里。"""

    def __init__(self, path: Path | None, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path is not None else None
        self.clock = clock
        self.items: dict[str, Schedule] = self._load()

    def _load(self) -> dict[str, Schedule]:
        if self.path is None:
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            log.warning("Could not read %s; starting with no scheduled watches", self.path)
            return {}
        out = {}
        for d in raw.get("schedules", []) if isinstance(raw, dict) else []:
            try:
                s = Schedule(str(d["id"]), int(d["channel_id"]), int(d["creator_id"]), str(d["creator_name"]),
                             _load_show(d["show"]), float(d["at"]), [int(x) for x in d.get("attendees", [])],
                             None if d.get("message_id") is None else int(d["message_id"]), bool(d.get("reminded")))
            except (KeyError, TypeError, ValueError):
                log.warning("Skipped a bad scheduled watch in %s", self.path)
                continue
            out[s.sched_id] = s
        return out

    def _save(self) -> None:
        if self.path is None:
            return
        folder = os.path.dirname(os.path.abspath(self.path))
        data = {"schedules": [{"id": s.sched_id, "channel_id": s.channel_id, "creator_id": s.creator_id,
                               "creator_name": s.creator_name, "show": _dump_show(s.show), "at": s.at,
                               "attendees": s.attendees, "message_id": s.message_id, "reminded": s.reminded}
                              for s in self.items.values()]}
        try:
            os.makedirs(folder, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            log.exception("Could not write scheduled watches to %s", self.path)

    def add(self, channel_id: int, creator_id: int, creator_name: str, show: Show, at: float) -> Schedule:
        if len(self.in_channel(channel_id)) >= MAX_PER_CHANNEL:
            raise ScheduleFull()
        s = Schedule(secrets.token_urlsafe(8), int(channel_id), int(creator_id), creator_name, show, float(at),
                     [int(creator_id)])
        self.items[s.sched_id] = s
        self._save()
        return s

    def get(self, sched_id: str) -> Schedule | None:
        return self.items.get(sched_id)

    def set_message(self, sched_id: str, message_id: int) -> None:
        s = self.items.get(sched_id)
        if s is not None:
            s.message_id = int(message_id)
            self._save()

    def toggle(self, sched_id: str, user_id: int) -> bool | None:
        """点「我要来」：没报名就报名（返回 True），报过就取消（False）；约定不在了返回 None。"""
        s = self.items.get(sched_id)
        if s is None:
            return None
        uid = int(user_id)
        if uid in s.attendees:
            s.attendees.remove(uid)
            joined = False
        else:
            s.attendees.append(uid)
            joined = True
        self._save()
        return joined

    def remove(self, sched_id: str) -> Schedule | None:
        s = self.items.pop(sched_id, None)
        if s is not None:
            self._save()
        return s

    def mark_reminded(self, sched_id: str) -> None:
        s = self.items.get(sched_id)
        if s is not None:
            s.reminded = True
            self._save()

    def in_channel(self, channel_id: int) -> list[Schedule]:
        return sorted((s for s in self.items.values() if s.channel_id == int(channel_id)), key=lambda s: s.at)

    def to_remind(self, now: float) -> list[Schedule]:
        return [s for s in self.items.values() if not s.reminded and s.at - REMIND_BEFORE <= now < s.at]

    def due(self, now: float) -> list[Schedule]:
        return sorted((s for s in self.items.values() if s.at <= now), key=lambda s: s.at)

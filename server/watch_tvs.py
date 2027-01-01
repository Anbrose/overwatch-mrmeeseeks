"""一起看：绑定电视。电视浏览器打开首页显示一个 4 位配对码，有人在某个 Discord 频道里 `@mrmeeseeks 电视 <配对码>`，
这台电视就绑到这个频道；之后这个频道里开的房间（不管谁开的），电视自动进去（网页每隔几秒问一次 /device，见 watch_server）。
一般是每台电视建一个专属频道。

- 设备令牌由服务器发，存在电视浏览器的 localStorage；这里只存 SHA-256 摘要，不存明文，也不写日志。
- 配对码只在内存里，PAIR_TTL 秒后换新的；还没配对的电视不落盘。
- 一个频道可以绑几台电视（最多 MAX_PER_CHANNEL），各有名字；不起名就叫频道名。同一个频道里同名的再配对会替换旧的
  （电视清了浏览器数据重新配对），但只有当初绑它的人或频道管理员能替换、解绑（见 claim / remove 的 admin）。
- 以前按人绑的电视（存储里没有 channel_id）读的时候丢掉，电视回到配对码画面，在它的频道里重新配对一次。
存储：{"devices": [{id, token_hash, name, channel_id, channel_name, user_id, user_name, paired_at}]}
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger("mrmeeseeks.watch_tvs")

PAIR_TTL = 600              # 配对码有效期（秒）
CODE_LENGTH = 4
MAX_PENDING = 2000          # 同时等配对的电视上限（防止有人刷令牌把配对码占满）
NAME_MAX = 20
MAX_PER_CHANNEL = 10


class TooManyTvs(Exception):
    """这个频道的电视已经到 MAX_PER_CHANNEL 台了。"""


class NameTaken(Exception):
    """频道里已经有同名的电视，是别人绑的（又不是管理员），不能替换。device 是那台。"""

    def __init__(self, device: "TvDevice"):
        super().__init__(device.name)
        self.device = device


@dataclass
class TvDevice:
    id: str
    name: str
    channel_id: int           # 绑在哪个 Discord 频道：这个频道里开的房间电视会进去
    channel_name: str         # 配对时的频道名，只用来显示
    user_id: int              # 谁绑的（他和频道管理员能解绑）
    user_name: str
    paired_at: float


@dataclass
class _Pending:
    code: str
    expires: float


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def clean_name(name: str) -> str:
    return re.sub(r"\s+", " ", name or "").strip()[:NAME_MAX]


class TvDeviceStore:
    """path=None 时只在内存里。clock 返回 Unix 时间（秒）。"""

    def __init__(self, path: Path | None, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path is not None else None
        self.clock = clock
        self._devices: dict[str, TvDevice] = {}       # token_hash -> 设备
        self._pending: dict[str, _Pending] = {}       # token_hash -> 配对码（还没配对的电视）
        self._codes: dict[str, str] = {}              # 配对码 -> token_hash
        self._frozen = False
        self._load()

    # ---------------- 存储 ----------------
    def _load(self) -> None:
        if self.path is None:
            return
        try:
            items = json.loads(self.path.read_text(encoding="utf-8")).get("devices", [])
            if not isinstance(items, list):
                raise TypeError("devices is not a list")
        except FileNotFoundError:
            return
        except OSError:
            log.error("Could not read %s; TV pairing changes will not be saved until restart", self.path)
            self._frozen = True
            return
        except Exception:
            bad = self.path.with_name(f"{self.path.name}.bad-{int(self.clock())}")
            try:
                os.replace(self.path, bad)
            except OSError:
                bad = None
            log.error("Could not read %s; moved aside to %s and starting with no paired TVs", self.path, bad)
            return
        legacy = 0
        for i, r in enumerate(items):
            if isinstance(r, dict) and "channel_id" not in r and "token_hash" in r:
                legacy += 1                  # 以前按人绑的：丢掉，电视重新显示配对码
                continue
            try:
                self._devices[str(r["token_hash"])] = TvDevice(
                    str(r["id"]), clean_name(str(r["name"])), int(r["channel_id"]), str(r.get("channel_name", "")),
                    int(r["user_id"]), str(r.get("user_name", "")), float(r["paired_at"]))
            except Exception:
                log.warning("Skipping malformed TV row %d in %s", i, self.path)
        if legacy:
            log.info("Dropped %d TV(s) paired to a person (TVs are paired to a channel now); they need to re-pair",
                     legacy)
            self._save()

    def _save(self) -> None:
        if self.path is None:
            return
        if self._frozen:
            log.error("Not saving %s: it could not be read at startup", self.path)
            return
        folder = os.path.dirname(os.path.abspath(self.path))
        rows = [{"id": d.id, "token_hash": h, "name": d.name, "channel_id": d.channel_id,
                 "channel_name": d.channel_name, "user_id": d.user_id, "user_name": d.user_name,
                 "paired_at": d.paired_at} for h, d in self._devices.items()]
        try:
            os.makedirs(folder, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"devices": rows}, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            log.exception("Could not write paired TVs to %s", self.path)

    # ---------------- 内部 ----------------
    def _prune(self, now: float) -> None:
        for h in [h for h, p in self._pending.items() if p.expires <= now]:
            self._codes.pop(self._pending.pop(h).code, None)

    def _new_code(self, h: str, now: float) -> _Pending | None:
        if len(self._pending) >= MAX_PENDING:
            return None
        while True:
            code = "".join(secrets.choice("0123456789") for _ in range(CODE_LENGTH))
            if code not in self._codes:
                break
        p = self._pending[h] = _Pending(code, now + PAIR_TTL)
        self._codes[code] = h
        return p

    # ---------------- 电视网页 ----------------
    def poll(self, token: str | None) -> tuple[str | None, TvDevice | None, _Pending | None]:
        """电视网页每隔几秒调一次 → (新发的令牌或 None, 绑定的设备, 配对码)。
        令牌没带或不认识就发一个新的（新电视，或者被解绑了的电视接着用旧令牌也行）。
        配对码太多时（MAX_PENDING）配对码是 None，网页显示稍后再试。"""
        now = self.clock()
        self._prune(now)
        issued = None
        if not isinstance(token, str) or not 16 <= len(token) <= 64:
            token = issued = secrets.token_urlsafe(24)
        h = _hash(token)
        device = self._devices.get(h)
        if device is not None:
            return issued, device, None
        pending = self._pending.get(h) or self._new_code(h, now)
        return issued, None, pending

    def device(self, token: str | None) -> TvDevice | None:
        return self._devices.get(_hash(token)) if isinstance(token, str) else None

    # ---------------- Discord 指令 ----------------
    def claim(self, code: str, channel_id: int, channel_name: str, user_id: int, user_name: str, name: str = "",
              admin: bool = False) -> TvDevice | None:
        """配对码对得上就把那台电视绑到 channel_id；没有这个码（输错或过期）返回 None。
        name 空就用频道名（频道名也空就叫「电视」）。频道里已经有同名的：是 user_id 自己绑的或 admin 就替换掉旧的，
        否则抛 NameTaken。频道里已经有 MAX_PER_CHANNEL 台（不算会被替换的那台）抛 TooManyTvs。抛错时配对码留着还能用。"""
        now = self.clock()
        self._prune(now)
        code = re.sub(r"\s", "", code or "")
        h = self._codes.get(code)
        if h is None:
            return None
        name = clean_name(name) or clean_name(channel_name) or "电视"
        here = self.for_channel(channel_id)
        same = [d for d in here if d.name == name]
        for d in same:
            if d.user_id != user_id and not admin:
                raise NameTaken(d)
        if len(here) - len(same) >= MAX_PER_CHANNEL:
            raise TooManyTvs()
        del self._codes[code]
        self._pending.pop(h, None)
        for h2 in [h2 for h2, d in self._devices.items() if d.channel_id == channel_id and d.name == name]:
            del self._devices[h2]
        device = self._devices[h] = TvDevice(secrets.token_urlsafe(6), name, channel_id, channel_name,
                                             user_id, user_name, now)
        self._save()
        log.info("watch TV %s paired to channel %s by user %s", device.id, channel_id, user_id)
        return device

    def all(self) -> list[TvDevice]:
        return sorted(self._devices.values(), key=lambda d: d.paired_at)

    def for_channel(self, channel_id: int) -> list[TvDevice]:
        return sorted((d for d in self._devices.values() if d.channel_id == channel_id), key=lambda d: d.paired_at)

    def remove(self, channel_id: int, name: str, user_id: int, admin: bool = False
               ) -> tuple[list[TvDevice], list[TvDevice]]:
        """解绑这个频道里叫 name 的电视；name 是「全部」/ all 时是这个频道所有的。
        只有绑它的人（user_id）或 admin 能解绑。返回 (解绑了的, 没权限解绑的)。"""
        name = clean_name(name)
        every = name.lower() in ("全部", "all")
        match = [(h, d) for h, d in self._devices.items()
                 if d.channel_id == channel_id and (every or d.name == name)]
        gone = [(h, d) for h, d in match if admin or d.user_id == user_id]
        for h, _ in gone:
            del self._devices[h]
        if gone:
            self._save()
        return [d for _, d in gone], [d for h, d in match if (h, d) not in gone]

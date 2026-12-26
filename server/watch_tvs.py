"""一起看：绑定电视。电视浏览器打开首页显示一个 4 位配对码，有人在 Discord 里 `@mrmeeseeks 电视 <配对码>`，
这台电视就归他；之后他开的房间，电视自动进去（网页每隔几秒问一次 /device，见 watch_server）。

- 设备令牌由服务器发，存在电视浏览器的 localStorage；这里只存 SHA-256 摘要，不存明文，也不写日志。
- 配对码只在内存里，PAIR_TTL 秒后换新的；还没配对的电视不落盘。
- 一个人可以绑多台电视，各起一个名字（默认「电视1」「电视2」…）。
存储：{"devices": [{id, token_hash, name, user_id, user_name, paired_at}]}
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
MAX_PER_USER = 10


class TooManyTvs(Exception):
    """这个人名下的电视已经到 MAX_PER_USER 台了。"""


@dataclass
class TvDevice:
    id: str
    name: str
    user_id: int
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
        for i, r in enumerate(items):
            try:
                self._devices[str(r["token_hash"])] = TvDevice(str(r["id"]), clean_name(str(r["name"])),
                                                               int(r["user_id"]), str(r.get("user_name", "")),
                                                               float(r["paired_at"]))
            except Exception:
                log.warning("Skipping malformed TV row %d in %s", i, self.path)

    def _save(self) -> None:
        if self.path is None:
            return
        if self._frozen:
            log.error("Not saving %s: it could not be read at startup", self.path)
            return
        folder = os.path.dirname(os.path.abspath(self.path))
        rows = [{"id": d.id, "token_hash": h, "name": d.name, "user_id": d.user_id, "user_name": d.user_name,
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
    def claim(self, code: str, user_id: int, user_name: str, name: str = "") -> TvDevice | None:
        """配对码对得上就把那台电视绑给 user_id；没有这个码（输错或过期）返回 None。
        name 空就起「电视N」；同名的会先把旧的那台解绑（同一个人重新配对同一个位置的电视）。
        名下已经有 MAX_PER_USER 台（不算会被替换的同名那台）抛 TooManyTvs，配对码留着还能用。"""
        now = self.clock()
        self._prune(now)
        code = re.sub(r"\s", "", code or "")
        h = self._codes.get(code)
        if h is None:
            return None
        name = clean_name(name)
        mine = self.for_user(user_id)
        if len([d for d in mine if d.name != name]) >= MAX_PER_USER:
            raise TooManyTvs()
        del self._codes[code]
        self._pending.pop(h, None)
        if name:
            for h2 in [h2 for h2, d in self._devices.items() if d.user_id == user_id and d.name == name]:
                del self._devices[h2]
        else:
            taken = {d.name for d in mine}
            name = next(f"电视{i}" for i in range(1, len(taken) + 2) if f"电视{i}" not in taken)
        device = self._devices[h] = TvDevice(secrets.token_urlsafe(6), name, user_id, user_name, now)
        self._save()
        log.info("watch TV %s paired to user %s", device.id, user_id)
        return device

    def all(self) -> list[TvDevice]:
        return sorted(self._devices.values(), key=lambda d: d.paired_at)

    def for_user(self, user_id: int) -> list[TvDevice]:
        return sorted((d for d in self._devices.values() if d.user_id == user_id), key=lambda d: d.paired_at)

    def remove(self, user_id: int, name: str) -> list[TvDevice]:
        """解绑 user_id 名下叫 name 的电视；name 是「全部」/ all 时解绑他所有的。返回解绑了哪些。"""
        name = clean_name(name)
        every = name.lower() in ("全部", "all")
        gone = [(h, d) for h, d in self._devices.items() if d.user_id == user_id and (every or d.name == name)]
        for h, _ in gone:
            del self._devices[h]
        if gone:
            self._save()
        return [d for _, d in gone]

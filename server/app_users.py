"""一起看 iOS App 的用户与令牌：管理员（Discord）发邀请码，App 用邀请码换令牌。

令牌和邀请码只存 SHA-256 十六进制摘要，不存明文，也不写日志。每人只有一个有效令牌：重新兑换会让旧令牌失效。
存储：{"users": [{id, name, discord_user_id, channel_id（没关联 Discord 时两个都是 null）, created_at, revoked, token_hash, invite_hash, invite_expires}]}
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

log = logging.getLogger("mrmeeseeks.app_users")

CODE_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"
CODE_LENGTH = 8
INVITE_TTL = 7 * 86400


@dataclass
class AppUser:
    id: str
    name: str
    discord_user_id: int | None     # 没关联 Discord 时 discord_user_id 和 channel_id 都是 None
    channel_id: int | None
    created_at: float
    revoked: bool = False

    @property
    def linked(self) -> bool:
        return self.discord_user_id is not None


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _norm_code(code: str) -> str:
    return re.sub(r"[\s-]", "", code or "").lower()


class AppUserStore:
    """path=None 时只在内存里。clock 返回 Unix 时间（秒）。"""

    def __init__(self, path: Path | None, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path is not None else None
        self.clock = clock
        # id -> (user, token_hash, invite_hash, invite_expires)
        self._rows: dict[str, dict] = {}
        self._frozen = False      # 启动时读文件出错：不写盘，免得覆盖掉还在的用户
        self._load()

    # ---------------- 存储 ----------------
    def _load(self) -> None:
        if self.path is None:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = raw.get("users", [])
            if not isinstance(items, list):
                raise TypeError("users is not a list")
        except FileNotFoundError:
            return
        except OSError:
            # 读不了（权限、磁盘错误）不等于文件坏了：不挪走，也别让之后的保存把它覆盖掉
            log.error("Could not read %s; app user changes will not be saved until restart", self.path)
            self._frozen = True
            return
        except Exception:
            # 整个文件读不了：挪到一边留作取证，别让下一次保存把它覆盖掉
            bad = self.path.with_name(f"{self.path.name}.bad-{int(self.clock())}")
            try:
                os.replace(self.path, bad)
            except OSError:
                bad = None
            log.error("Could not read %s; moved aside to %s and starting with no app users", self.path, bad)
            return
        rows: dict[str, dict] = {}
        for i, r in enumerate(items):
            try:
                did, cid = r["discord_user_id"], r["channel_id"]
                if (did is None) != (cid is None):
                    raise ValueError("half-linked row")
                user = AppUser(str(r["id"]), str(r.get("name", "")), None if did is None else int(did),
                               None if cid is None else int(cid), float(r["created_at"]),
                               bool(r.get("revoked", False)))
                rows[user.id] = {"user": user, "token_hash": str(r.get("token_hash") or ""),
                                 "invite_hash": str(r.get("invite_hash") or ""),
                                 "invite_expires": float(r.get("invite_expires") or 0)}
            except Exception:
                log.warning("Skipping malformed app user row %d in %s", i, self.path)
        self._rows = rows

    def _save(self) -> None:
        if self.path is None:
            return
        if self._frozen:
            log.error("Not saving %s: it could not be read at startup", self.path)
            return
        folder = os.path.dirname(os.path.abspath(self.path))
        users = []
        for row in self._rows.values():
            u = row["user"]
            users.append({"id": u.id, "name": u.name, "discord_user_id": u.discord_user_id,
                          "channel_id": u.channel_id, "created_at": u.created_at, "revoked": u.revoked,
                          "token_hash": row["token_hash"], "invite_hash": row["invite_hash"],
                          "invite_expires": row["invite_expires"]})
        try:
            os.makedirs(folder, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"users": users}, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            log.exception("Could not write app users to %s", self.path)

    # ---------------- 内部 ----------------
    def _new_code(self, row: dict) -> str:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        row["invite_hash"] = _hash(code)
        row["invite_expires"] = self.clock() + INVITE_TTL
        return code

    # ---------------- 对外 ----------------
    def create(self, name: str, discord_user_id: int | None, channel_id: int | None) -> tuple[AppUser, str]:
        """Discord 用户 ID 和频道 ID 要么都给、要么都不给（不关联 Discord）。"""
        if (discord_user_id is None) != (channel_id is None):
            raise ValueError("discord_user_id and channel_id must be given together")
        uid = secrets.token_urlsafe(6)
        while uid in self._rows:
            uid = secrets.token_urlsafe(6)
        user = AppUser(uid, name, discord_user_id, channel_id, self.clock())
        row = {"user": user, "token_hash": "", "invite_hash": "", "invite_expires": 0.0}
        self._rows[uid] = row
        code = self._new_code(row)
        self._save()
        return user, code

    def reinvite(self, user_id: str) -> str | None:
        row = self._rows.get(user_id)
        if row is None or row["user"].revoked:
            return None
        code = self._new_code(row)
        self._save()
        return code

    def redeem(self, code: str) -> tuple[AppUser, str] | None:
        digest = _hash(_norm_code(code))
        now = self.clock()
        found = None
        for row in self._rows.values():  # 不提前退出，避免按位置泄露时间差
            if (row["invite_hash"] and secrets.compare_digest(row["invite_hash"], digest)
                    and now <= row["invite_expires"] and not row["user"].revoked):
                found = row
        if found is None:
            return None
        token = secrets.token_urlsafe(32)
        found["token_hash"] = _hash(token)
        found["invite_hash"] = ""
        found["invite_expires"] = 0.0
        self._save()
        return found["user"], token

    def verify(self, token: str) -> AppUser | None:
        if not token:
            return None
        digest = _hash(token)
        found = None
        for row in self._rows.values():
            if row["token_hash"] and secrets.compare_digest(row["token_hash"], digest):
                found = row
        if found is None or found["user"].revoked:
            return None
        return found["user"]

    def revoke(self, user_id: str) -> bool:
        row = self._rows.get(user_id)
        if row is None:
            return False
        row["user"].revoked = True
        row["token_hash"] = ""
        row["invite_hash"] = ""
        self._save()
        return True

    def all(self) -> list[AppUser]:
        return [row["user"] for row in self._rows.values()]

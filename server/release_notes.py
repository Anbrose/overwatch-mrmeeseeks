"""版本更新私信：新版 bot 启动后，把这一版的更新说明私信给用过一起看或私信过 bot 的人。

- 更新说明在 server/release_notes.json：[{"version": "2026-12-27", "notes": "…"}]，最新的在最前面。
  每次部署前在最前面加一条（version 不能重复）；启动时只发最前面那条。
- 收件人存在 STATE_DIR/notify_contacts.json：
  {"users": {"<Discord 用户 id>": {"name", "first_seen", "via": [...]}}, "opted_out": [id, ...],
   "sent": {"<version>": [id, ...]}, "seeded": bool}
  私信过 bot（via "dm"）、在 Discord 开过一起看房间 / 求过片 / 绑过电视（via "watch"）的人会被记下来。
  只在网页上打开过房间的人没有 Discord 身份，记不了。
- 每个版本每人只发一次：发过的（含发不出去的，比如关了私信）记进 sent，重启也不会重发。
  发信之间隔 SEND_INTERVAL 秒，免得撞上 Discord 的私信限速。
- 退订：`@mrmeeseeks 退订`（私信里直接发 `退订`）；`订阅` 恢复。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Iterable

log = logging.getLogger(__name__)

NOTES_PATH = Path(__file__).resolve().parent / "release_notes.json"
SEND_INTERVAL = 1.5
DM_LIMIT = 2000
FOOTER = "\n\n不想再收到更新通知：私信我 `退订`。"
MENTION_RE = re.compile(r"<@!?(\d{15,20})>")


@dataclass
class Release:
    version: str
    notes: str


def load_notes(path: Path = NOTES_PATH) -> list[Release]:
    """读更新说明；文件坏了抛 ValueError（测试会检查仓库里的这份能读）。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("release notes must be a list")
    out = []
    for r in raw:
        if not (isinstance(r, dict) and isinstance(r.get("version"), str) and r["version"].strip()
                and isinstance(r.get("notes"), str) and r["notes"].strip()):
            raise ValueError(f"bad release entry: {r!r}")
        out.append(Release(r["version"].strip(), r["notes"].strip()))
    if len({r.version for r in out}) != len(out):
        raise ValueError("duplicate release version")
    return out


def message_text(release: Release) -> str:
    head = f"🆕 **mrmeeseeks 更新了**（{release.version}）\n"
    body = release.notes
    room = DM_LIMIT - len(head) - len(FOOTER)
    if len(body) > room:
        body = body[:room - 1] + "…"
    return head + body + FOOTER


class ContactStore:
    """path=None 时只在内存里。读不了的文件挪到 .bad-<时间> 再从空开始。"""

    def __init__(self, path: Path | None, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path is not None else None
        self.clock = clock
        self.users: dict[int, dict] = {}
        self.opted_out: set[int] = set()
        self.sent: dict[str, set[int]] = {}
        self.seeded = False
        self._load()

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.users = {int(k): {"name": str(v.get("name", "")), "first_seen": float(v.get("first_seen", 0)),
                                   "via": [str(x) for x in v.get("via", [])]} for k, v in raw.get("users", {}).items()}
            self.opted_out = {int(x) for x in raw.get("opted_out", [])}
            self.sent = {str(k): {int(x) for x in v} for k, v in raw.get("sent", {}).items()}
            self.seeded = bool(raw.get("seeded"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError, AttributeError):
            bad = self.path.with_name(f"{self.path.name}.bad-{int(self.clock())}")
            try:
                os.replace(self.path, bad)
            except OSError:
                bad = None
            log.warning("Could not read %s; moved aside to %s and starting with no contacts", self.path, bad)
            self.users, self.opted_out, self.sent, self.seeded = {}, set(), {}, False

    def _save(self) -> None:
        if self.path is None:
            return
        data = {"users": {str(k): v for k, v in self.users.items()}, "opted_out": sorted(self.opted_out),
                "sent": {k: sorted(v) for k, v in self.sent.items()}, "seeded": self.seeded}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError:
            log.exception("Could not save %s", self.path)

    def add(self, user_id, name: str, via: str) -> bool:
        """记下一个人（重复记只补来源）。user_id 不是 Discord 用户 id（如 App 用户 "app:…"）就忽略。返回是否有变化。"""
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
            return False
        u = self.users.get(user_id)
        if u is None:
            self.users[user_id] = {"name": name, "first_seen": self.clock(), "via": [via]}
        elif via in u["via"] and (u["name"] == name or not name):
            return False
        else:
            if via not in u["via"]:
                u["via"].append(via)
            if name:
                u["name"] = name
        self._save()
        return True

    def add_many(self, people: Iterable[tuple[int, str]], via: str) -> int:
        n = 0
        for uid, name in people:
            if isinstance(uid, int) and uid > 0 and uid not in self.users:
                self.users[uid] = {"name": name, "first_seen": self.clock(), "via": [via]}
                n += 1
        if n:
            self._save()
        return n

    def mark_seeded(self) -> None:
        self.seeded = True
        self._save()

    def opt_out(self, user_id: int) -> bool:
        """返回之前是不是还在订阅。"""
        was = user_id not in self.opted_out
        self.opted_out.add(user_id)
        self._save()
        return was

    def opt_in(self, user_id: int) -> bool:
        was = user_id in self.opted_out
        self.opted_out.discard(user_id)
        self._save()
        return was

    def pending(self, version: str) -> list[int]:
        """这个版本还没发、也没退订的人，按先认识的在前。"""
        done = self.sent.get(version, set())
        return [uid for uid, _ in sorted(self.users.items(), key=lambda kv: kv[1]["first_seen"])
                if uid not in done and uid not in self.opted_out]

    def mark_sent(self, version: str, user_id: int) -> None:
        self.sent.setdefault(version, set()).add(user_id)
        self._save()


async def announce(store: ContactStore, release: Release, send: Callable[[int, str], Awaitable[bool]],
                   sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> tuple[int, int]:
    """把 release 私信给还没收到的人。send(user_id, text) 返回是否发出去了（发不出去也算处理过，不再重试）。
    返回 (发出去的, 没发出去的)。"""
    text = message_text(release)
    ok = failed = 0
    for i, uid in enumerate(store.pending(release.version)):
        if i:
            await sleep(SEND_INTERVAL)
        if uid in store.opted_out:      # 发的过程中有人退订了
            continue
        try:
            sent = await send(uid, text)
        except Exception:
            log.exception("Release DM to %s failed", uid)
            sent = False
        store.mark_sent(release.version, uid)
        if sent:
            ok += 1
        else:
            failed += 1
    if ok or failed:
        log.info("Release %s DMed to %d user(s), %d could not be reached", release.version, ok, failed)
    return ok, failed


def ids_in_text(text: str) -> list[int]:
    """汇报频道消息里的 <@id>（私信汇报写成「**名字** (<@id>) in DM」）。"""
    return [int(x) for x in MENTION_RE.findall(text or "")]

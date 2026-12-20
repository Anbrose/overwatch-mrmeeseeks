"""App 用户与令牌存储：邀请码一次性、过期、换发令牌、作废、持久化且不存明文。

运行：python tests/test_app_users.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))

import app_users as au  # noqa: E402

results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def test_create_and_redeem():
    s = au.AppUserStore(None, clock=Clock())
    user, code = s.create("小明", 42, 7)
    check("code is 8 chars from alphabet", len(code) == 8 and all(c in au.CODE_ALPHABET for c in code))
    got = s.redeem(code.upper())
    check("redeem returns user+token", got is not None and got[0].id == user.id)
    check("verify token", s.verify(got[1]).id == user.id)
    u3, c3 = s.create("c", 3, 4)
    check("redeem tolerates spaces, dashes, case", s.redeem(" " + c3[:4].upper() + "-" + c3[4:] + " ") is not None)
    u2, c2 = s.create("b", 1, 2)
    check("dashed code ok", s.redeem(c2[:4] + "-" + c2[4:]) is not None)
    check("unknown token", s.verify("nope") is None)
    check("ids unique", user.id != u2.id)


def test_unlinked_user():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "u.json"
        s = au.AppUserStore(path, clock=Clock())
        user, code = s.create("小红", None, None)
        check("unlinked: create ok, linked False, ids None", user.linked is False
              and user.discord_user_id is None and user.channel_id is None)
        check("unlinked: can redeem", s.redeem(code) is not None)
        again = au.AppUserStore(path, clock=Clock()).all()
        check("unlinked: saved as null and read back as None", len(again) == 1 and again[0].discord_user_id is None
              and again[0].channel_id is None and again[0].linked is False)
        raw = json.loads(path.read_text(encoding="utf-8"))["users"][0]
        check("unlinked: null on disk", raw["discord_user_id"] is None and raw["channel_id"] is None)
        linked, _ = s.create("a", 1, 2)
        check("linked property", linked.linked is True)
        for args in (("x", 1, None), ("x", None, 1)):
            try:
                s.create(*args)
                ok = False
            except ValueError:
                ok = True
            check(f"half-linked {args!r} raises ValueError", ok)


def test_code_one_time():
    s = au.AppUserStore(None, clock=Clock())
    _, code = s.create("a", 1, 2)
    check("first redeem", s.redeem(code) is not None)
    check("second redeem None", s.redeem(code) is None)


def test_code_expires():
    clk = Clock()
    s = au.AppUserStore(None, clock=clk)
    _, code = s.create("a", 1, 2)
    clk.t += au.INVITE_TTL + 1
    check("expired code None", s.redeem(code) is None)


def test_reinvite_replaces_token():
    s = au.AppUserStore(None, clock=Clock())
    user, code = s.create("a", 1, 2)
    _, old = s.redeem(code)
    new_code = s.reinvite(user.id)
    check("reinvite returns code", new_code is not None and len(new_code) == 8)
    check("old token still valid until redeem", s.verify(old) is not None)
    _, new = s.redeem(new_code)
    check("old token invalid", s.verify(old) is None)
    check("new token valid", s.verify(new).id == user.id)
    check("reinvite unknown", s.reinvite("zzz") is None)


def test_reinvite_voids_old_code():
    s = au.AppUserStore(None, clock=Clock())
    user, code = s.create("a", 1, 2)
    s.reinvite(user.id)
    check("old code void", s.redeem(code) is None)


def test_revoked_token():
    s = au.AppUserStore(None, clock=Clock())
    user, code = s.create("a", 1, 2)
    _, tok = s.redeem(code)
    check("revoke True", s.revoke(user.id) is True)
    check("revoked verify None", s.verify(tok) is None)
    check("revoked reinvite None", s.reinvite(user.id) is None)
    check("revoke unknown False", s.revoke("zzz") is False)
    check("all lists revoked", [u.revoked for u in s.all()] == [True])


def test_revoked_invite_and_ttl_boundary():
    clock = Clock()
    s = au.AppUserStore(None, clock=clock)
    user, code = s.create("a", 1, 2)
    s.revoke(user.id)
    check("revoked user's invite cannot be redeemed", s.redeem(code) is None)
    _, c2 = s.create("b", 1, 2)
    clock.t += au.INVITE_TTL
    check("redeem at exactly INVITE_TTL succeeds", s.redeem(c2) is not None)
    _, c3 = s.create("c", 1, 2)
    clock.t += au.INVITE_TTL + 1
    check("redeem at INVITE_TTL + 1 fails", s.redeem(c3) is None)


def test_bad_row_and_bad_file():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "u.json"
        s = au.AppUserStore(p)
        user, code = s.create("good", 1, 2)
        import json
        raw = json.loads(p.read_text(encoding="utf-8"))
        raw["users"].append({"id": "bad", "discord_user_id": "x"})
        p.write_text(json.dumps(raw), encoding="utf-8")
        s2 = au.AppUserStore(p)
        check("bad row skipped, good row kept", [u.id for u in s2.all()] == [user.id])
        check("good row's invite still redeemable", s2.redeem(code) is not None)
        s2.create("another", 3, 4)
        s3 = au.AppUserStore(p)
        check("create() keeps good row on disk", user.id in [u.id for u in s3.all()] and len(s3.all()) == 2)
        q = Path(d) / "g.json"
        q.write_text("{not json", encoding="utf-8")
        s4 = au.AppUserStore(q)
        moved = [f for f in os.listdir(d) if f.startswith("g.json.bad-")]
        check("garbage file moved aside to .bad-", s4.all() == [] and len(moved) == 1 and not q.exists())


def test_persist():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "sub" / "app_users.json"
        s = au.AppUserStore(p)
        user, code = s.create("a", 1, 2)
        _, tok = s.redeem(code)
        user2, code2 = s.create("b", 3, 4)
        s2 = au.AppUserStore(p)
        check("token valid after reload", s2.verify(tok).id == user.id)
        check("pending code survives reload", s2.redeem(code2) is not None)
        raw = p.read_text(encoding="utf-8")
        check("no plaintext token/code", tok not in raw and code not in raw and code2 not in raw)
        p.write_text("{bad", encoding="utf-8")
        check("corrupt file tolerated", au.AppUserStore(p).all() == [])
        check("missing file tolerated", au.AppUserStore(Path(d) / "none.json").all() == [])


def test_unreadable_file_not_overwritten():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "users.json"
        path.mkdir()                       # 读的时候是 OSError（不是内容坏了）
        store = au.AppUserStore(path)
        store.create("小明", 1, 2)
        check("读不了的文件：不挪走", path.is_dir() and not any(p.name.startswith("users.json.bad-") for p in Path(d).iterdir()))
        check("读不了的文件：之后也不写盘", path.is_dir())


if __name__ == "__main__":
    test_create_and_redeem()
    test_unlinked_user()
    test_code_one_time()
    test_code_expires()
    test_reinvite_replaces_token()
    test_reinvite_voids_old_code()
    test_revoked_token()
    test_revoked_invite_and_ttl_boundary()
    test_bad_row_and_bad_file()
    test_unreadable_file_not_overwritten()
    test_persist()
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    sys.exit(1 if failed else 0)

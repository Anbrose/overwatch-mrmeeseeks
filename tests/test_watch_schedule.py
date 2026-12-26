"""约片：时间解析（悉尼时间）、显示、约定存盘。运行：python tests/test_watch_schedule.py"""
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "server"))

from vod_search import Episode, Line, Show  # noqa: E402
from watch_schedule import (MAX_PER_CHANNEL, REMIND_BEFORE, TZ, ScheduleFull, ScheduleStore, WhenError,  # noqa: E402
                            cn_number, parse_when, when_text)

results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


def at(y, mo, d, h, mi=0):
    return dt.datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp()


NOW = at(2026, 12, 27, 15, 0)      # 周日 15:00（悉尼，夏令时）


def parsed(text, now=NOW):
    w = parse_when(text, now)
    return None if w is None else (dt.datetime.fromtimestamp(w.at, TZ).strftime("%m-%d %H:%M"), w.rest)


def err(text, now=NOW):
    try:
        parse_when(text, now)
    except WhenError as e:
        return str(e)
    return None


def test_cn_number():
    check("中文数字", [cn_number(x) for x in ("8", "八", "十", "十二", "二十", "三十五", "两", "")]
          == [8, 8, 10, 12, 20, 35, 2, None])
    check("认不出的", cn_number("百") is None and cn_number("十十") is None)


def test_parse():
    check("今晚8点", parsed("今晚8点 绝命毒师") == ("12-27 20:00", "绝命毒师"))
    check("今晚8点半", parsed("今晚8点半 绝命毒师") == ("12-27 20:30", "绝命毒师"))
    check("晚上八点二十（中文数字、分）", parsed("晚上八点二十分 X") == ("12-27 20:20", "X"))
    check("明天20:30（全角冒号、逗号）", parsed("明天20：30，狂飙") == ("12-28 20:30", "狂飙"))
    check("9pm", parsed("9pm X") == ("12-27 21:00", "X"))
    check("10:30am 已过 → 明天", parsed("10:30am X") == ("12-28 10:30", "X"))
    check("只写钟点：8点 → 今晚 8 点", parsed("8点 X") == ("12-27 20:00", "X"))
    check("只写钟点：2点 → 先看下午，已过 → 明天下午", parsed("2点 X") == ("12-28 14:00", "X"))
    check("只写钟点：16:00 今天", parsed("16:00 X") == ("12-27 16:00", "X"))
    check("只写钟点：9:00 上午已过 → 今晚 21:00", parsed("9:00 X") == ("12-27 21:00", "X"))
    check("「点」后面的中文不当分钟", parsed("今晚8点一人之下") == ("12-27 20:00", "一人之下")
          and parsed("8点30 X") == ("12-27 20:30", "X") and parsed("8点 二十不惑") == ("12-27 20:00", "二十不惑"))
    check("周六晚上9点", parsed("周六晚上9点 X") == ("01-02 21:00", "X"))
    check("星期日上午10点（今天已过 → 下周）", parsed("星期日上午10点 X") == ("01-03 10:00", "X"))
    check("周日晚上（今天还没到 → 今天）", parsed("周日晚上9点 X") == ("12-27 21:00", "X"))
    check("中午12点 → 明天中午", parsed("中午12点 X") == ("12-28 12:00", "X"))
    check("中午1点 → 13 点", parsed("明天中午1点 X") == ("12-28 13:00", "X"))
    check("凌晨1点 → 明天 01:00", parsed("凌晨1点 X") == ("12-28 01:00", "X"))
    check("后天", parsed("后天下午3点 X") == ("12-29 15:00", "X"))
    check("「今晚8点看X」去掉「看」", parsed("今晚8点看绝命毒师") == ("12-27 20:00", "绝命毒师"))
    check("「一起看」也去掉", parsed("今晚8点 一起看 繁花") == ("12-27 20:00", "繁花"))
    check("开头不是时间 → None", parse_when("绝命毒师", NOW) is None and parse_when("2046", NOW) is None)
    check("没片名：rest 为空", parsed("今晚8点") == ("12-27 20:00", ""))
    check("今天已经过了 → 报错", err("今天上午10点 X") == "这个时间已经过了")
    check("钟点不对 → 报错", "看不懂" in (err("明天25点 X") or "") and "看不懂" in (err("13pm X") or "")
          and "看不懂" in (err("今晚8点70分 X") or ""))
    check("1 分钟以内 → 算已经过了", err("今天15:00 X", at(2026, 12, 27, 14, 59) + 30) == "这个时间已经过了"
          and err("今天15:00 X", at(2026, 12, 27, 14, 58)) is None)
    late = at(2026, 12, 27, 23, 0)
    check("超过 7 天 → 报错", err("周日晚上9点 X", late) is None and parsed("周日晚上9点 X", late)[0] == "01-03 21:00")
    # 夏令时切换：2027-04-04 凌晨 3 点回拨
    before = at(2027, 4, 3, 12, 0)
    w = parse_when("明天晚上8点 X", before)
    check("跨夏令时切换：仍是当地 20:00", dt.datetime.fromtimestamp(w.at, TZ).hour == 20)


def test_when_text():
    check("今天 / 明天 / 后天", when_text(at(2026, 12, 27, 20), NOW) == "今天 20:00"
          and when_text(at(2026, 12, 28, 8, 30), NOW) == "明天 08:30" and when_text(at(2026, 12, 29, 21), NOW) == "后天 21:00")
    check("更远：日期 + 周几", when_text(at(2027, 1, 2, 21), NOW) == "1月2日（周六）21:00")


def mkshow(title="绝命毒师"):
    return Show(f"{title}|2008", title, 2008, "美剧", [Line("a", [Episode("第1集", "https://a.example/1.m3u8")])],
                pic="https://img.example/p.jpg")


def test_store():
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "s.json"
        st = ScheduleStore(path)
        s = st.add(1, 10, "小明", mkshow(), NOW + 3600)
        check("约定：发起人自动报名", s.attendees == [10] and st.get(s.sched_id) is s)
        check("我要来：报名 / 再点取消", st.toggle(s.sched_id, 20) is True and st.toggle(s.sched_id, 20) is False
              and st.toggle(s.sched_id, 30) is True and s.attendees == [10, 30])
        check("不在的约定 toggle → None", st.toggle("nope", 1) is None)
        st.set_message(s.sched_id, 555)
        back = ScheduleStore(path)
        b = back.get(s.sched_id)
        check("存盘读回：片、时间、报名、消息原样", b is not None and b.show == s.show and b.at == s.at
              and b.attendees == [10, 30] and b.message_id == 555 and b.creator_name == "小明")
        check("提醒窗口：开始前 5 分钟内、还没提醒过", st.to_remind(NOW) == []
              and st.to_remind(NOW + 3600 - REMIND_BEFORE) == [s] and st.to_remind(NOW + 3600) == [])
        st.mark_reminded(s.sched_id)
        check("提醒过不再提醒", st.to_remind(NOW + 3600 - 60) == [] and ScheduleStore(path).get(s.sched_id).reminded)
        check("到点", st.due(NOW) == [] and st.due(NOW + 3600) == [s])
        for i in range(MAX_PER_CHANNEL - 1):
            st.add(1, 10, "小明", mkshow(f"片{i}"), NOW + 7200 + i)
        try:
            st.add(1, 10, "小明", mkshow("多一个"), NOW + 9000)
            full = False
        except ScheduleFull:
            full = True
        check("每个频道最多 MAX_PER_CHANNEL 个", full and len(st.in_channel(1)) == MAX_PER_CHANNEL)
        other = st.add(2, 10, "小明", mkshow("别的频道"), NOW + 100)
        check("按频道分开、按时间排", [x.channel_id for x in st.in_channel(2)] == [2]
              and st.in_channel(1)[0] is s)
        check("删除", st.remove(other.sched_id) is other and st.get(other.sched_id) is None
              and st.remove(other.sched_id) is None)

        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["schedules"].append({"id": "bad"})
        path.write_text(json.dumps(raw), encoding="utf-8")
        check("坏的一条跳过", len(ScheduleStore(path).items) == MAX_PER_CHANNEL)
        path.write_text("{not json", encoding="utf-8")
        check("文件坏了：空", ScheduleStore(path).items == {})
    check("path=None 只在内存", ScheduleStore(None).add(1, 2, "x", mkshow(), NOW + 100).sched_id)


if __name__ == "__main__":
    test_cn_number()
    test_parse()
    test_when_text()
    test_store()
    failed = [n for n, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    sys.exit(1 if failed else 0)

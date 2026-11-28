"""赛事数据解析测试：tests/fixtures/esports/ 下是 Liquipedia:Matches（API parse 结果；2026-11-28 改版后的 match-ticker-card 格式）
和 esports.overwatch.com 首页。

运行：python tests/test_esports.py
"""
import asyncio
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "server"))

import esports  # noqa: E402

FIXTURES = os.path.join(ROOT, "tests", "fixtures", "esports")
results = []


def check(name, cond):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name, flush=True)


def page():
    with open(os.path.join(FIXTURES, "liquipedia_matches.json"), encoding="utf-8") as f:
        return json.load(f)["parse"]["text"]


def find(matches, team1, team2):
    return next(m for m in matches if m["team1"] == team1 and m["team2"] == team2)


def test_parse_matches():
    all_matches = esports.parse_matches(page())
    check("解析出全部 76 场（含弃权的 2 场）", len(all_matches) == 76)
    check("id 唯一", len({m["id"] for m in all_matches}) == 76)
    m = find(all_matches, "Team Peps", "Spacestation Gaming")
    check("即将进行的比赛字段", m == {
        "id": "Overwatch Champions Series/2026/World Finals#Results|1796184000|Team Peps|Spacestation Gaming",
        "start": 1796184000,
        "tournament": "Overwatch Champions Series/2026/World Finals#Results",
        "label": "OWCS World Finals",
        "team1": "Team Peps", "team2": "Spacestation Gaming", "best_of": 3,
        "finished": False, "score": None,
        "url": "https://liquipedia.net/overwatch/Overwatch_Champions_Series/2026/World_Finals#Results"})
    done = find(all_matches, "T1", "Crazy Raccoon")
    check("已结束的比赛带比分、Bo7，卡片头的阶段进 label",
          done["finished"] is True and done["score"] == [4, 1] and done["best_of"] == 7
          and done["label"] == "OWCS Asia Stage 3 - Main Bracket"
          and done["id"] == "Overwatch Champions Series/2026/Asia/Stage 3#Main Bracket|1795343400|T1|Crazy Raccoon")
    ff = find(all_matches, "Texas A&M University Maroon", "Winthrop University")
    check("弃权（FF / W）：队名照常、HTML 实体解码，不算有比分的已结束", ff["finished"] is False and ff["score"] is None)
    check("TBD 队伍保留", find(all_matches, "Dallas Fuel", "TBD")["best_of"] == 5
          and any(x["team1"] == "TBD" and x["team2"] == "TBD" for x in all_matches))
    redlink = ('<div class="match-ticker-card" data-match-timestamp="1"><div class="match-ticker-card&#95;&#95;header">'
               '<span class="match-info-countdown"><span class="timer-object" data-timestamp="1">x</span></span>'
               '<div>Bo3</div></div><div class="match-ticker-card&#95;&#95;opponents">'
               + ''.join('<div class="match-ticker-card&#95;&#95;opponent"><div class="block-team">'
                         '<span class="team-template-image-icon"><i class="far fa-users"></i></span>'
                         f'<span class="name team-name-dynamic"><a href="/x" class="new" title="{t} (page does not exist)">'
                         f'<div class="team-name">{t}</div></a></span></div><div></div></div>' for t in ("Alpha", "Beta"))
               + '</div><div class="match-ticker-card-tournament"><span class="match-ticker-card-tournament-name">'
                 '<a href="/overwatch/Some_Cup#Day_1" title="Some Cup">Some Cup</a></span></div></div>')
    rl = esports.parse_matches(redlink)
    check("队伍页不存在时去掉 '(page does not exist)'", len(rl) == 1 and (rl[0]["team1"], rl[0]["team2"]) == ("Alpha", "Beta")
          and rl[0]["label"] == "Some Cup" and rl[0]["tournament"] == "Some Cup#Day 1")
    check("坏块被跳过、不抛异常", esports.parse_matches('<div class="match-ticker-card" ><span>broken</span>') == [])
    check("改版前的 match-info 格式不再识别", esports.parse_matches('<div class="match-info"><span class="name">A</span></div>') == [])
    check("空页面返回空列表", esports.parse_matches("") == [])


def test_official_filter():
    off = esports.official(esports.parse_matches(page()))
    check("只保留 OWCS / 世界杯（33 场）", len(off) == 33)
    check("全部是 OWCS 赛事", all(m["tournament"].startswith("Overwatch Champions Series/") for m in off))
    check("FACEIT League 被过滤", not any("FACEIT" in m["tournament"] for m in off))
    check("世界杯前缀也算官方", esports.official([{"tournament": "Overwatch World Cup/2026/Finals"}]) != [])


def test_parse_news():
    with open(os.path.join(FIXTURES, "owesports_home.html"), encoding="utf-8") as f:
        news = esports.parse_news(f.read())
    check("首页新闻：链接、标题、日期", news[0] == {
        "url": "https://esports.overwatch.com/en-us/news/owwc-finals-at-blizzcon-viewers-guide",
        "title": "OWWC FINALS AT BLIZZCON VIEWERS GUIDE", "date": "9/9/2026"})
    check("取不到标题时为 None，链接仍保留", news[1] == {
        "url": "https://esports.overwatch.com/en-us/news/owcs-2025", "title": None, "date": None})
    check("同一链接去重", len(esports.parse_news(
        '<a href="https://esports.overwatch.com/en-us/news/a">x</a><a href="https://esports.overwatch.com/en-us/news/a">y</a>'
    )) == 1)


def test_fetch_page_changed():
    class FakeResp:
        def __init__(self, payload):
            self.payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        async def json(self, content_type=None):
            return self.payload

    class FakeSession:
        def __init__(self, payload):
            self.payload, self.calls = payload, []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def get(self, url, params=None):
            self.calls.append((url, params))
            return FakeResp(self.payload)

    orig = esports._session, esports._sleep

    async def no_sleep(s):
        pass
    esports._sleep = no_sleep                 # 两次抓取之间的限速等待不需要真的等
    try:
        changed = FakeSession({"parse": {"text": "<div>redesigned page without match blocks</div>"}})
        esports._session = lambda: changed
        try:
            asyncio.run(esports.fetch_matches())
            raised = False
        except esports.EsportsUnavailable:
            raised = True
        check("页面有内容却解析不出比赛：抛 EsportsUnavailable", raised)
        ok = FakeSession({"parse": {"text": page()}})
        esports._session = lambda: ok
        got = asyncio.run(esports.fetch_matches())
        check("fetch_matches 只返回官方赛事", len(got) == 33)
        check("请求 Liquipedia:Matches 的 parse 接口", ok.calls[0][1]["page"] == "Liquipedia:Matches"
              and ok.calls[0][1]["action"] == "parse")
    finally:
        esports._session, esports._sleep = orig
    check("User-Agent 带项目地址、不含个人信息", "github.com/Anbrose/overwatch-mrmeeseeks" in esports.USER_AGENT
          and "@" not in esports.USER_AGENT)



def test_parse_throttle():
    import rosters
    t, calls, waits = [1000.0], [], []

    async def fake_get(params):
        calls.append((t[0], params["page"]))
        return {"parse": {"text": ""}}

    async def fake_sleep(s):
        waits.append(s)
        t[0] += s
    saved = esports._get_json, esports._clock, esports._sleep, esports._last_parse
    esports._get_json, esports._clock, esports._sleep = fake_get, lambda: t[0], fake_sleep
    esports._last_parse = float("-inf")
    try:
        async def run():
            try:
                await esports.fetch_matches()
            except esports.EsportsUnavailable:
                pass
            t[0] += 5
            await rosters._fetch_page("Overwatch Champions Series/2026/Asia/Stage 3/Korea")
        asyncio.run(run())
        check("赛程和阵容共用 action=parse 限速：两次请求至少隔 30 秒",
              [p for _, p in calls] == ["Liquipedia:Matches", "Overwatch Champions Series/2026/Asia/Stage 3/Korea"]
              and calls[1][0] - calls[0][0] >= 30)
    finally:
        esports._get_json, esports._clock, esports._sleep, esports._last_parse = saved


if __name__ == "__main__":
    test_parse_matches()
    test_official_filter()
    test_parse_news()
    test_fetch_page_changed()
    test_parse_throttle()
    passed = sum(r for _, r in results)
    print(f"\n{passed}/{len(results)} passed")
    sys.exit(0 if passed == len(results) else 1)

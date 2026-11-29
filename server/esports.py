"""Overwatch 赛事数据：Liquipedia 赛程汇总页（比赛）和 esports.overwatch.com 首页（新闻）。

Liquipedia API 条款（liquipedia.net/api-terms-of-use）：必须 gzip、自定义 User-Agent 带联系方式、
action=parse 每 30 秒最多 1 次、结果尽量缓存、注明来源（CC-BY-SA）。这里每 10 分钟才抓一次。

Liquipedia:Matches 的 HTML 里每场比赛是一张 <div class="match-ticker-card" …>（2026-11 改版前是 match-info，
旧格式已不再支持）：
  卡片头：timer-object 的 data-timestamp（Unix 秒），已结束的带 data-finished="finished"；
    后面的 <div> 是「阶段 - BoN」或只有「BoN」
  两个 match-ticker-card__opponent（class 里的下划线写成 &#95;）：有 <a title="全名"> 就取 title，
    否则取 <div class="team-name">（TBD）；块末尾的 <div> 是比分，未开始时为空
  match-ticker-card-tournament-name 里的 <a href="/overwatch/<赛事路径>#<轮次>">显示名</a>
"""
from __future__ import annotations

import asyncio
import html as htmllib
import re
import time
from typing import Any
from urllib.parse import unquote

import aiohttp

LIQUIPEDIA = "https://liquipedia.net"
LIQUIPEDIA_API = LIQUIPEDIA + "/overwatch/api.php"
OW_ESPORTS_HOME = "https://esports.overwatch.com/en-us"
USER_AGENT = "mrmeeseeks-discord-bot/1.0 (https://github.com/Anbrose/overwatch-mrmeeseeks)"
PARSE_INTERVAL = 30.0            # action=parse 每 30 秒最多 1 次（赛程和阵容共用）
OFFICIAL_PREFIXES = ("Overwatch Champions Series/", "Overwatch World Cup/")

_BLOCK = '<div class="match-ticker-card" '
_TIMESTAMP = re.compile(r'data-timestamp="(\d+)"')
# 一个对手：队伍块（图标 span + 名字 span）之后紧跟比分 <div>：数字、空（未开始），或弃权的 W / FF
_OPPONENT = re.compile(r'match-ticker-card&#95;&#95;opponent[^"]*">(.*?)</span></div><div>([^<]*)</div>', re.S)
_TITLE = re.compile(r'<a [^>]*title="([^"]+)"')
_TEAM_NAME = re.compile(r'<div class="team-name">(.*?)</div>', re.S)
_BEST_OF = re.compile(r'<div>(?:([^<]*?) - )?Bo(\d+)</div>')
_TOURNAMENT = re.compile(
    r'class="match-ticker-card-tournament-name"><a href="(/overwatch/[^"]+)"[^>]*>(.*?)</a>', re.S)
_NEWS = re.compile(r'<a[^>]*href="(https://esports\.overwatch\.com/en-us/news/[a-z0-9-]+)"[^>]*>(.*?)</a>', re.S)


class EsportsUnavailable(Exception):
    pass


def _team(opponent: str) -> str:
    m = _TITLE.search(opponent) or _TEAM_NAME.search(opponent)
    name = m.group(1) if m else re.sub(r"<[^>]+>", "", opponent)
    name = htmllib.unescape(name).replace(" (page does not exist)", "").strip()
    return name or "TBD"


def parse_matches(page_html: str) -> list[dict[str, Any]]:
    """Liquipedia:Matches 解析出的全部比赛（不过滤赛事）。解析不全的块直接跳过。"""
    matches = []
    for block in page_html.split(_BLOCK)[1:]:
        ts, tour = _TIMESTAMP.search(block), _TOURNAMENT.search(block)
        opponents = _OPPONENT.findall(block)
        if not ts or not tour or len(opponents) < 2:
            continue
        href = htmllib.unescape(tour.group(1))
        path = unquote(href[len("/overwatch/"):]).replace("_", " ")
        team1, team2 = _team(opponents[0][0]), _team(opponents[1][0])
        scores = [int(s) for _, s in opponents[:2] if s.strip().isdigit()]   # 弃权（W / FF）没有比分
        finished = 'data-finished="finished"' in block and len(scores) == 2
        best_of = _BEST_OF.search(block)
        stage = best_of.group(1).strip() if best_of and best_of.group(1) else ""
        name = htmllib.unescape(re.sub(r"<[^>]+>", "", tour.group(2))).strip()
        start = int(ts.group(1))
        matches.append({
            "id": f"{path}|{start}|{team1}|{team2}",
            "start": start,
            "tournament": path,
            "label": f"{name} - {htmllib.unescape(stage)}" if stage else name,
            "team1": team1,
            "team2": team2,
            "best_of": int(best_of.group(2)) if best_of else None,
            "finished": finished,
            "score": scores if finished else None,
            "url": LIQUIPEDIA + href,
        })
    return matches


def official(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [m for m in matches if m["tournament"].startswith(OFFICIAL_PREFIXES)]


def parse_news(page_html: str) -> list[dict[str, Any]]:
    """官方首页上的新闻链接（去重保序）；取不到标题或日期时为 None。"""
    news, seen = [], set()
    for url, body in _NEWS.findall(page_html):
        if url in seen:
            continue
        seen.add(url)
        title = re.search(r"<h2[^>]*>(.*?)</h2>", body, re.S)
        date = re.search(r"(\d{1,2}/\d{1,2}/\d{4})", body)
        news.append({"url": url,
                     "title": htmllib.unescape(re.sub(r"<[^>]+>", "", title.group(1))).strip() if title else None,
                     "date": date.group(1) if date else None})
    return news


def _session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"},
                                 timeout=aiohttp.ClientTimeout(total=30))


async def _get_json(params: dict[str, str]) -> dict[str, Any]:
    async with _session() as session, session.get(LIQUIPEDIA_API, params=params) as resp:
        resp.raise_for_status()
        return await resp.json(content_type=None)


_clock = time.monotonic
_sleep = asyncio.sleep
_last_parse = float("-inf")
_parse_lock: asyncio.Lock | None = None


async def parse_page(page: str) -> dict[str, Any]:
    """Liquipedia action=parse。整个进程共用一个限速：两次请求之间至少隔 PARSE_INTERVAL 秒。"""
    global _last_parse, _parse_lock
    if _parse_lock is None:
        _parse_lock = asyncio.Lock()
    async with _parse_lock:
        wait = PARSE_INTERVAL - (_clock() - _last_parse)
        if wait > 0:
            await _sleep(wait)
        try:
            return await _get_json({"action": "parse", "page": page, "prop": "text",
                                    "format": "json", "formatversion": "2"})
        finally:
            _last_parse = _clock()


async def fetch_matches() -> list[dict[str, Any]]:
    """官方赛事的比赛。页面有内容却一场都解析不出来时视为改版，抛 EsportsUnavailable。"""
    data = await parse_page("Liquipedia:Matches")
    page_html = (data.get("parse") or {}).get("text") or ""
    matches = parse_matches(page_html)
    if not matches:
        raise EsportsUnavailable(f"no matches parsed from Liquipedia:Matches ({len(page_html)} chars)")
    return official(matches)


async def fetch_news() -> list[dict[str, Any]]:
    async with _session() as session, session.get(OW_ESPORTS_HOME) as resp:
        resp.raise_for_status()
        return parse_news(await resp.text())

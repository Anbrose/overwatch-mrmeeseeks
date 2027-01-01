"""mrmeeseeks 服务器入口：Discord bot + WebSocket 配对服务，跑在同一个进程里。

频道里的指令：
  @mrmeeseeks            连接一个本地客户端（选择标识 -> 私发 8 位配对码），也可写 connect
  @mrmeeseeks status     查看所有在线客户端
  @mrmeeseeks player <BattleTag>  用 OverFast 查玩家段位和常用英雄
  @mrmeeseeks analyze    用本频道最近一次识别结果重新给建议
  @mrmeeseeks label      拿出待标注的未知头像
  @mrmeeseeks disconnect 解绑当前频道里的客户端
  @mrmeeseeks help       显示帮助
  @mrmeeseeks wishes [游戏] [7d]  管理员导出许愿 CSV（私信发送）
  @mrmeeseeks announce   管理员发多语言公告（表单 -> 翻译预览 -> 发布），见 announce.py
  @mrmeeseeks patches here|off|status  官方补丁说明推送频道，见 patch_feed.py
  @mrmeeseeks esports here|off|status  赛事推送的默认频道，见 esports_feed.py
  @mrmeeseeks region <赛区> [off]       把当前频道绑定成某赛区的频道（赛事推送和开播通知共用），见 regions.py
  @mrmeeseeks live add|remove|list     按赛区登记 B 站直播间，开播时通知，见 live_watch.py
  @mrmeeseeks 一起看 <链接、片名或台名>  开一起看房间（B 站 / YouTube 链接，按片名搜影视，或按台名看电视直播；也可写 watch），见 watch_ui.py
  @mrmeeseeks 电视 [配对码 [名字]]  绑定电视：电视打开一起看首页显示配对码，在哪个频道发就绑到哪个频道，之后这个
                         频道里开的房间电视自动进去；不带参数列出这个频道的电视，`电视 解绑 <名字|全部>` 解绑（绑的人或
                         频道管理员），见 watch_tvs.py（也可写 tv）
  @mrmeeseeks <问题>     英雄问答（数值、补丁、几枪击杀），见 hero_qa.py

功能许愿频道（WISH_CHANNEL_ID）只接受表单提交，见 wishes.py；许愿子区里的 @ 用来改方案，见 wish_plan.py。
"""
from __future__ import annotations

import asyncio
import functools
import io
import json
import logging
import os
import re
import signal
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Sequence

import discord
import numpy as np
from anthropic import AsyncAnthropic
from dotenv import load_dotenv

import overfast
from announce import AnnounceDesk, AnnouncementStore, LangButton, StartView, Translator
import matchups
import predictions as pr
from esports_feed import EsportsFeed
from prediction_feed import PredictionFeed, week_start
from prediction_ui import PredictButton, PredictionUI, build_view
from logos import LogoCache
from rosters import RosterCache
from live_watch import (DEFAULT_POLL_INTERVAL, BilibiliClient, LiveError, LiveEvent, LiveStore, LiveWatcher, Source,
                        parse_bilibili_target)
from regions import KNOWN_REGIONS, RegionError, RegionStore, normalize_region
from hero_emojis import HeroEmojis
from keybinds import KeyBinds, load_manual as load_manual_keys
from patch_feed import PatchFeed, PatchSummarizer, chinese_names
from analyzer import Analyzer, format_facts, roles_from_roster
from hero_qa import Cooldown, HeroQA
from herodata import HeroStore, load_aliases, refresh_loop
from label_ui import Roster, build_roster, merge_heroes, send_prompts
from labeling import LabelStore
from registry import CODE_TTL_SECONDS, ClientConn, PairingError, Registry
from situation import Situation
from vision.heroes import HeroMatcher
from vision.recognize import Recognizer, to_facts
from vision.text import load_maps
from wish_plan import WishPlanner, WishPlans
from wishes import (WISH_DAILY_LIMIT, WishDesk, WishEntryView, WishLog, WishQuota, ensure_entry, export_csv, parse_export_args,
                    parse_games, select_wishes, vote_count)
import tv_net
import tv_stream
from tv_channels import Channel, ChannelTable, parse_sources_env as parse_tv_lists
import qa_log
import release_notes
from qa_log import QaLog
from release_notes import ContactStore, Release
from vod_search import VodSearch, parse_sources_env
from geoip import BlockLog, GeoDB, parse_allowed
from sysstats import SystemStats
from watch_follow import FollowStore, followed_in, new_names, run_daily as run_follow_daily
from watch_progress import ProgressRecorder, ProgressStore, fmt_position
from watch_requests import DAILY_LIMIT as REQUEST_DAILY_LIMIT, RequestStore
from watch_rooms import RoomManager
from watch_schedule import (LATE_LIMIT, MAX_PER_CHANNEL as SCHEDULE_MAX, ScheduleFull, ScheduleStore, WhenError,
                            parse_when, when_text)
from watch_store import RoomStore
from watch_tvs import NAME_MAX, MAX_PER_CHANNEL, NameTaken, TooManyTvs, TvDeviceStore
from app_users import AppUserStore
from watch_api import setup_api
from watch_server import WatchServer, load_admin_key
from watch_service import Creator, ServiceError, WatchService
from watch_sources import QUALITY_QN, Sources, find_link
from watch_ui import (HOST_LINK_FAILED, PICK_PREPARING, CardStore, FollowButton, PendingSearch, PickSelect, RequestButton,
                      ScheduleButton, WatchUI, build_follow_view, build_pick_embeds, build_pick_view, build_schedule_view,
                      build_want_view, host_link_text, search_header, card_text, build_view as build_watch_view)
from ws_server import WSServer

DATA_DIR = Path(__file__).resolve().parent / "data"
AUTO_PROMPTS = 3     # 每次截图最多当场弹几个未知头像
LABEL_BATCH = 5      # @mrmeeseeks label 一次拿几个

log = logging.getLogger("mrmeeseeks")

HELP_TEXT = (
    "**mrmeeseeks commands**\n"
    "`@mrmeeseeks` or `@mrmeeseeks connect` Connect a local client (pick its ID and I'll DM you an 8-digit pairing code)\n"
    "`@mrmeeseeks status` List online clients\n"
    "`@mrmeeseeks player Name#1234` Look up a player's ranks and most played heroes (case-sensitive BattleTag)\n"
    "`@mrmeeseeks analyze` Re-run advice on the latest recognized situation in this channel\n"
    "`@mrmeeseeks label` Label portraits I couldn't recognize\n"
    "`@mrmeeseeks disconnect` Unpair the client bound to this channel\n"
    "`@mrmeeseeks esports here` / `esports off` Post OWCS schedule, reminders, results and news in this channel "
    "(needs Manage Channels); `esports status` shows the current setup; "
    "`esports preview` posts samples here\n"
    "`@mrmeeseeks predictions` Prediction leaderboard (this week, season, your rank); "
    "`predictions reset` starts a new season (needs Manage Server)\n"
    "`@mrmeeseeks region cn` Make this channel the home of one region (cn, asia, korea, japan, pacific, emea, na, world): "
    "its matches and live alerts go here instead of the esports channel; `region cn off` unbinds, `region` lists\n"
    "`@mrmeeseeks live add <region> <Bilibili room url> [label]` Alert that region's channel when the room goes live; "
    "`live remove <url>`, `live list`\n"
    "`@mrmeeseeks patches here` / `patches off` Post a summary of each new official Overwatch patch in this channel "
    "(needs Manage Channels); `patches status` shows the latest patch\n"
    "`@mrmeeseeks 一起看 <Bilibili/YouTube link, show name or TV channel>` (or `watch`) Open a synced watch-together room; "
    "`一起看 帮助` for more\n"
    "`@mrmeeseeks 退订` Stop update DMs\n"
    "`@mrmeeseeks help` Show this help\n"
    "In DMs, no `@mrmeeseeks` needed (admins can read DMs)\n"
    "`@mrmeeseeks wishes [game] [7d]` (admins) Get feature wishes with their votes as a CSV by DM\n"
    "`@mrmeeseeks announce` (admins) Post an announcement with buttons to read it in "
    "简体中文 / 繁體中文 / English / 日本語 / 한국어\n"
    "`@mrmeeseeks <question>` Ask about heroes, e.g. `was Cassidy nerfed recently?`, "
    "`Tracer HP`, `how many Cassidy headshots kill Mauga at 30m?`"
)
COMMANDS = ("connect", "status", "disconnect", "help", "analyze", "label", "announce",
            "退订", "unsubscribe", "订阅", "subscribe")
UNSUBSCRIBED = "好的，以后不再私信你更新通知。想恢复就发 `@mrmeeseeks 订阅`（私信里直接发 `订阅`）。"
SUBSCRIBED = "好的，以后有更新会私信告诉你。不想收了就发 `退订`。"
REPORT_SCAN_LIMIT = 5000      # 第一次建收件人名单时，往回翻私信汇报频道多少条
ARG_COMMANDS = ("player", "esports", "patches", "wishes", "region", "live", "predictions", "一起看", "watch", "电视", "tv",
                "继续", "continue", "追更", "follow", "约", "schedule")     # 带参数的指令；参数保留大小写（BattleTag 大小写敏感）
LIVE_USAGE = ("Usage: `@mrmeeseeks live add <region> <Bilibili room url or id> [label]`, "
              "`live remove <room url or id>` or `live list`. Bind the region's channel first with `@mrmeeseeks region <region>`.")
ASK_COOLDOWN_SECONDS = 5
# 私信里不能用的指令：都是给服务器频道做设置的（predictions 只有 reset 不行，见 on_message）
GUILD_ONLY = ("esports", "patches", "region", "live", "announce")
DM_GUILD_ONLY = "This command only works in a server channel, not in DMs."
WATCH_USAGE = "用法：@mrmeeseeks 一起看 <B站或YouTube链接、片名或台名>"
WATCH_HELP_TEXT = (
    "**一起看**\n"
    "`@mrmeeseeks 一起看 <B站或YouTube链接、片名或台名>` 开一个同步播放的房间（也可以写 `watch`）\n"
    "`@mrmeeseeks 继续 [片名]` 接着这个频道上次看的剧，开在上次那一集、停在上次的位置（也可以写 `continue`）\n"
    "`@mrmeeseeks 电视 <配对码> [名字]` 绑定电视（在电视专属的频道里发）：之后这个频道开的房间电视自己进去；`电视` 列出，`电视 解绑 <名字|全部>`\n"
    "`@mrmeeseeks 约 <时间> <片名>` 约大家一起看（悉尼时间，如 `约 今晚8点 绝命毒师`）：点「我要来」的人开始前 5 分钟被 @，"
    "到点自动开房；`约` 列出这里的约定（也可以写 `schedule`）\n"
    "`@mrmeeseeks 追更` 这里近 30 天一起看过的剧出了新集，每天 18:00 在这里提醒；`追更 关 <片名>` / `追更 开 <片名>`（也可以写 `follow`）\n"
    "`@mrmeeseeks 一起看 帮助` 显示这条"
)
WATCH_HELP_ARGS = ("帮助", "help", "?", "？")
CONTINUE_PREPARING = "正在找上次看的那一集…"
SCHEDULE_USAGE = "用法：`@mrmeeseeks 约 <时间> <片名>`，例如 `约 今晚8点 绝命毒师`、`约 明天20:30 狂飙`、`约 周六晚上9点 繁花`（悉尼时间）"
SCHEDULE_OFF = "约片没有启用。"
SCHEDULE_TICK = 20.0          # 每隔几秒看一次有没有要提醒 / 开房的约定
FOLLOW_OFF = "追更没有启用。"
FOLLOW_USAGE = "用法：`@mrmeeseeks 追更` 看这里追着的剧；`追更 关 <片名>` 不再提醒这一部；`追更 开 <片名>` 恢复"
FOLLOW_GONE = "这条提醒已经失效了，用 `@mrmeeseeks 一起看 <片名>` 开房吧"
_WATCH_PREFIX = re.compile(r"watch(?=\s|http)", re.IGNORECASE)     # \s 含全角空格


def parse_command(text: str, explicit: bool = True) -> tuple[str, str]:
    """去掉 @ 之后的文本 -> (指令, 参数)。

    空文本是 connect；无参数指令要整句完全匹配，参数是原文；`player Name#1234` 的参数是后半句；
    其余都当作英雄问答，参数是原文。explicit=False 表示消息里没有写 @mrmeeseeks（只是回复了
    bot 的消息）：这种情况下普通文本（如 "thanks"）显示帮助，不调用付费的问答。
    """
    stripped = text.strip()
    if not stripped:
        return "connect", ""
    if stripped.lower() in COMMANDS:
        return stripped.lower(), stripped
    # 一起看：链接可以紧贴指令（`一起看https://…`），也可以用全角空格隔开
    if stripped.startswith("一起看"):
        return "一起看", stripped[len("一起看"):].strip()
    watch = _WATCH_PREFIX.match(stripped)
    if watch:
        return "watch", stripped[len("watch"):].strip()
    head, _, rest = stripped.partition(" ")
    if head.lower() in ARG_COMMANDS:
        return head.lower(), rest.strip()
    return ("ask" if explicit else "help"), stripped


def _age(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes} min" if minutes else f"{int(seconds)} s"


# ---------------- 选择客户端的下拉菜单 ----------------
class ClientSelect(discord.ui.Select):
    def __init__(self, bot: "MeeseeksBot", clients: list[ClientConn]):
        now = time.time()
        options = [
            discord.SelectOption(
                label=c.client_id, value=c.client_id,
                description=f"{c.hostname} · online for {_age(now - c.connected_at)}"[:100])
            for c in clients[:25]
        ]
        super().__init__(placeholder="Choose a client ID to connect", options=options)
        self.bot = bot

    async def callback(self, interaction: discord.Interaction) -> None:
        view: ClientSelectView = self.view  # type: ignore[assignment]
        if interaction.user.id != view.owner_id:
            await interaction.response.send_message("Only the person who started the connection can choose.", ephemeral=True)
            return

        client_id = self.values[0]
        try:
            pending = self.bot.registry.start_pairing(
                client_id, interaction.user.id, str(interaction.user), interaction.channel_id)
        except PairingError as e:
            await interaction.response.send_message(str(e), ephemeral=True)
            return

        client = self.bot.registry.get(client_id)
        try:
            await client.send(type="pair_request", user=str(interaction.user),
                              channel=getattr(interaction.channel, "name", ""),
                              expires_in=CODE_TTL_SECONDS)
        except Exception:
            self.bot.registry.cancel_pairing(client_id)
            await interaction.response.send_message(f"Client {client_id} is offline.", ephemeral=True)
            return

        self.disabled = True
        view.stop()
        await interaction.response.edit_message(
            content=f"Selected **{client_id}**. The pairing code was sent privately to {interaction.user.mention}.",
            view=view)
        await interaction.followup.send(
            f"Your pairing code: **{pending.code}**\n"
            f"Enter it in the **{client_id}** client window. Valid for {CODE_TTL_SECONDS // 60} minutes.",
            ephemeral=True)


class ClientSelectView(discord.ui.View):
    def __init__(self, bot: "MeeseeksBot", owner_id: int, clients: list[ClientConn]):
        super().__init__(timeout=120)
        self.owner_id = owner_id
        self.message: discord.Message | None = None
        self.add_item(ClientSelect(bot, clients))

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]
        if self.message:
            try:
                await self.message.edit(content="Selection timed out. Please @mrmeeseeks again.", view=self)
            except discord.HTTPException:
                pass


# ---------------- Bot 本体 ----------------
class MeeseeksBot(discord.Client):
    watch_ui: WatchUI | None = None          # 一起看：没设置 WATCH_PUBLIC_URL 时为 None
    watch_sources: Sources | None = None
    vod_search: VodSearch | None = None
    watch_server: WatchServer | None = None
    qa_log: QaLog | None = None              # 英雄问答记录（STATE_DIR/qa_log.jsonl）
    report_channel_id: int | None = None     # 私信汇报频道（QA_REPORT_CHANNEL_ID）
    progress: ProgressStore | None = None
    tv_table: ChannelTable | None = None     # 电视直播的频道表：WATCH_TV_LISTS 为空时为 None
    watch_service: WatchService | None = None   # 一起看的搜索和开房（App 的接口也用它）；没给就按上面几项现建
    _watch_ready = False
    contacts: ContactStore | None = None      # 版本更新私信的收件人（见 release_notes）
    release: Release | None = None            # 这次启动要发的更新说明
    _release_task: asyncio.Task | None = None
    follows: FollowStore | None = None        # 追更（watch_follow）
    schedules: ScheduleStore | None = None    # 约片（watch_schedule）
    _plan_tasks: list | None = None

    def __init__(self, registry: Registry, analyzer: Analyzer | None, recognizer: Recognizer,
                 labels: LabelStore, roster: Roster,
                 store: HeroStore | None = None, hero_qa: HeroQA | None = None,
                 esports_feed: EsportsFeed | None = None,
                 wish_channel_id: int | None = None, wish_desk: WishDesk | None = None,
                 wish_plans: WishPlans | None = None, patch_feed: PatchFeed | None = None,
                 regions: RegionStore | None = None, live_watcher: LiveWatcher | None = None,
                 live_notify_offline: bool = False, predictions: pr.PredictionStore | None = None,
                 prediction_ui: PredictionUI | None = None, announce_desk: AnnounceDesk | None = None,
                 watch_ui: WatchUI | None = None, watch_sources: Sources | None = None,
                 vod_search: VodSearch | None = None, watch_server: WatchServer | None = None,
                 progress: ProgressStore | None = None, tv_table: ChannelTable | None = None,
                 qa_log: QaLog | None = None, report_channel_id: int | None = None,
                 watch_service: WatchService | None = None,
                 contacts: ContactStore | None = None, release: Release | None = None,
                 follows: FollowStore | None = None, schedules: ScheduleStore | None = None):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions(everyone=False, roles=False))
        self.registry = registry
        self.analyzer = analyzer
        self.recognizer = recognizer
        self.labels = labels
        self.roster = roster
        self.names = {key: name for heroes in roster.values() for key, name in heroes}
        self.situations: dict[int, Situation] = defaultdict(Situation)
        self.overfast = overfast.OverFast()
        self.store = store
        self.hero_qa = hero_qa
        self.ask_cooldown = Cooldown(ASK_COOLDOWN_SECONDS)
        self.esports_feed = esports_feed
        self.patch_feed = patch_feed
        self.regions = regions if regions is not None else RegionStore(None)
        self.live_watcher = live_watcher
        self.live_notify_offline = live_notify_offline
        if live_watcher is not None:
            live_watcher.notify = self._live_notify
        self.wish_channel_id = wish_channel_id
        self.wish_desk = wish_desk
        self.wish_plans = wish_plans
        self.wish_view = WishEntryView(wish_desk) if wish_desk else None
        self._wish_entry_ready = False
        self.predictions = predictions
        self.prediction_ui = prediction_ui
        self.announce_desk = announce_desk
        self.watch_ui = watch_ui
        self.watch_sources = watch_sources
        self.vod_search, self.watch_server, self.progress = vod_search, watch_server, progress
        self.tv_table = tv_table
        self.watch_service = watch_service
        self.qa_log, self.report_channel_id = qa_log, report_channel_id
        self.contacts, self.release = contacts, release      # 版本更新私信（见 release_notes）
        self._release_task: asyncio.Task | None = None
        self.follows, self.schedules = follows, schedules
        self._plan_tasks = None
        if watch_ui is not None:
            watch_ui.edit = self.edit_watch
            watch_ui.create_vod_room = self._create_vod_room
            watch_ui.create_tv_room = self._create_tv_room
            watch_ui.create_schedule = self._create_schedule

    def hero_name(self, key: str) -> str:
        return self.names.get(key) or overfast.hero_name(key)

    def _owners(self, channel_id: int) -> set[int]:
        return {c.user_id for c in self.registry.in_channel(channel_id) if c.user_id}

    async def setup_hook(self) -> None:
        if self.prediction_ui:
            PredictButton.handler = self.prediction_ui
            self.add_dynamic_items(PredictButton)   # 竞猜按钮：重启前发的竞猜消息照样能点
        if self.wish_view:
            self.add_view(self.wish_view)     # 持久化按钮：重启前发的入口消息照样能点
        if self.announce_desk:
            LangButton.handler = self.announce_desk
            self.add_dynamic_items(LangButton)      # 公告的语言按钮：重启前发的公告照样能点
        if self.watch_ui:
            PickSelect.handler = self.watch_ui
            RequestButton.handler = self.watch_ui
            self.watch_ui.create_vod_room = self._create_vod_room
            self.watch_ui.create_tv_room = self._create_tv_room
            self.watch_ui.create_schedule = self._create_schedule
            FollowButton.handler = self
            ScheduleButton.handler = self
            # 一起看的搜索选单、「没有我想看的」/「我正在寻找这一部影视资源」按钮、追更和约片的按钮
            self.add_dynamic_items(PickSelect, RequestButton, FollowButton, ScheduleButton)

    async def on_ready(self) -> None:
        log.info("Logged in to Discord as %s", self.user)
        # on_ready 断线重连后会再次触发，入口消息只检查一次
        if self.wish_view and self.wish_channel_id and not self._wish_entry_ready:
            self._wish_entry_ready = True
            try:
                await ensure_entry(await self._channel(self.wish_channel_id), self.wish_desk.quota, self.wish_view)
            except discord.HTTPException:
                log.exception("Could not set up the wish channel %s", self.wish_channel_id)
        # 重启前发的一起看卡片：房间没接回来的（见 watch_store）改成"已结束"，只做一次
        if self.watch_ui and not self._watch_ready:
            self._watch_ready = True
            await self.watch_ui.end_stale()
        # 约片（每 SCHEDULE_TICK 秒看一次）和追更（每天 18:00）的后台任务，只启动一次
        if self.watch_ui and self._plan_tasks is None:
            self._plan_tasks = []
            if self.schedules is not None:
                self._plan_tasks.append(asyncio.create_task(self._schedule_loop()))
            if self.follows is not None and self.progress is not None and self.vod_search is not None:
                self._plan_tasks.append(asyncio.create_task(
                    run_follow_daily(self.follows, self.progress, self.vod_search.search, self._post_follow)))
        # 版本更新私信：每次启动最多跑一次；每人每个版本只收一次（发过的记在 notify_contacts.json）
        if self.contacts is not None and self.release is not None and self._release_task is None:
            self._release_task = asyncio.create_task(self._announce_release())

    async def _announce_release(self) -> None:
        try:
            if not self.contacts.seeded:
                await self._seed_contacts_from_reports()
            await release_notes.announce(self.contacts, self.release, self._dm_user)
        except Exception:
            log.exception("Release announcement failed")

    async def _seed_contacts_from_reports(self) -> None:
        """第一次：从私信汇报频道的历史里找出私信过 bot 的人（汇报里写着 <@id>）。"""
        if self.report_channel_id:
            people: dict[int, str] = {}
            try:
                channel = await self._channel(self.report_channel_id)
                async for msg in channel.history(limit=REPORT_SCAN_LIMIT):
                    if self.user is not None and msg.author.id == self.user.id:
                        for uid in release_notes.ids_in_text(msg.content):
                            people.setdefault(uid, "")
            except discord.HTTPException:
                log.exception("Could not read the DM report channel %s; seeding contacts from state files only",
                              self.report_channel_id)
                return       # 下次启动再试
            n = self.contacts.add_many(people.items(), "dm")
            log.info("Release contacts: %d user(s) found in the DM report channel, %d new", len(people), n)
        self.contacts.mark_seeded()

    async def _dm_user(self, user_id: int, text: str) -> bool:
        try:
            user = self.get_user(user_id) or await self.fetch_user(user_id)
            await user.send(text)
            return True
        except discord.HTTPException:       # 关了私信、不在共同的服务器里、账号没了
            log.info("Could not DM release notes to user %s", user_id)
            return False

    def _note_contact(self, user, via: str) -> None:
        if self.contacts is not None and user is not None and not getattr(user, "bot", False):
            self.contacts.add(user.id, getattr(user, "display_name", "") or "", via)

    async def _channel(self, channel_id: int):
        channel = self.get_channel(channel_id)
        if channel is None:
            channel = await self.fetch_channel(channel_id)
        return channel

    # ---------- 指令 ----------
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or self.user is None:
            return
        # 许愿子区里 @ 审核人（没 @ bot）= 请求最终审核，把开发者备注私信给审核人
        if (self.wish_plans and self._in_wish_thread(message.channel) and self.user not in message.mentions
                and self.wish_plans.requests_review(message)):
            await self.wish_plans.review_requested(message)
            return
        dm = message.guild is None      # 私信：每条消息都是指令，不用 @
        if self.user not in message.mentions and not dm:
            return
        if message.channel.id == self.wish_channel_id:
            return      # 许愿频道只走表单，不响应 @ 指令
        text = message.content
        tokens = (f"<@{self.user.id}>", f"<@!{self.user.id}>")
        explicit = dm or any(t in text for t in tokens)
        for token in tokens:
            text = text.replace(token, "")
        if self._in_wish_thread(message.channel):
            if explicit:
                await self._wish_thread(message, text)
            return
        cmd, arg = parse_command(text, explicit)
        if dm and not text.strip():
            cmd = "help"        # 私信里只发了图片、贴纸等：显示帮助，不进入配对
        if dm:
            self._note_contact(message.author, "dm")
        if dm and cmd != "ask":
            await self._report(qa_log.dm_report(message.author.id, message.author.display_name, text))
        if dm and (cmd in GUILD_ONLY or (cmd == "predictions" and arg.strip().lower() == "reset")):
            await message.reply(DM_GUILD_ONLY)
            return

        if cmd == "connect":
            await self._connect_flow(message)
        elif cmd == "status":
            await self._status(message)
        elif cmd == "disconnect":
            await self._disconnect(message)
        elif cmd == "player":
            await self._player(message, arg)
        elif cmd == "esports":
            await self._esports(message, arg)
        elif cmd == "predictions":
            await self._predictions(message, arg)
        elif cmd == "patches":
            await self._patches(message, arg)
        elif cmd == "region":
            await self._region(message, arg)
        elif cmd == "live":
            await self._live(message, arg)
        elif cmd == "analyze":
            await self._reanalyze(message)
        elif cmd == "label":
            await self._label(message)
        elif cmd == "wishes":
            await self._export_wishes(message, arg)
        elif cmd == "announce":
            await self._announce(message)
        elif cmd in ("一起看", "watch"):
            await self._watch(message, arg)
        elif cmd in ("电视", "tv"):
            await self._tv(message, arg)
        elif cmd in ("继续", "continue"):
            await self._continue(message, arg)
        elif cmd in ("约", "schedule"):
            await self._schedule(message, arg)
        elif cmd in ("追更", "follow"):
            await self._follow(message, arg)
        elif cmd in ("退订", "unsubscribe", "订阅", "subscribe"):
            await self._subscription(message, cmd in ("订阅", "subscribe"))
        elif cmd == "help":
            await message.reply(HELP_TEXT)
        else:
            await self._ask(message, arg)

    async def _esports(self, message: discord.Message, arg: str) -> None:
        feed = self.esports_feed
        if feed is None:
            await message.reply("The esports feed is not enabled on this server.")
            return
        action = arg.strip().lower()
        if action in ("here", "off"):
            perms = message.channel.permissions_for(message.author) if message.guild else None
            if perms is None or not perms.manage_channels:
                await message.reply("You need Manage Channels permission to change the esports channel.")
                return
            if action == "here" and not message.channel.permissions_for(message.guild.me).send_messages:
                await message.reply("I can't send messages in this channel — give me Send Messages permission first.")
                return
            feed.set_channel(message.channel.id if action == "here" else None)
            await message.reply("✅ OWCS schedule, reminders, results and news will be posted in this channel."
                                if action == "here" else "Esports posts are turned off.")
        elif action == "status":
            where = f"<#{feed.channel_id}>" if feed.channel_id else "not set (use `@mrmeeseeks esports here`)"
            lines = [f"Esports channel: {where}"]
            if feed.channels:
                lines.append("Region channels: " + ", ".join(f"{r} → <#{c}>" for r, c in sorted(feed.channels.items())))
            for m in feed.upcoming():
                dest = feed.channel_for(m)
                lines.append(f"• <t:{m['start']}:f> {m['team1']} vs {m['team2']} · {m['label']}"
                             + (f" → <#{dest}>" if dest else ""))
            await message.reply("\n".join(lines)[:1990])
        elif action == "preview":
            # 测试入口：立刻在当前频道发一组用真实数据生成的样例，不记账、不影响自动推送的去重
            if not self._can_manage(message):
                await message.reply("You need Manage Channels permission to preview esports posts.")
                return
            posts = feed.preview(message.channel.id)
            if not posts:
                reason = ("match data hasn't been fetched yet — try again in a minute" if feed.matches is None
                          else "no upcoming or recent official matches are routed here "
                               "(check `@mrmeeseeks esports status` and `region`)")
                await message.reply(f"No matches routed to this channel right now: {reason}.")
                return
            for text in posts:
                await message.channel.send(text, allowed_mentions=discord.AllowedMentions.none())
            # 开了竞猜时，再发一条按钮禁用的竞猜样例（画对阵图放到线程里，不卡事件循环）
            sample = await asyncio.to_thread(feed.preview_prediction, message.channel.id)
            if sample:
                text, spec, card = sample
                kwargs = {"file": discord.File(io.BytesIO(card), filename="matchup.png")} if card else {}
                await message.channel.send(text, view=build_view(spec), allowed_mentions=discord.AllowedMentions.none(),
                                           **kwargs)
        else:
            await message.reply("Usage: `@mrmeeseeks esports here`, `esports off`, `esports status` or `esports preview`.")

    # ---------- 赛区频道 ----------
    def _can_manage(self, message: discord.Message, perm: str = "manage_channels") -> bool:
        perms = message.channel.permissions_for(message.author) if message.guild else None
        return perms is not None and getattr(perms, perm, False)

    async def _region(self, message: discord.Message, arg: str) -> None:
        words = arg.split()
        if not words or words[0].lower() in ("list", "status"):
            if not self.regions.channels:
                await message.reply("No region channels yet. In the channel for a region, run `@mrmeeseeks region cn` "
                                    f"(known regions: {', '.join(KNOWN_REGIONS)}).")
                return
            lines = [f"**{r}** → <#{c}>" for r, c in sorted(self.regions.channels.items())]
            lines.append("Matches whose region has no channel, and news, go to the `esports here` channel.")
            await message.reply("\n".join(lines))
            return
        try:
            region = normalize_region(words[0])
        except RegionError as e:
            await message.reply(f"❌ {e}")
            return
        if not self._can_manage(message):
            await message.reply("You need Manage Channels permission to bind a region to a channel.")
            return
        if len(words) > 1 and words[1].lower() in ("off", "none", "remove"):
            await message.reply(f"Region **{region}** is no longer bound to a channel." if self.regions.remove(region)
                                else f"Region **{region}** had no channel.")
            return
        if not message.channel.permissions_for(message.guild.me).send_messages:
            await message.reply("I can't send messages in this channel — give me Send Messages permission first.")
            return
        self.regions.set(region, message.channel.id)
        n = sum(1 for s in self.live_watcher.store.sources.values() if s.region == region) if self.live_watcher else 0
        note = "" if region in KNOWN_REGIONS else (
            f"\n⚠️ `{region}` is not a region Liquipedia uses ({', '.join(KNOWN_REGIONS)}), "
            "so OWCS matches won't be routed here automatically; live rooms added with this region will.")
        await message.reply(f"✅ **{region}** matches and live alerts will be posted in <#{message.channel.id}>"
                            f" ({n} live room(s) registered).{note}")

    # ---------- 开播通知 ----------
    async def _live(self, message: discord.Message, arg: str) -> None:
        watcher = self.live_watcher
        if watcher is None:
            await message.reply("Live alerts are not enabled on this server.")
            return
        words = arg.split()
        sub = words[0].lower() if words else "list"
        rest = words[1:]
        try:
            if sub == "add" and len(rest) >= 2:
                if not self._can_manage(message, "manage_messages"):
                    await message.reply("You need Manage Messages permission to add live rooms.")
                    return
                region = normalize_region(rest[0])
                target = parse_bilibili_target(rest[1])
                if target is None:
                    raise LiveError(f"`{rest[1]}` is not a Bilibili live room URL or room id.")
                room_id = await watcher.client.resolve_room(target)
                status = (await watcher.client.statuses([room_id])).get(room_id)
                label = " ".join(rest[2:]).strip() or (status.uname if status else "") or f"room {room_id}"
                src = Source(platform="bilibili", room_id=room_id, region=region, label=label,
                             url=f"https://live.bilibili.com/{room_id}", added_by=str(message.author))
                replaced = src.key in watcher.store.sources
                watcher.store.add(src)
                watcher.forget(src.key)
                if status is not None:   # 当前状态作为基线，刚添加时不发通知
                    watcher.state[src.key] = status.live
                    watcher.last_statuses[room_id] = status
                where = self.regions.get(region)
                lines = [f"{'🔁 Updated' if replaced else '✅ Watching'} **{label}** (`{src.key}`) for region **{region}**."]
                if status is not None:
                    lines.append(f"Currently: {'🔴 LIVE — ' + status.title if status.live else '⚫ offline'}")
                lines.append(f"Alerts go to <#{where}>." if where else
                             f"⚠️ Region `{region}` has no channel yet: run `@mrmeeseeks region {region}` in the channel "
                             "that should receive alerts.")
                await message.reply("\n".join(lines))
            elif sub == "remove" and rest:
                if not self._can_manage(message, "manage_messages"):
                    await message.reply("You need Manage Messages permission to remove live rooms.")
                    return
                target = parse_bilibili_target(rest[0])
                if target is None:
                    raise LiveError(f"`{rest[0]}` is not a Bilibili live room URL or room id.")
                key = f"bilibili:{target}"
                src = watcher.store.remove(key)
                if src is None:   # 可能给的是短号
                    try:
                        key = f"bilibili:{await watcher.client.resolve_room(target)}"
                        src = watcher.store.remove(key)
                    except LiveError:
                        src = None
                if src is None:
                    await message.reply(f"Not watching `{rest[0]}`. See `@mrmeeseeks live list`.")
                    return
                watcher.forget(key)
                await message.reply(f"🗑️ Stopped watching **{src.label}** (`{key}`, region {src.region}).")
            elif sub == "list":
                groups = watcher.store.by_region()
                if not groups:
                    await message.reply("No live rooms registered yet.\n" + LIVE_USAGE)
                    return
                lines = []
                for region, sources in sorted(groups.items()):
                    ch = self.regions.get(region)
                    where = f"<#{ch}>" if ch else f"⚠️ no channel (`@mrmeeseeks region {region}`)"
                    lines.append(f"**{region}** → {where}")
                    for src in sources:
                        st = watcher.last_statuses.get(src.room_id)
                        lines.append(f"  {'🔴' if st and st.live else '⚫'} {src.label} · <{src.url}>")
                if watcher.last_error:
                    lines.append(f"⚠️ Last poll failed: {watcher.last_error}")
                await message.reply("\n".join(lines)[:1990])
            else:
                await message.reply(LIVE_USAGE)
        except (LiveError, RegionError) as e:
            await message.reply(f"❌ {e}")

    async def _live_notify(self, ev: LiveEvent) -> None:
        """LiveWatcher 的回调：按赛区找频道发开播消息。没绑频道的赛区只记日志。"""
        channel_id = self.regions.get(ev.source.region)
        if channel_id is None:
            log.info("Region %s has no channel; skipping %s event for %s", ev.source.region, ev.kind, ev.source.key)
            return
        await self.wait_until_ready()
        channel = await self._channel(channel_id)
        src, st = ev.source, ev.status
        if ev.kind == "live":
            embed = discord.Embed(title=f"🔴 {src.label} is live", url=st.url, description=st.title or None,
                                  color=0xFB7299, timestamp=datetime.now(timezone.utc))
            embed.set_author(name=f"{src.region.upper()} · Bilibili")
            if st.cover:
                embed.set_image(url=st.cover)
            if st.area:
                embed.set_footer(text=st.area)
            await channel.send(f"**{src.label}** just went live: {st.url}", embed=embed,
                               allowed_mentions=discord.AllowedMentions.none())
        elif self.live_notify_offline:
            await channel.send(f"⚫ **{src.label}** ({src.region.upper()}) ended the stream.",
                               allowed_mentions=discord.AllowedMentions.none())

    async def post_esports(self, channel_id: int, text: str, view: dict | None = None,
                           card: bytes | None = None) -> tuple[int, str]:
        """推送任务用的发送函数：等 bot 登录完成再发，不 ping 任何人。view 是竞猜按钮的描述（prediction_feed.view_spec），
        card 是对阵图 PNG。返回 (消息 ID, 消息链接)，竞猜消息据此登记。"""
        await self.wait_until_ready()
        channel = await self._channel(channel_id)
        kwargs: dict = {"view": build_view(view)} if view else {}
        if card:
            kwargs["file"] = discord.File(io.BytesIO(card), filename="matchup.png")
        msg = await channel.send(text, allowed_mentions=discord.AllowedMentions.none(), **kwargs)
        return msg.id, msg.jump_url

    async def edit_esports(self, channel_id: int, message_id: int, view: dict) -> None:
        """竞猜截止 / 作废时更新原消息的按钮。"""
        await self.wait_until_ready()
        channel = await self._channel(channel_id)
        await channel.get_partial_message(message_id).edit(view=build_view(view))

    async def edit_watch(self, channel_id: int, message_id: int, text: str, view: discord.ui.View | None) -> None:
        """一起看卡片的编辑函数（WatchUI.edit）；view=None 去掉按钮。"""
        await self.wait_until_ready()
        channel = await self._channel(channel_id)
        await channel.get_partial_message(message_id).edit(content=text, view=view,
                                                           allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def _tv_admin(message: discord.Message) -> bool:
        """能解绑、替换别人绑的电视：有这个频道的「管理频道」权限。"""
        try:
            return bool(message.channel.permissions_for(message.author).manage_channels)
        except Exception:
            return False

    async def _tv(self, message: discord.Message, arg: str) -> None:
        """绑定电视（watch_tvs）：在哪个频道发就绑到哪个频道。`电视 <配对码> [名字]` 绑定，`电视` 列出这个频道的，
        `电视 解绑 <名字|全部>` 解绑（绑的人或频道管理员）。"""
        tvs = self.watch_server.tv_devices if self.watch_server is not None else None
        if tvs is None:
            await message.reply("一起看功能没有启用。")
            return
        none = discord.AllowedMentions.none()
        if getattr(message, "guild", None) is None:
            await message.reply("电视要绑到服务器里的频道：到电视专属的频道里发 `@mrmeeseeks 电视 <配对码>`。",
                                allowed_mentions=none)
            return
        user, channel = message.author, message.channel
        channel_name = str(getattr(channel, "name", "") or "")
        head, _, rest = arg.strip().partition(" ")
        rest = rest.strip()
        if not head or head.lower() in ("列表", "list"):
            here = tvs.for_channel(channel.id)
            if not here:
                text = (f"这个频道还没有绑定电视。电视浏览器打开 "
                        f"{self.watch_ui.public_url if self.watch_ui else '一起看首页'}，"
                        "在这里发屏幕上的配对码：`@mrmeeseeks 电视 <配对码>`。")
            else:
                text = ("这个频道的电视：" + "、".join(f"「{d.name}」（{d.user_name or '有人'}绑的）" for d in here)
                        + "。这个频道里开的房间它们会自动进去。")
            await message.reply(text, allowed_mentions=none)
            return
        if head in ("解绑", "删除") or head.lower() in ("remove", "unpair"):
            if not rest:
                await message.reply("用法：`@mrmeeseeks 电视 解绑 <名字>`，或 `电视 解绑 全部`", allowed_mentions=none)
                return
            gone, denied = tvs.remove(channel.id, rest, user.id, self._tv_admin(message))
            parts = []
            if gone:
                parts.append("已解绑：" + "、".join(f"「{d.name}」" for d in gone))
            if denied:
                parts.append("、".join(f"「{d.name}」" for d in denied) + "不是你绑的，只有绑它的人或频道管理员能解绑。")
            if not parts:
                parts.append(f"这个频道没有叫「{rest}」的电视。发 `@mrmeeseeks 电视` 看看这里的电视叫什么。")
            await message.reply("\n".join(parts), allowed_mentions=none)
            return
        if not re.fullmatch(r"\d{4}", head):
            await message.reply("用法：`@mrmeeseeks 电视 <电视上的 4 位配对码> [名字]`，名字可以不写（就叫频道名），"
                                f"最多 {NAME_MAX} 个字。", allowed_mentions=none)
            return
        try:
            device = tvs.claim(head, channel.id, channel_name, user.id, user.display_name, rest,
                               admin=self._tv_admin(message))
        except TooManyTvs:
            await message.reply(f"这个频道已经绑了 {MAX_PER_CHANNEL} 台电视，先解绑一台再来。", allowed_mentions=none)
            return
        except NameTaken as e:
            await message.reply(f"这个频道已经有一台叫「{e.device.name}」的电视（{e.device.user_name or '别人'}绑的）。"
                                "给这台起个别的名字：`@mrmeeseeks 电视 <配对码> <名字>`。", allowed_mentions=none)
            return
        if device is None:
            await message.reply("没有这个配对码，或者已经过期了。看看电视上现在显示的是哪 4 位数。", allowed_mentions=none)
            return
        await message.reply(f"✅ 绑定好了：「{device.name}」。以后在这个频道里开的一起看房间，这台电视会自动进去。",
                            allowed_mentions=none)

    async def _watch(self, message: discord.Message, arg: str) -> None:
        ui, sources = self.watch_ui, self.watch_sources
        if ui is None or sources is None:
            await message.reply("一起看功能没有启用。")
            return
        if arg.strip().lower() in WATCH_HELP_ARGS:
            await message.reply(WATCH_HELP_TEXT, allowed_mentions=discord.AllowedMentions.none())
            return
        service = self._watch_service()
        if find_link(arg) is None:
            channels: list[Channel] = []
            m = service.match_tv(arg)
            if m is not None:
                if m.exact is not None:          # 台名精确匹配：直接开电视房间
                    await self._open_tv(message, m.exact)
                    return
                channels = m.partial
            await self._watch_search(message, arg, channels)
            return
        try:
            room = await service.create_link(arg, self._creator(message))
        except ServiceError as e:            # 视频放不了 / B 站房间已满
            await message.reply(e.message)
            return
        delivered = await self._send_host_link(room, message.author)
        try:
            card = await message.reply(card_text(room, ui.rooms.clock()), view=build_watch_view(room, ui.public_url),
                                       allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("Could not post the watch card in channel %s", message.channel.id)
            ui.rooms.close(room.room_id, "could not post the card")   # 没有卡片就没人进得来，直接关掉，别占着 B 站名额
            return
        room.message_id = card.id
        ui.cards.add(message.channel.id, card.id)
        self._note_contact(message.author, "watch")
        if not delivered:
            try:
                await message.reply(HOST_LINK_FAILED, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                log.exception("Could not post the host-link notice in channel %s", message.channel.id)

    async def _subscription(self, message: discord.Message, on: bool) -> None:
        if self.contacts is None:
            await message.reply("更新通知没有启用。")
            return
        if on:
            self._note_contact(message.author, "subscribe")
            self.contacts.opt_in(message.author.id)
            await message.reply(SUBSCRIBED)
        else:
            self.contacts.opt_out(message.author.id)
            await message.reply(UNSUBSCRIBED)

    async def _continue(self, message: discord.Message, arg: str) -> None:
        """接着这个频道上次看的剧：先回「正在找…」，开好房间后发卡片，再把那条改成结果。"""
        ui = self.watch_ui
        if ui is None:
            await message.reply("一起看功能没有启用。")
            return
        none = discord.AllowedMentions.none()
        try:
            status = await message.reply(CONTINUE_PREPARING, allowed_mentions=none)
        except discord.HTTPException:
            log.exception("Could not reply in channel %s", message.channel.id)
            return

        async def set_status(text: str) -> None:
            try:
                await ui.edit(message.channel.id, status.id, text, None)
            except Exception:
                log.exception("Could not edit message %s", status.id)
        try:
            room, p = await self._watch_service().continue_vod(self._creator(message), arg.strip())
        except ServiceError as e:
            await set_status(e.message)
            return
        except Exception:
            log.exception("Could not continue watching in channel %s", message.channel.id)
            await set_status("出错了，请稍后再试")
            return
        delivered = await self._send_host_link(room, message.author)
        try:
            card = await message.reply(card_text(room, ui.rooms.clock()), view=build_watch_view(room, ui.public_url),
                                       allowed_mentions=none)
        except discord.HTTPException:
            log.exception("Could not post the watch card in channel %s", message.channel.id)
            ui.rooms.close(room.room_id, "could not post the card")
            await set_status("出错了，请稍后再试")
            return
        room.message_id = card.id
        ui.cards.add(message.channel.id, card.id)
        self._note_contact(message.author, "watch")
        await set_status(f"接着看：{room.video.title}（{fmt_position(room.playback.position)}）"
                         + ("" if delivered else f"\n{HOST_LINK_FAILED}"))

    def _watch_service(self) -> WatchService:
        """main() 构造好交进来；没有（测试里直接设各项）就按当前的各项建一个。"""
        if self.watch_service is None:
            ui = self.watch_ui
            self.watch_service = WatchService(ui.rooms, self.watch_server, self.watch_sources, self.vod_search,
                                              self.tv_table, self.progress, getattr(ui, "requests", None))
        return self.watch_service

    @staticmethod
    def _creator(message: discord.Message) -> Creator:
        return Creator(message.channel.id, message.author.id, message.author.display_name)

    async def _send_host_link(self, room, user: discord.abc.User, interaction: discord.Interaction | None = None) -> bool:
        """把房主链接单独发给发起人：有交互就 ephemeral 回复，否则（或失败时）私信。发不出去返回 False。"""
        text = host_link_text(self.watch_ui.public_url, room)
        if interaction is not None:
            try:
                await interaction.followup.send(text, ephemeral=True)
                return True
            except discord.HTTPException:
                log.info("Ephemeral host link failed for room %s, trying a DM", room.room_id)
        try:
            await user.send(text)
            return True
        except discord.HTTPException:      # 私信关了（Forbidden）等
            log.info("Could not DM the host link for room %s to user %s", room.room_id, user.id)
            return False

    async def _watch_search(self, message: discord.Message, arg: str, channels: Sequence[Channel] = (),
                            schedule_at: float | None = None) -> None:
        """按片名搜影视；channels 是部分匹配的电视台，和影视结果放在同一个选单里（台在前）。
        schedule_at 有值是约片：选中的不开房，约在那个时刻（见 _create_schedule）。"""
        ui, service = self.watch_ui, self._watch_service()
        channels = list(channels)
        if not service.search_enabled and not channels:
            await message.reply("按片名搜索没有启用，请贴 B 站或 YouTube 链接")
            return
        if not 1 <= len(arg) <= 50:
            await message.reply(WATCH_USAGE)
            return
        try:
            result = await service.search(arg, message.channel.id, channels)
        except ServiceError as e:            # 资源站查不了（又没有台）
            await message.reply(e.message)
            return
        shows = result.shows
        if not shows and not result.channels:
            await message.reply(f"没找到「{arg}」", view=build_want_view(arg),
                                allowed_mentions=discord.AllowedMentions.none())
            return
        p = PendingSearch(result.token, message.author.id, arg, shows, message.channel.id, None,
                          message, ui.clock(), channels=result.channels, schedule_at=schedule_at)
        header = search_header(arg, message.author.mention)
        if schedule_at is not None:
            header = f"📅 约 {when_text(schedule_at, time.time())}（悉尼时间）看哪一部？\n" + header
        try:
            sent = await message.reply(header,
                                       view=build_pick_view(p, self.progress),
                                       embeds=build_pick_embeds(shows),
                                       allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("Could not post the search results in channel %s", message.channel.id)
            return
        p.message_id = sent.id
        ui.add_search(p)

    async def _create_vod_room(self, p: PendingSearch, index: int) -> None:
        ui = self.watch_ui
        show = p.shows[index]
        try:
            room = await self._watch_service().create_vod(
                show, Creator(p.channel_id, p.requester_id, p.origin_message.author.display_name))
        except ServiceError as e:
            await self._edit_search(p, e.message)   # 带上每条线路不能播的原因
            return
        except Exception:
            log.exception("Could not prepare a vod room for %r", show.title)
            await self._edit_search(p, "出错了，请稍后再试")
            return
        delivered = await self._send_host_link(room, p.origin_message.author, p.interaction)
        try:
            card = await p.origin_message.reply(card_text(room, ui.rooms.clock()),
                                                view=build_watch_view(room, ui.public_url),
                                                allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("Could not post the watch card in channel %s", p.channel_id)
            ui.rooms.close(room.room_id, "could not post the card")
            await self._edit_search(p, "出错了，请稍后再试")
            return
        room.message_id = card.id
        ui.cards.add(p.channel_id, card.id)
        self._note_contact(p.origin_message.author, "watch")
        await self._edit_search(p, f"已选择：{show.title}" + ("" if delivered else f"\n{HOST_LINK_FAILED}"))

    async def _open_tv(self, message: discord.Message, channel: Channel) -> None:
        """台名精确匹配：先回一条「正在准备…」，探到能播的源再建房发卡片，最后把那条改成结果。"""
        try:
            self._watch_service().check_tv()     # 名额已满就别让人等探测
        except ServiceError as e:
            await message.reply(e.message, allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            status = await message.reply(PICK_PREPARING, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("Could not reply in channel %s", message.channel.id)
            return

        async def set_status(text: str) -> None:
            try:
                await self.watch_ui.edit(message.channel.id, status.id, text, None)
            except Exception:
                log.exception("Could not edit message %s", status.id)
        await self._start_tv(message, channel, set_status)

    async def _create_tv_room(self, p: PendingSearch, channel: Channel) -> None:
        """搜索选单里选了台：和 _open_tv 一样，只是结果写回搜索消息。"""
        async def set_status(text: str) -> None:
            await self._edit_search(p, text)
        await self._start_tv(p.origin_message, channel, set_status, p.interaction)

    async def _start_tv(self, origin: discord.Message, channel: Channel,
                        set_status: Callable[[str], Awaitable[None]],
                        interaction: discord.Interaction | None = None) -> None:
        ui = self.watch_ui
        try:
            # 探测前先查名额；create 里还会再查一次（防并发）
            room = await self._watch_service().create_tv(channel, self._creator(origin))
        except ServiceError as e:            # 没有能播的源 / 直播房间已满
            await set_status(e.message)
            return
        except Exception:
            log.exception("Could not prepare a tv room for %r", channel.name)
            await set_status("出错了，请稍后再试")
            return
        delivered = await self._send_host_link(room, origin.author, interaction)
        try:
            card = await origin.reply(card_text(room, ui.rooms.clock()), view=build_watch_view(room, ui.public_url),
                                      allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("Could not post the watch card in channel %s", origin.channel.id)
            ui.rooms.close(room.room_id, "could not post the card")   # 没有卡片就没人进得来，直接关掉，别占着直播名额
            await set_status("出错了，请稍后再试")
            return
        room.message_id = card.id
        ui.cards.add(origin.channel.id, card.id)
        self._note_contact(origin.author, "watch")
        await set_status(f"已选择：📺 {channel.name}" + ("" if delivered else f"\n{HOST_LINK_FAILED}"))

    # ---------------- 约片 ----------------
    def schedule_text(self, s, now: float, footer: str | None = None) -> str:
        people = " ".join(f"<@{u}>" for u in s.attendees) or "还没有人"
        title = discord.utils.escape_markdown(s.show.title)
        name = discord.utils.escape_markdown(s.creator_name)
        foot = footer if footer is not None else ("开始前 5 分钟 @ 点了「我要来」的人，到点自动开房；"
                                                  "绑定的电视会自己进房间。")
        return (f"📅 **{name}** 约大家 **{when_text(s.at, now)}**（悉尼时间）一起看 **{title}**\n"
                f"要来的（{len(s.attendees)}）：{people}\n{foot}")

    async def _schedule(self, message: discord.Message, arg: str) -> None:
        if self.schedules is None or self.watch_ui is None or not self._watch_service().search_enabled:
            await message.reply(SCHEDULE_OFF)
            return
        arg = arg.strip()
        none = discord.AllowedMentions.none()
        if not arg:
            items = self.schedules.in_channel(message.channel.id)
            if not items:
                await message.reply("这里还没有约定。\n" + SCHEDULE_USAGE, allowed_mentions=none)
                return
            now = time.time()
            lines = [f"• **{when_text(s.at, now)}** {discord.utils.escape_markdown(s.show.title)}"
                     f"（{discord.utils.escape_markdown(s.creator_name)} 约的，{len(s.attendees)} 人要来）" for s in items]
            await message.reply("这里的约定（悉尼时间）：\n" + "\n".join(lines), allowed_mentions=none)
            return
        if arg.lower() in WATCH_HELP_ARGS:
            await message.reply(SCHEDULE_USAGE, allowed_mentions=none)
            return
        try:
            when = parse_when(arg, time.time())
        except WhenError as e:
            await message.reply(f"{e}。\n{SCHEDULE_USAGE}", allowed_mentions=none)
            return
        if when is None or not when.rest:
            await message.reply(SCHEDULE_USAGE, allowed_mentions=none)
            return
        if len(self.schedules.in_channel(message.channel.id)) >= SCHEDULE_MAX:
            await message.reply(f"这里已经有 {SCHEDULE_MAX} 个约定了，先取消一些再约。", allowed_mentions=none)
            return
        await self._watch_search(message, when.rest, schedule_at=when.at)

    async def _create_schedule(self, p: PendingSearch, index: int) -> None:
        """约片的选单选中了一部：记下约定，把选单消息改成约定消息（带「我要来」「取消约定」）。"""
        show = p.shows[index]
        now = time.time()
        if p.schedule_at is None or p.schedule_at <= now:
            await self._edit_search(p, "约的时间已经过了，重新约一次吧")
            return
        try:
            s = self.schedules.add(p.channel_id, p.requester_id, p.origin_message.author.display_name, show,
                                   p.schedule_at)
        except ScheduleFull:
            await self._edit_search(p, f"这里已经有 {SCHEDULE_MAX} 个约定了，先取消一些再约。")
            return
        if p.message_id is not None:
            self.schedules.set_message(s.sched_id, p.message_id)
        self._note_contact(p.origin_message.author, "watch")
        embeds = build_pick_embeds([show], 1)
        try:
            channel = await self._channel(p.channel_id)
            await channel.get_partial_message(p.message_id).edit(
                content=self.schedule_text(s, now), embeds=embeds, view=build_schedule_view(s.sched_id),
                allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.exception("Could not post the schedule message in channel %s", p.channel_id)

    async def on_schedule(self, interaction: discord.Interaction, action: str, sched_id: str) -> None:
        s = self.schedules.get(sched_id) if self.schedules is not None else None
        if s is None:
            await interaction.response.send_message("这个约定已经开始或者取消了", ephemeral=True)
            return
        now = time.time()
        if action == "cancel":
            if interaction.user.id != s.creator_id:
                await interaction.response.send_message("只有发起人能取消约定", ephemeral=True)
                return
            self.schedules.remove(sched_id)
            await interaction.response.edit_message(content=self.schedule_text(s, now, "❌ 已取消"), view=None,
                                                    allowed_mentions=discord.AllowedMentions.none())
            return
        joined = self.schedules.toggle(sched_id, interaction.user.id)
        await interaction.response.edit_message(content=self.schedule_text(s, now), view=build_schedule_view(sched_id),
                                                allowed_mentions=discord.AllowedMentions.none())
        self._note_contact(interaction.user, "watch")
        try:
            await interaction.followup.send("好，开始前 5 分钟会 @ 你" if joined else "已取消报名", ephemeral=True)
        except discord.HTTPException:
            pass

    async def _schedule_loop(self) -> None:
        await self.wait_until_ready()
        while True:
            try:
                await self._schedule_tick(time.time())
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Schedule tick failed")
            await asyncio.sleep(SCHEDULE_TICK)

    async def _schedule_tick(self, now: float) -> None:
        for s in self.schedules.to_remind(now):
            self.schedules.mark_reminded(s.sched_id)
            people = " ".join(f"<@{u}>" for u in s.attendees)
            await self._plan_send(s.channel_id, f"⏰ 5 分钟后一起看 **{discord.utils.escape_markdown(s.show.title)}**"
                                  + (f"：{people}" if people else ""), s.message_id, mention=True)
        for s in self.schedules.due(now):
            self.schedules.remove(s.sched_id)
            if now - s.at > LATE_LIMIT:
                await self._plan_edit(s, self.schedule_text(s, now, "⌛ 错过了（到点时 bot 不在线），重新约一次吧"))
                continue
            task = asyncio.create_task(self._open_schedule(s))
            self._plan_tasks = (self._plan_tasks or []) + [task]
            task.add_done_callback(lambda t: self._plan_tasks.remove(t) if t in self._plan_tasks else None)

    async def _plan_send(self, channel_id: int, text: str, reply_to: int | None = None, mention: bool = False,
                         view: discord.ui.View | None = None):
        try:
            channel = await self._channel(channel_id)
            ref = (discord.MessageReference(message_id=reply_to, channel_id=channel_id, fail_if_not_exists=False)
                   if reply_to else None)
            kw = {"view": view} if view is not None else {}
            return await channel.send(text, reference=ref, **kw, allowed_mentions=(
                discord.AllowedMentions(users=True, roles=False, everyone=False) if mention
                else discord.AllowedMentions.none()))
        except discord.HTTPException:
            log.exception("Could not post in channel %s", channel_id)
            return None

    async def _plan_edit(self, s, text: str) -> None:
        if s.message_id is None:
            return
        try:
            await self.edit_watch(s.channel_id, s.message_id, text, None)
        except discord.HTTPException:
            log.exception("Could not edit schedule message %s", s.message_id)

    async def _open_schedule(self, s) -> None:
        """到点：以发起人的名义开房（电视跟着发起人进来），发卡片、@ 要来的人，房主链接私信给发起人。"""
        ui = self.watch_ui
        title = discord.utils.escape_markdown(s.show.title)
        try:
            room = await self._watch_service().open_show(s.show, Creator(s.channel_id, s.creator_id, s.creator_name))
        except ServiceError as e:
            await self._plan_edit(s, self.schedule_text(s, time.time(), f"开房失败：{e.message}"))
            await self._plan_send(s.channel_id, f"约好的 **{title}** 没开成：{e.message}", s.message_id)
            return
        except Exception:
            log.exception("Could not open the scheduled room for %r", s.show.title)
            await self._plan_send(s.channel_id, f"约好的 **{title}** 没开成，出错了", s.message_id)
            return
        delivered = False
        try:
            user = self.get_user(s.creator_id) or await self.fetch_user(s.creator_id)
            delivered = await self._send_host_link(room, user)
        except discord.HTTPException:
            log.info("Could not find user %s for the scheduled room's host link", s.creator_id)
        card = await self._plan_send(s.channel_id, card_text(room, ui.rooms.clock()), s.message_id,
                                     view=build_watch_view(room, ui.public_url))
        if card is None:
            ui.rooms.close(room.room_id, "could not post the card")
            return
        room.message_id = card.id
        ui.cards.add(s.channel_id, card.id)
        people = " ".join(f"<@{u}>" for u in s.attendees)
        await self._plan_send(s.channel_id, f"🎬 开始了，一起看 **{title}**" + (f"：{people}" if people else "")
                              + ("" if delivered else f"\n{HOST_LINK_FAILED}"), card.id, mention=True)
        await self._plan_edit(s, self.schedule_text(s, time.time(), "🎬 已开房，见下面的房间卡片"))

    # ---------------- 追更 ----------------
    async def _follow(self, message: discord.Message, arg: str) -> None:
        if self.follows is None or self.progress is None or self.vod_search is None:
            await message.reply(FOLLOW_OFF)
            return
        none = discord.AllowedMentions.none()
        parts = arg.strip().split(maxsplit=1)
        titles = followed_in(self.progress, message.channel.id, time.time())
        if parts and parts[0].lower() in ("关", "off", "开", "on"):
            if len(parts) < 2:
                await message.reply(FOLLOW_USAGE, allowed_mentions=none)
                return
            on = parts[0].lower() in ("开", "on")
            hit = self.follows.set_muted(message.channel.id, titles, parts[1], muted=not on)
            if not hit:
                await message.reply(f"这里近 30 天没有一起看过片名里带「{parts[1]}」的剧。", allowed_mentions=none)
                return
            names = "、".join(f"**{discord.utils.escape_markdown(t)}**" for t in hit)
            await message.reply(f"好，{names} " + ("出新集时会在这里提醒。" if on else "不再提醒了。"),
                                allowed_mentions=none)
            return
        if parts and parts[0].lower() not in WATCH_HELP_ARGS:
            await message.reply(FOLLOW_USAGE, allowed_mentions=none)
            return
        if not titles:
            await message.reply("这里近 30 天还没有一起看过剧。一起看过的剧出了新集，每天 18:00（悉尼时间）会在这里提醒。",
                                allowed_mentions=none)
            return
        lines = []
        for key, t in titles.items():
            f = self.follows.get(message.channel.id, key)
            lines.append(f"• {discord.utils.escape_markdown(t)}" + ("（已关）" if f is not None and f.muted else ""))
        await message.reply("这里追着的剧（近 30 天一起看过的，每天 18:00 悉尼时间查一次新集）：\n" + "\n".join(lines)
                            + "\n" + FOLLOW_USAGE, allowed_mentions=none)

    async def _post_follow(self, f, show, old: int, new: int) -> bool:
        text = f"🆕 **{discord.utils.escape_markdown(show.title)}** 更新了：{new_names(show, old, new)}"
        await self.wait_until_ready()
        return await self._plan_send(f.channel_id, text, view=build_follow_view(f.token)) is not None

    async def on_follow(self, interaction: discord.Interaction, token: str) -> None:
        f = self.follows.by_token(token) if self.follows is not None else None
        ui = self.watch_ui
        if f is None or f.show is None or ui is None:
            await interaction.response.send_message(FOLLOW_GONE, ephemeral=True)
            return
        open_room = next((r for r in ui.rooms.active() if r.channel_id == f.channel_id and r.video.vod is not None
                          and r.video.vod.show.key == f.show.key), None)
        if open_room is not None:
            await interaction.response.send_message(
                f"这一部已经有房间了：{ui.public_url}/r/{open_room.room_id}", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        user = interaction.user
        try:
            room = await self._watch_service().create_vod(
                f.show, Creator(f.channel_id, user.id, user.display_name), f.line, f.episode)
        except ServiceError as e:
            await interaction.followup.send(e.message, ephemeral=True)
            return
        except Exception:
            log.exception("Could not open a room from a follow update for %r", f.show.title)
            await interaction.followup.send("出错了，请稍后再试", ephemeral=True)
            return
        delivered = await self._send_host_link(room, user, interaction)
        card = await self._plan_send(f.channel_id, card_text(room, ui.rooms.clock()),
                                     getattr(interaction.message, "id", None), view=build_watch_view(room, ui.public_url))
        if card is None:
            ui.rooms.close(room.room_id, "could not post the card")
            return
        room.message_id = card.id
        ui.cards.add(f.channel_id, card.id)
        self._note_contact(user, "watch")
        if not delivered:
            await self._plan_send(f.channel_id, HOST_LINK_FAILED, card.id)

    async def _edit_search(self, p: PendingSearch, text: str) -> None:
        """改搜索结果消息（去掉选单），尽力而为：失败只记日志。"""
        try:
            await self.watch_ui.edit(p.channel_id, p.message_id, text, None)
        except Exception:
            log.exception("Could not edit search message %s", p.message_id)

    async def _predictions(self, message: discord.Message, arg: str) -> None:
        store = self.predictions
        if store is None:
            await message.reply("Predictions are not enabled on this server.")
            return
        now = time.time()
        if arg.strip().lower() == "reset":
            perms = message.channel.permissions_for(message.author) if message.guild else None
            if perms is None or not perms.manage_guild:
                await message.reply("You need Manage Server permission to start a new prediction season.")
                return
            store.new_season(now)
            await message.reply("🏁 A new prediction season has started. The weekly leaderboard is unaffected.")
            return
        week = week_start(datetime.now(timezone.utc)).timestamp()
        weekly = store.leaderboard(week, now + 1)
        season = store.leaderboard(store.season_start(), now + 1)
        lines = pr.format_board("🏆 **This week**", weekly) + [""] + pr.format_board("🏅 **Season**", season)
        mine = next((i for i, r in enumerate(season, 1) if r["user_id"] == message.author.id), None)
        if mine:
            r = season[mine - 1]
            lines.append(f"You: #{mine} — {r['points']:g} pts ({r['correct']}/{r['played']})")
        await message.reply("\n".join(lines)[:1990], allowed_mentions=discord.AllowedMentions.none())

    post_patches = post_esports      # 补丁推送用同一个发送函数

    async def _patches(self, message: discord.Message, arg: str) -> None:
        feed = self.patch_feed
        if feed is None:
            await message.reply("The patch notes feed is not enabled on this server.")
            return
        action = arg.strip().lower()
        if action in ("here", "off"):
            perms = message.channel.permissions_for(message.author) if message.guild else None
            if perms is None or not perms.manage_channels:
                await message.reply("You need Manage Channels permission to change the patch notes channel.")
                return
            if action == "off":
                feed.set_channel(None)
                await message.reply("Patch notes posts are turned off.")
                return
            if not message.channel.permissions_for(message.guild.me).send_messages:
                await message.reply("I can't send messages in this channel — give me Send Messages permission first.")
                return
            moved = feed.channel_id != message.channel.id
            feed.set_channel(message.channel.id)
            if not moved:
                await message.reply("✅ Patch notes are already posted in this channel.")
                return
            await message.reply("✅ New official Overwatch patch notes will be summarized in this channel. "
                                "Here's the latest one:")
            try:
                async with message.channel.typing():
                    latest = await feed.post_latest(message.channel.id, self.post_patches)
            except Exception:
                log.exception("Could not post the latest patch to %s", message.channel.id)
                latest = None
            if latest is None:
                await message.reply("I couldn't load the official patch notes right now; "
                                    "new patches will still be posted here.")
        elif action == "status":
            where = f"<#{feed.channel_id}>" if feed.channel_id else "not set (use `@mrmeeseeks patches here`)"
            lines = [f"Patch notes channel: {where}"]
            if feed.patches:
                latest = feed.patches[0]
                lines.append(f"Latest official patch: [{latest['title']}](<{latest['url']}>)")
            if feed.state.get("checked_at"):
                lines.append(f"Last checked: {feed.state['checked_at'].replace('T', ' ')} UTC")
            await message.reply("\n".join(lines))
        else:
            await message.reply("Usage: `@mrmeeseeks patches here`, `patches off` or `patches status`.")

    # ---------- 功能许愿 ----------
    def _in_wish_thread(self, channel) -> bool:
        # 只有子区有 parent_id
        return self.wish_channel_id is not None and getattr(channel, "parent_id", None) == self.wish_channel_id

    async def _wish_thread(self, message: discord.Message, text: str) -> None:
        if self.wish_plans is None:
            await message.reply("Drafting plans needs ANTHROPIC_API_KEY to be set.")
            return
        request = text.strip()
        await self.wish_plans.handle(message, "" if request.lower() == "plan" else request)

    async def _export_wishes(self, message: discord.Message, arg: str) -> None:
        if self.wish_desk is None:
            await message.reply("The wish channel isn't set up (WISH_CHANNEL_ID).")
            return
        perms = getattr(message.author, "guild_permissions", None)
        reviewer = self.wish_plans.reviewer_id if self.wish_plans else None
        if not (perms and perms.manage_guild) and message.author.id != reviewer:
            await message.reply("Only admins (Manage Server) can export wishes.")
            return
        game, days = parse_export_args(arg)
        records = select_wishes(self.wish_desk.log.all(), game, days)
        if not records:
            await message.reply("No wishes match.")
            return
        votes: dict[int, int | None] = {}
        async with message.channel.typing():
            channel = await self._channel(self.wish_channel_id)
            for r in records:
                try:
                    votes[r["id"]] = vote_count(await channel.fetch_message(r["id"]))
                except discord.NotFound:
                    votes[r["id"]] = None     # 卡片被删了，存档还在
        name = f"wishes-{time.strftime('%Y%m%d')}.csv"
        try:
            await message.author.send(f"{len(records)} wish(es), most votes first.",
                                      file=discord.File(io.BytesIO(export_csv(records, votes)), name))
        except discord.Forbidden:
            await message.reply("I can't DM you. Allow DMs from server members and try again.")
            return
        await message.reply(f"📬 Sent you {len(records)} wish(es) as a CSV by DM.")

    async def _announce(self, message: discord.Message) -> None:
        if self.announce_desk is None:
            await message.reply("Announcements need ANTHROPIC_API_KEY to be set (for the translations).")
            return
        if not self._can_manage(message, "manage_guild"):
            await message.reply("Only members with **Manage Server** can post announcements.")
            return
        await message.reply("Press the button to write your announcement. I'll translate it and show you a "
                            "preview before anything is posted in this channel.",
                            view=StartView(self.announce_desk, message.author.id))

    async def _ask(self, message: discord.Message, question: str) -> None:
        outcome, reply = await self._answer(message, question)
        await message.reply(reply)
        if self.qa_log is not None:
            self.qa_log.record(user_id=message.author.id, user_name=message.author.display_name,
                               guild_id=message.guild.id if message.guild else None, channel_id=message.channel.id,
                               message_id=message.id, question=question, outcome=outcome, answer=reply)
        if message.guild is None:       # 频道里的问答只记录，不汇报
            await self._report(qa_log.qa_report(message.author.id, message.author.display_name,
                                                question, outcome, reply))

    async def _answer(self, message: discord.Message, question: str) -> tuple[str, str]:
        """(结果, 回复文本)；结果是 qa_log 里的 ANSWERED / COOLDOWN 等。"""
        if self.hero_qa is None:
            return qa_log.NO_API_KEY, "Hero Q&A needs ANTHROPIC_API_KEY to be set."
        if self.store is None or not self.store.ready:
            return qa_log.NOT_READY, "Hero data is not ready yet, try again in a minute."
        if not self.ask_cooldown.allow(message.author.id):
            return qa_log.COOLDOWN, f"Please wait {ASK_COOLDOWN_SECONDS} seconds between questions."
        try:
            async with message.channel.typing():
                answer = await self.hero_qa.answer(question)
        except Exception:
            log.exception("Hero Q&A failed for %r", question)
            return qa_log.ERROR, "Sorry, I couldn't answer that right now. Please try again later."
        return qa_log.ANSWERED, answer[:1990] or "I couldn't come up with an answer."

    async def _report(self, text: str) -> None:
        """发到私信汇报频道，尽力而为：没设置或发不出去只记日志。"""
        if self.report_channel_id is None:
            return
        try:
            channel = await self._channel(self.report_channel_id)
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            log.exception("Could not post a DM report to channel %s", self.report_channel_id)

    async def _player(self, message: discord.Message, arg: str) -> None:
        tag = overfast.normalize_battletag(arg)
        if tag is None:
            await message.reply("Usage: `@mrmeeseeks player Name#1234` (BattleTags are case-sensitive).")
            return
        async with message.channel.typing():
            try:
                summary, stats = await self.overfast.player(tag)
            except overfast.PlayerNotFound:
                log.info("OverFast: player not found: %s", tag)
                # 暴雪对私密生涯也返回 404，OverFast 无法区分"不存在"和"私密"
                await message.reply(
                    f"Player `{tag.replace('-', '#')}` not found. Either:\n"
                    "- the BattleTag is misspelled (it's case-sensitive, e.g. `Name#1234`), or\n"
                    "- the career profile is private: in Overwatch go to Options → Social → "
                    "Career Profile Visibility → Public, then try again in ~10 minutes.")
                return
            except overfast.OverFastUnavailable as e:
                log.warning("OverFast lookup failed for %s: %s", tag, e)
                await message.reply("OverFast is unavailable right now (rate-limited or down). Try again in a minute.")
                return
        await message.reply(overfast.format_player(tag, summary, stats))

    async def _reanalyze(self, message: discord.Message) -> None:
        state = self.situations.get(message.channel.id)
        if state is None or state.last_facts is None:
            await message.reply("Nothing to analyze yet. Hold Tab in game first.")
            return
        if self.analyzer is None:
            await message.reply("ANTHROPIC_API_KEY is not set, so I can't give advice.")
            return
        async with message.channel.typing():
            advice = await self.analyzer.advise(state.last_facts)
        reply = await message.reply(f"{format_facts(state.last_facts)}\n\n{advice}"[:1990])
        state.remember_advice(state.last_facts, reply.jump_url)

    async def _label(self, message: discord.Message) -> None:
        items = self.labels.pending(LABEL_BATCH)
        if not items:
            await message.reply("Nothing to label. 🎉")
            return
        total = len(self.labels.pending())
        await message.reply(f"{total} portrait(s) waiting to be labeled; here are {len(items)}.")
        owners = self._owners(message.channel.id) | {message.author.id}
        await send_prompts(message.channel, self.labels, self.roster, self.hero_name, items, owners)

    async def _connect_flow(self, message: discord.Message) -> None:
        clients = self.registry.available()
        if not clients:
            await message.reply("No clients available. Run the client script on your PC first.")
            return
        view = ClientSelectView(self, message.author.id, clients)
        view.message = await message.reply(
            f"{len(clients)} client(s) online. Choose the one to connect:", view=view)

    async def _status(self, message: discord.Message) -> None:
        if not self.registry.clients:
            await message.reply("No clients online.")
            return
        now = time.time()
        lines = []
        for c in sorted(self.registry.clients.values(), key=lambda c: c.connected_at):
            where = f"paired to <#{c.channel_id}> ({c.user_name})" if c.paired else "not paired"
            lines.append(f"`{c.client_id}` {c.hostname} · online for {_age(now - c.connected_at)} · {where}")
        await message.reply("\n".join(lines))

    async def _disconnect(self, message: discord.Message) -> None:
        clients = self.registry.in_channel(message.channel.id)
        if not clients:
            await message.reply("No client is paired to this channel.")
            return
        for c in clients:
            self.registry.unpair(c.client_id)
            try:
                await c.send(type="unpaired", reason=f"{message.author} disconnected it from Discord")
            except Exception:
                pass
        await message.reply("Disconnected: " + ", ".join(f"`{c.client_id}`" for c in clients))

    # ---------- WebSocket 事件（ws_server.Events） ----------
    async def client_paired(self, client: ClientConn) -> None:
        channel = await self._channel(client.channel_id)
        await channel.send(f"✅ Client **{client.client_id}** ({client.hostname}) connected. "
                           f"Hold Tab in game and release it, and I'll start analyzing.")

    async def pair_failed(self, client: ClientConn, channel_id: int, reason: str) -> None:
        channel = await self._channel(channel_id)
        await channel.send(f"❌ Pairing failed for client **{client.client_id}**: {reason}")

    async def client_disconnected(self, client: ClientConn) -> None:
        if client.paired:
            channel = await self._channel(client.channel_id)
            await channel.send(f"⚠️ Client **{client.client_id}** disconnected.")

    async def snapshot_received(self, client: ClientConn, scoreboard: bytes, hud: bytes) -> str:
        channel = await self._channel(client.channel_id)
        rec = await asyncio.to_thread(self.recognizer.recognize, scoreboard, hud)
        log.info("Recognized %s in %.2fs: table=%s map=%s side=%s stage=%s unknown=%d", client.client_id,
                 rec.elapsed, rec.table_found, rec.map and rec.map.en, rec.side, rec.stage, len(rec.unknowns))
        if not rec.table_found:
            await channel.send("👀 Couldn't see the scoreboard in that screenshot. "
                               "Hold Tab a little longer (about a second) and try again.")
            return "Couldn't see the scoreboard; hold Tab a bit longer"

        state = self.situations[client.channel_id]
        facts = state.update(to_facts(rec, self.hero_name))
        to_prompt = []
        for slot in rec.unknowns:
            pid, prompt = self.labels.add(slot.crop, {"team": slot.team, "row": slot.row, "player": slot.player,
                                                      "score": round(slot.score, 2), "at": time.time()})
            if prompt:
                to_prompt.append(pid)

        if state.should_skip(facts):
            await channel.send(f"⏸️ No change ({format_facts(facts).splitlines()[0]}, same heroes) — "
                               f"previous advice still applies: {state.advice_url}")
            return "No change; previous advice still applies"

        files = [discord.File(io.BytesIO(scoreboard), "scoreboard.jpg"),
                 discord.File(io.BytesIO(hud), "hud.jpg")]
        msg = await channel.send(f"🔍 {format_facts(facts)}", files=files)
        summary = "Recognized (advice disabled: ANTHROPIC_API_KEY not set)"
        if self.analyzer is not None:
            advice = await self.analyzer.advise(facts)
            reply = await msg.reply(advice[:1990])
            state.remember_advice(facts, reply.jump_url)
            summary = advice.splitlines()[0] if advice else ""

        prompts = [p for p in (self.labels.get(pid) for pid in to_prompt[:AUTO_PROMPTS]) if p]
        if prompts:
            await send_prompts(channel, self.labels, self.roster, self.hero_name, prompts,
                               self._owners(client.channel_id))
        return summary


def seed_contacts(contacts: ContactStore, state_dir: Path, requests=None, tvs=None, rooms=None) -> None:
    """从已有记录里补版本更新私信的收件人（只加新的，已有的不动）。"""
    watch: dict[int, str] = {}
    if requests is not None:
        for r in requests.all():
            if isinstance(r.user_id, int):
                watch.setdefault(r.user_id, r.user_name)
    if tvs is not None:
        for d in tvs.all():
            watch.setdefault(d.user_id, d.user_name)
    if rooms is not None:
        for r in rooms.active():
            if r.creator_id and not r.app_user:
                watch.setdefault(r.creator_id, r.creator_name)
    dm: dict[int, str] = {}
    try:
        with open(state_dir / "qa_log.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("where") == "dm" and isinstance(e.get("user_id"), int):
                    dm.setdefault(e["user_id"], str(e.get("user_name", "")))
    except OSError:
        pass
    n = contacts.add_many(watch.items(), "watch") + contacts.add_many(dm.items(), "dm")
    if n:
        log.info("Release contacts: %d new user(s) from saved watch / DM records", n)


async def main() -> None:
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("DISCORD_TOKEN is missing: copy server/.env.example to server/.env and fill it in.")
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    model = os.environ.get("CLAUDE_MODEL", "").strip() or "claude-sonnet-5"
    effort = os.environ.get("ADVISE_EFFORT", "low").strip() or None

    state_dir = Path(os.environ.get("STATE_DIR", DATA_DIR.parent / "state"))
    matcher = HeroMatcher([DATA_DIR / "templates", state_dir / "templates"])
    labels = LabelStore(state_dir, matcher)
    recognizer = Recognizer(matcher, load_maps(DATA_DIR / "maps.json"))
    await asyncio.to_thread(recognizer.ocr, np.zeros((32, 32, 3), np.uint8))   # 预加载 OCR 模型
    log.info("Loaded %d hero templates (%d labels); %d portraits waiting to be labeled",
             len(matcher.templates), len(matcher.labels), len(labels.pending()))
    bundled = json.loads((DATA_DIR / "roster.json").read_text(encoding="utf-8"))
    try:
        heroes = merge_heroes(await overfast.OverFast().heroes(), bundled)
    except (overfast.OverFastUnavailable, overfast.PlayerNotFound) as e:
        log.warning("Could not fetch hero list from OverFast (%s); using bundled list", e)
        heroes = bundled
    roster = build_roster(heroes)

    server_dir = os.path.dirname(os.path.abspath(__file__))
    store = HeroStore(os.environ.get("HERO_DATA_PATH", "").strip() or os.path.join(server_dir, "herodata", "heroes.json"),
                      load_aliases())
    store.load()
    # 对位数据和英雄数据放在同一个目录（Docker 里是 herodata 卷）
    matchup_store = matchups.MatchupStore(os.path.join(os.path.dirname(os.path.abspath(store.path)), "matchups.json"))
    matchup_store.load()
    # 补丁推送状态也放在 herodata 目录（Docker 里是 herodata 卷）
    keys = KeyBinds(store, load_manual_keys())
    if keys.missing():
        log.warning("No default key known for %d abilities (add them to server/keybinds.json): %s",
                    len(keys.missing()), ", ".join(f"{h} / {a}" for h, a in keys.missing()))
    summarizer = (PatchSummarizer(AsyncAnthropic(api_key=api_key), model, effort, chinese_names(load_aliases()),
                                  keys)
                  if api_key else None)
    patch_feed = PatchFeed(os.path.join(os.path.dirname(os.path.abspath(store.path)), "patch_state.json"),
                           summarizer=summarizer)
    patch_feed.load()
    hero_qa = (HeroQA(AsyncAnthropic(api_key=api_key), model, store, effort=effort, matchups=matchup_store,
                      patches=patch_feed)
               if api_key else None)
    analyzer = (Analyzer(api_key, model, effort, matchups=matchup_store, roles=roles_from_roster(roster))
                if api_key else None)
    if analyzer is None:
        log.warning("ANTHROPIC_API_KEY not set; screenshots will be recognized but no advice given")
    else:
        log.info("Advice model: %s (effort %s)", model, effort or "default")
    refresh_hours = float(os.environ.get("HERO_REFRESH_HOURS", "24"))

    # 赛区 -> 频道的绑定和手动登记的直播源放在 STATE_DIR（Docker 里是挂载的 /state）
    regions = RegionStore(state_dir / "regions.json")
    regions.load()
    live_store = LiveStore(state_dir / "live_sources.json")
    live_store.load()
    live_watcher = LiveWatcher(live_store, BilibiliClient(),
                               interval=float(os.environ.get("LIVE_POLL_INTERVAL", "").strip() or DEFAULT_POLL_INTERVAL))
    live_notify_offline = os.environ.get("LIVE_NOTIFY_OFFLINE", "").strip().lower() in ("1", "true", "yes")
    log.info("Regions: %s; %d live room(s) registered", ", ".join(sorted(regions.channels)) or "none",
             len(live_store.sources))

    # 赛事推送状态和英雄数据放在同一个目录（Docker 里是 herodata 卷）
    # 竞猜：押注和积分存 STATE_DIR（用户产生的数据）；赛事报名阵容和队徽缓存和英雄数据放一起（herodata 卷）
    prediction_store = pr.PredictionStore(state_dir / "predictions.db")
    herodata_dir = os.path.dirname(os.path.abspath(store.path))
    roster_cache = RosterCache(os.path.join(herodata_dir, "rosters.json"))
    roster_cache.load()
    logo_cache = LogoCache(os.path.join(herodata_dir, "logos"))
    esports_feed = EsportsFeed(os.path.join(herodata_dir, "esports_state.json"),
                               regions=regions, predictions=PredictionFeed(prediction_store, roster_cache, logo_cache))
    esports_feed.load()

    wish_channel = os.environ.get("WISH_CHANNEL_ID", "").strip()
    wish_desk = wish_plans = None
    if wish_channel:
        wish_desk = WishDesk(WishQuota(state_dir / "wishes.json",
                                       int(os.environ.get("WISH_DAILY_LIMIT", "").strip() or WISH_DAILY_LIMIT)), WishLog(state_dir / "wishes"),
                             parse_games(os.environ.get("WISH_GAMES", "")))
        reviewer = os.environ.get("WISH_REVIEWER_ID", "").strip()
        if api_key:
            features = (HELP_TEXT + "\nAll of the above is for Overwatch only; mrmeeseeks has no features for "
                        "other games yet.")
            wish_plans = WishPlans(WishPlanner(AsyncAnthropic(api_key=api_key), model, effort), wish_desk.log,
                                   features, int(reviewer) if reviewer else None)
            wish_desk.on_posted = wish_plans.draft
        else:
            log.warning("ANTHROPIC_API_KEY not set; wishes will be posted without a plan")

    # 公告的各语言版本存 STATE_DIR（用户产生的数据），语言按钮靠它在重启后继续工作
    announce_desk = (AnnounceDesk(Translator(AsyncAnthropic(api_key=api_key), model, effort),
                                  AnnouncementStore(state_dir / "announcements"))
                     if api_key else None)

    # 一起看：设置了 WATCH_PUBLIC_URL（网页的公网地址）才启用
    watch_url = os.environ.get("WATCH_PUBLIC_URL", "").strip().rstrip("/")
    watch_ui = watch_sources = watch_server = vod_search = progress = tv_table = tv_session = watch_service = None
    watch_rooms = watch_requests = tv_devices = follows = schedules = None
    if watch_url:
        sessdata = os.environ.get("BILIBILI_SESSDATA", "").strip()
        if not sessdata:
            log.warning("BILIBILI_SESSDATA not set; B 站将使用未登录画质")
        quality = os.environ.get("WATCH_MAX_QUALITY", "").strip() or "1080"
        if quality not in QUALITY_QN:
            log.warning("Unknown WATCH_MAX_QUALITY %r (use 1080, 720 or 480); using 1080", quality)
            quality = "1080"
        watch_rooms = RoomManager(max_bili_rooms=int(os.environ.get("WATCH_MAX_BILI_ROOMS", "").strip() or "2"),
                                  max_tv_rooms=int(os.environ.get("WATCH_MAX_TV_ROOMS", "").strip() or "2"))
        watch_sources = Sources(sessdata or None, QUALITY_QN[quality])
        vod_sources = parse_sources_env(os.environ.get("WATCH_VOD_SOURCES"))
        vod_search = VodSearch(vod_sources) if vod_sources else None
        progress = ProgressStore(state_dir / "watch_progress.json")
        recorder = ProgressRecorder(watch_rooms, progress)
        # 「没有我想看的」记录 + 管理后台（/admin 输入密钥进入；密钥没配就生成一个存在 STATE_DIR/watch_admin_key）
        watch_requests = RequestStore(state_dir / "watch_requests.json",
                                      int(os.environ.get("WATCH_REQUEST_DAILY_LIMIT", "").strip() or REQUEST_DAILY_LIMIT))
        admin_key = load_admin_key(state_dir / "watch_admin_key", os.environ.get("WATCH_ADMIN_KEY"))
        # 地区限制：默认只放行 AU、NZ；WATCH_ALLOWED_COUNTRIES 设成空字符串就不限制。IP 分配表缓存在 herodata 卷
        allowed = parse_allowed(os.environ.get("WATCH_ALLOWED_COUNTRIES"))
        geo = blocks = None
        if allowed:
            geo = GeoDB(Path(herodata_dir) / "geoip.json", allowed)
            if geo.load():
                log.info("Watch geo restriction: allow %s (%d ranges loaded)", ", ".join(allowed),
                         geo.status()["ranges"])
            else:
                log.info("Watch geo restriction: allow %s; IP data will be downloaded first "
                         "(nobody is blocked until then)", ", ".join(allowed))
            blocks = BlockLog(state_dir / "watch_blocked.json")
        else:
            log.info("Watch geo restriction disabled (WATCH_ALLOWED_COUNTRIES is empty)")
        app_users = AppUserStore(state_dir / "watch_app_users.json")      # App 用户：管理后台发邀请码
        tv_devices = TvDeviceStore(state_dir / "watch_tvs.json")           # 绑定的电视：Discord 里输电视上的配对码
        watch_server = WatchServer(watch_rooms, watch_sources, host=os.environ.get("WATCH_HOST", "").strip() or "0.0.0.0",
                                   port=int(os.environ.get("WATCH_PORT", "").strip() or "8080"),
                                   origin=watch_url, recorder=recorder, admin_key=admin_key, requests=watch_requests,
                                   stats=SystemStats(disk_path=state_dir), geo=geo, blocks=blocks,
                                   admin_password=os.environ.get("WATCH_ADMIN_PASSWORD", "").strip() or None,
                                   room_store=RoomStore(state_dir / "watch_rooms.json", watch_rooms),
                                   app_users=app_users, tv_devices=tv_devices, vod_search=vod_search)
        # 部署会重启进程：把重启前的房间接回来，正在看的人连回来就能接着看
        watch_server.room_store.restore()
        watch_ui = WatchUI(watch_rooms, watch_url, CardStore(state_dir / "watch_cards.json"), requests=watch_requests)
        # 电视直播：WATCH_TV_LISTS 不设用默认列表，设成空字符串关闭
        tv_lists = parse_tv_lists(os.environ.get("WATCH_TV_LISTS"))
        if tv_lists:
            tv_session = tv_net.make_session()
            tv_table = ChannelTable(state_dir / "tv_channels.json", tv_lists,
                                    prober=functools.partial(tv_stream.probe, tv_session))
            log.info("Live TV enabled with %d channel lists", len(tv_lists))
        # 搜索和开房：bot 和 App 的接口共用一个
        watch_service = WatchService(watch_rooms, watch_server, watch_sources, vod_search, tv_table, progress,
                                     watch_requests)
        follows = FollowStore(state_dir / "watch_follow.json")             # 追更：每部剧上次查到几集
        schedules = ScheduleStore(state_dir / "watch_schedules.json")     # 约片：还没开始的约定
        # App 的 /api/* 和 Universal Links 用的 AASA（WATCH_APPLE_APP_ID 例如 ABCDE12345.au.com.pigdogie.watch）
        apple_app_id = os.environ.get("WATCH_APPLE_APP_ID", "").strip() or None
        # WATCH_APP_OPEN=1：App 不用邀请码，不带令牌的请求按访客处理（默认关）
        app_open = os.environ.get("WATCH_APP_OPEN", "").strip().lower() in ("1", "true", "yes")
        setup_api(watch_server.app, watch_service, app_users, watch_url, watch_server._geo_block, apple_app_id,
                  open_access=app_open)
        log.info("Watch together enabled at %s (max quality %s); admin dashboard at %s/admin (WATCH_ADMIN_KEY %s, "
                 "WATCH_ADMIN_PASSWORD %s)", watch_url, quality, watch_url,
                 "set" if os.environ.get("WATCH_ADMIN_KEY", "").strip() else f"unset: generated key in {state_dir / 'watch_admin_key'}",
                 "set" if watch_server.admin_password else "unset: key alone logs in")

    # 私信汇报频道：私信里的问答和指令发到这里；频道里的问答只记进 qa_log.jsonl
    report = os.environ.get("QA_REPORT_CHANNEL_ID", "").strip()
    # 版本更新私信的收件人：每次启动从已有记录里补（求片、绑电视、私信问答、开着的房间），见 release_notes
    contacts = ContactStore(state_dir / "notify_contacts.json")
    seed_contacts(contacts, state_dir, watch_requests, tv_devices, watch_rooms)
    try:
        releases = release_notes.load_notes()
    except (OSError, ValueError):
        log.exception("Could not read release notes; no update DMs this time")
        releases = []
    registry = Registry()
    bot = MeeseeksBot(registry, analyzer, recognizer, labels, roster, store, hero_qa, esports_feed,
                      int(wish_channel) if wish_channel else None, wish_desk, wish_plans, patch_feed,
                      regions=regions, live_watcher=live_watcher, live_notify_offline=live_notify_offline,
                      predictions=prediction_store, prediction_ui=PredictionUI(prediction_store),
                      announce_desk=announce_desk, watch_ui=watch_ui, watch_sources=watch_sources,
                      vod_search=vod_search, watch_server=watch_server, progress=progress, tv_table=tv_table,
                      qa_log=QaLog(state_dir / "qa_log.jsonl"), report_channel_id=int(report) if report else None,
                      watch_service=watch_service, contacts=contacts, release=releases[0] if releases else None,
                      follows=follows, schedules=schedules)
    patch_feed.icons = HeroEmojis(bot).for_patch     # 补丁摘要里英雄名旁边的头像
    if watch_server is not None:
        watch_server.channel_name = lambda cid: getattr(bot.get_channel(cid), "name", None)   # 管理后台显示频道名
    ws = WSServer(
        registry, bot,
        host=os.environ.get("WS_HOST", "0.0.0.0"),
        port=int(os.environ.get("WS_PORT", "8765")),
        min_snapshot_interval=float(os.environ.get("MIN_SNAPSHOT_INTERVAL", "5")),
    )

    async with bot:
        await ws.start()
        # docker stop 发 SIGTERM。进程是容器里的 1 号进程，不装处理函数的话这个信号会被忽略，
        # 10 秒后被强杀，来不及存房间。收到就先存盘，再让 bot 正常退出（走下面的 finally）。
        def on_sigterm() -> None:
            log.info("SIGTERM received; shutting down")
            if watch_server is not None:
                watch_server.save_rooms(force=True)
            asyncio.ensure_future(bot.close())
        try:
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, on_sigterm)
        except (NotImplementedError, AttributeError, ValueError):
            pass     # Windows 上没有；本地开发用不到
        refreshers = [asyncio.create_task(refresh_loop(store, refresh_hours)),
                      asyncio.create_task(refresh_loop(matchup_store, refresh_hours, fetch=matchups.fetch_all)),
                      asyncio.create_task(esports_feed.run(bot.post_esports, bot.edit_esports)),
                      asyncio.create_task(patch_feed.run(bot.post_patches)),
                      asyncio.create_task(live_watcher.run())]
        if watch_server is not None:
            await watch_server.start()
            refreshers.append(asyncio.create_task(watch_server.run()))
            if watch_server.geo is not None:
                refreshers.append(asyncio.create_task(watch_server.geo.run()))   # IP 分配表：没有就下载，每周刷新
            if tv_table is not None:
                refreshers.append(asyncio.create_task(tv_table.run()))
        try:
            await bot.start(token)
        except discord.LoginFailure:
            raise SystemExit("Discord login failed: DISCORD_TOKEN is invalid. Regenerate it in the Developer Portal.")
        except discord.PrivilegedIntentsRequired:
            raise SystemExit("Discord refused the connection: enable Message Content Intent on the Bot page of the Developer Portal.")
        finally:
            for task in refreshers:
                task.cancel()
            if watch_server is not None:
                await watch_server.close()
            if tv_session is not None:
                await tv_session.close()
            await ws.close()


if __name__ == "__main__":
    asyncio.run(main())

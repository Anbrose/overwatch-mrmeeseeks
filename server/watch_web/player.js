// Watch-together synced player. Plain ES2020, no build step.
//
// Echo-loop rule: `control` messages are sent ONLY from the user's own clicks on
// our controls (play button, seek bar). Nothing listens to player events
// (play/pause/seeked/onStateChange) to send anything, so state the server pushes
// to us can never bounce back. The native YouTube controls are off, the <video>
// has no `controls`, and a transparent shield covers the video area.
//
// One deliberate exception: the host's playback is the room's reference. When
// the host's own player ends up more than HARD_DRIFT from the room clock (it
// buffered), the host page sends a `seek` (flagged `auto`) to where it actually
// is instead of jumping (anchorRoom), so the room follows the host. It reacts
// to its own position only, never to a pushed state, so it cannot echo.
//
// Viewers (not the host) are never seeked while they watch, except by a state
// a person caused (play/pause/seek/new video) or by their own click on the 同步
// button. Their own lag, and the host's `auto` re-anchoring, only change their
// playback rate a little and offer that button.
//
// Live TV (video.source === "tv"): the same HLS player, but no position. The
// room only says playing/paused; play jumps to the live edge. Any viewer whose
// stream stops moving sends `tv_stall` (once per version); the host can send
// `tv_next`. The server answers a switch with a new version and a `notice`.
"use strict";

(() => {
  const DASH_SRC = "https://cdnjs.cloudflare.com/ajax/libs/dashjs/4.7.4/dash.all.min.js";
  const YT_SRC = "https://www.youtube.com/iframe_api";
  const HLS_SRC = "https://cdnjs.cloudflare.com/ajax/libs/hls.js/1.5.20/hls.min.js";
  const QR_SRC = "https://cdnjs.cloudflare.com/ajax/libs/qrcode-generator/1.4.4/qrcode.min.js";
  const HLS_MIME = "application/vnd.apple.mpegurl";
  const PING_MS = 10000;
  const SYNC_MS = 1000;
  const RECONNECT_MS = 2000;
  const HARD_DRIFT = 2;      // seconds: beyond this, nudging is not enough (see syncTick)
  const SOFT_DRIFT = 0.3;    // seconds: start nudging playbackRate
  const CAUGHT_UP = 0.1;     // seconds: nudging done, back to 1x
  const PAUSED_DRIFT = 0.25; // seconds: while paused, re-seek beyond this
  const RATE_STEPS = { bilibili: [0.95, 1.05], youtube: [0.75, 1.25], vod: [0.95, 1.05] };
  const HEALTH_WINDOW_MS = 60000;    // stalls within this window count towards the health level
  const HEALTH_MIN_MS = 3000;        // don't report a level change more often than this
  const HEALTH_HEARTBEAT_MS = 30000; // ...but do repeat the current level this often
  const ANCHOR_GAP_MS = 3000;        // host: re-anchor the room to itself at most this often
  const JUMP_REPORT_SECONDS = 1.5;   // position got ahead of the clock by this much in one tick → report
  const JUMP_REPORT_GAP_MS = 30000;  // at most one jump report this often
  const OWN_ACTION_MS = 1500;        // a play/pause event this soon after our own call is ours
  const NO_CONTROL_TOAST_MS = 10000; // how often to tell a viewer without control why pause won't stick
  // Casting (AirPlay / Chromecast): the TV reports its position with ~0.5 s of
  // slack and ignores playbackRate, so sync by seeking, less often and with a
  // wider band. REMOTE_SEEK_LEAD covers the seek round trip.
  const REMOTE_DRIFT = 1.5;        // seconds while playing: re-seek beyond this
  const REMOTE_PAUSED_DRIFT = 1.0; // seconds while paused
  const REMOTE_SEEK_LEAD = 0.5;    // seconds added to a playing seek target
  const REMOTE_SEEK_GAP_MS = 3000; // never seek a remote more often than this
  const UNPLAYABLE_MSG = "这个视频暂时无法播放";
  const VOD_FAILED_MSG = "视频加载失败";
  const CAST_FAILED_MSG = "投屏失败，电视播不了这个片源";
  const CAST_ONLY_VOD_MSG = "投屏只支持按片名搜到的剧集，已停止投屏";
  const CAST_STOPPED_MSG = "已停止投屏";
  const PREPARING_MSG = "正在准备…";
  const PREPARING_TIMEOUT_MS = 50000;   // outlasts the server's 45 s VOD_PREPARE_TIMEOUT
  const RESUME_NEAR = 30;    // seconds: resume line hidden this close to the snapshot
  const LIVE_STALL_MS = 10000; // live: currentTime stuck this long while playing → tv_stall
  const LIVE_RETRY_MS = 5000;  // live: rebuild a failed player (same version) after this
  const NOTICE_MS = 3000;
  const TOAST_MS = 3500;

  const $ = (id) => document.getElementById(id);
  const ui = {
    title: $("title"), conn: $("conn"), permBtn: $("perm-btn"),
    stageWrap: $("stage-wrap"), host: $("player-host"), stageMsg: $("stage-msg"), start: $("start"),
    play: $("play"), seek: $("seek"), time: $("time"), mute: $("mute"), volume: $("volume"), fs: $("fs"), pip: $("pip"),
    cast: $("cast"),
    me: $("me"), panel: $("perm-panel"), members: $("members"), people: $("people"), stallBtn: $("stall-btn"),
    syncBtn: $("sync-btn"),
    toast: $("toast"),
    resume: $("resume"), vodPanel: $("vod-panel"), episodes: $("episodes"),
    lineLabel: $("line-label"), nextLine: $("next-line"),
    bsBtn: $("bs-btn"), bsPanel: $("bs-panel"), bsClose: $("bs-close"),
    qr: $("qr"), bsHost: $("bs-host"), bsCode: $("bs-code"),
    liveBadge: $("live-badge"), tvPanel: $("tv-panel"), tvLineLabel: $("tv-line-label"), tvNext: $("tv-next"),
    epPrev: $("ep-prev"), epNext: $("ep-next"),
    epBtn: $("ep-btn"), epLabel: $("ep-btn-label"), epPanel: $("ep-panel"), bigPlay: $("big-play"),
    status: $("status"), roomCode: $("room-code"), shield: $("shield"), row: $("row"),
    dock: $("dock"), dockHide: $("dock-hide"), dockShow: $("dock-show"),
    tvPrompt: $("tv-prompt"), tvPromptText: $("tv-prompt-text"), tvPromptGo: $("tv-prompt-go"),
    tvPromptStay: $("tv-prompt-stay"),
    queueBtn: $("queue-btn"), queueLabel: $("queue-btn-label"), queuePanel: $("queue-panel"),
    qForm: $("q-form"), qInput: $("q-input"), qGo: $("q-go"), qStatus: $("q-status"), qResults: $("q-results"),
    qItems: $("q-items"), qEmpty: $("q-empty"),
  };

  // ---------------------------------------------------------------- storage

  // One viewer_id per room: it is a credential for that room only.
  function loadViewerId() {
    try { return localStorage.getItem(VIEWER_KEY) || null; } catch { return null; }
  }
  function saveViewerId(id) {
    try { localStorage.setItem(VIEWER_KEY, id); } catch { /* private mode etc. */ }
  }

  // ---------------------------------------------------------------- app state

  const roomId = location.pathname.split("/").filter(Boolean).pop() || "";
  const VIEWER_KEY = `watch_viewer_id:${roomId}`;
  let hostKey = new URLSearchParams(location.search).get("k");
  let viewerId = loadViewerId();

  let ws = null;
  let connected = false;
  let ended = false;
  let pingTimer = null;
  let reconnectTimer = null;

  let me = { name: "", isHost: false, canControl: false };
  let room = null;            // state we sync to (may be an optimistic local edit)
  let serverState = null;     // last `state` the server actually sent
  let started = false;        // user clicked 点击开始观看
  let player = null;          // current player adapter
  let playerVersion = null;   // state.video.version the player was built for
  let buildToken = 0;         // invalidates stale async builds
  let durationSentFor = null; // version we reported a YouTube duration for
  let seeking = false;        // user is dragging the seek bar
  let volume = 1;
  let muted = false;
  let stageText = "";         // stage message underneath the 正在准备… indicator
  let preparing = false;      // host asked for an episode/source switch, awaiting state or error
  let preparingTimer = null;
  // Automatic source switch (host only): the server probes lines from where
  // it runs, which says nothing about whether the host's own network can
  // reach a CDN (geo-blocked segments, dead ports). So when the host's
  // player fails on a vod line, the page asks for the next line itself,
  // once per line per episode; when every line has been tried, or the server
  // has no other line, the failure is shown as usual.
  let autoSwitch = { episode: null, tried: [] };
  // Buffering ("stall") bookkeeping for sync and for the health dots: while the
  // player is buffering we never chase the room position (another seek would
  // only restart the buffering). Coming out of a stall behind the room is not
  // corrected by a jump either: the host moves the room to itself (anchorRoom),
  // everyone else gets the 同步 button (renderSyncButton) and decides.
  const stall = { active: false, since: 0, log: [] };
  let snapPending = false;    // the room's playback just changed (state / own control): next tick follows it
  let lastAnchor = -Infinity; // performance.now() of the host's last anchorRoom
  let ownSeekAt = -Infinity;      // performance.now() of our last seek (the jump detector ignores it)
  let ownPlayPauseAt = -Infinity; // performance.now() of our last play()/pause() call on the player
  let resumeSnap = false;         // a viewer without control paused the <video> itself: when the sync resumes it, re-align too
  let lastTick = null;            // { t, pos, rate, paused } at the previous local sync tick
  let lastJumpReport = -Infinity;
  let noControlToastAt = -Infinity;
  let lastDrift = 0;
  let health = { level: "", note: "", sentAt: 0 };
  let stallBtnMuteUntil = 0;
  let episodesShown = null;   // list + current episode last painted: scroll to the current one once
  let episodesKey = null;     // which show/episode count the episode grid was built for
  let searchOn = false;       // the server can search shows (welcome.search)
  let queueItems = [];        // the room's 片单 (`queue` message)
  let searchResults = [];     // our last search (`search_results`); picked by index
  let searching = false;
  // Live TV, reset by buildPlayer:
  let liveWasPlaying = false; // room was playing at the last live sync tick
  let liveEdgePending = false; // jump to the live edge as soon as the player knows where it is
  let stallSentFor = null;    // version we already sent tv_stall for (kept across same-version rebuilds)
  let stallLastTime = -1;     // currentTime at the last advance check
  let stallSince = 0;         // performance.now() when currentTime last moved (or the check restarted)

  // ---------------------------------------------------------------- clock sync

  const clockSamples = []; // {rtt, offset} in seconds, newest last
  // Before the first pong, assume the server's wall clock matches ours.
  let clockOffset = Date.now() / 1000 - performance.now() / 1000;

  function localNow() { return performance.now() / 1000; }
  function serverNow() { return localNow() + clockOffset; }

  function addClockSample(sentMs, serverTime) {
    const now = localNow();
    const rtt = now - sentMs / 1000;
    if (!(rtt >= 0)) return;
    clockSamples.push({ rtt, offset: serverTime + rtt / 2 - now });
    while (clockSamples.length > 5) clockSamples.shift();
    clockOffset = bestClockSample(clockSamples).offset;
  }

  function clockReady() { return clockSamples.length > 0; }

  function bestClockSample(samples) {
    return samples.reduce((best, s) => (s.rtt < best.rtt ? s : best));
  }

  // ---------------------------------------------------------------- sync math

  function expectedPosition(state) {
    const elapsed = state.playing ? serverNow() - state.server_time : 0;
    let pos = state.position + Math.max(0, elapsed);
    const dur = state.video && state.video.duration;
    if (dur && pos > dur) pos = dur;
    return Math.max(0, pos);
  }

  // drift > 0: we are behind the room; drift < 0: we are ahead.
  function chooseRate(drift, currentRate, steps) {
    const [slow, fast] = steps;
    const abs = Math.abs(drift);
    if (abs >= SOFT_DRIFT) return drift > 0 ? fast : slow;
    if (currentRate === 1) return 1;
    const overshot = (currentRate > 1 && drift <= 0) || (currentRate < 1 && drift >= 0);
    return abs < CAUGHT_UP || overshot ? 1 : currentRate;
  }

  function syncTick() {
    if (!started || !room || !player || !player.ready || ended) return;
    if (player.live) { syncLive(); return; }
    const remote = isRemote();
    // A TV that is still seeking/buffering reports a stale position: wait.
    if (remote && player.busy && player.busy()) return;
    const target = expectedPosition(room);
    const dur = currentDuration();
    let pos = player.getTime();
    // Calling play() on an ended video restarts it from 0; don't — neither when
    // the room is at the end nor when only we are (a viewer that got ahead of a
    // re-anchored room and ran out of video stays at the end with the 同步 button).
    const atEnd = dur > 0 && target >= dur - 0.5;
    const localEnd = dur > 0 && pos >= dur - 0.5;

    if (room.playing && player.isPaused() && !atEnd && !localEnd) {
      // Undoing a pause the viewer made without control: it was their own action,
      // not a stall, so catch up at once rather than at 1.05x for the next minute.
      if (resumeSnap && Math.abs(target - pos) > CAUGHT_UP) { seekTo(target); pos = player.getTime(); }
      player.play();
    }
    resumeSnap = false;
    if (!room.playing && !player.isPaused()) player.pause();

    const drift = target - pos;
    lastDrift = drift;
    const buffering = room.playing && !atEnd && !remote
      && typeof player.isBuffering === "function" && player.isBuffering();
    noteStall(buffering, drift);
    if (!remote) noteTick(pos, drift, buffering);
    if (!room.playing) {
      snapPending = false;
      renderSyncButton(0);
      // A paused target doesn't depend on the clock, so no pong is needed.
      if (Math.abs(drift) > (remote ? REMOTE_PAUSED_DRIFT : PAUSED_DRIFT)) {
        if (remote) remoteSeek(target, true); else seekTo(target, { keepPaused: true });
      }
      player.setRate(1);
      return;
    }
    // While playing, the target depends on clock offset: wait for a real sample.
    if (atEnd || !clockReady()) { player.setRate(1); renderSyncButton(0); return; }
    if (remote) {
      snapPending = false;
      renderSyncButton(0);
      // No rate nudging on a TV: jump (slightly ahead, the seek takes a moment).
      if (Math.abs(drift) > REMOTE_DRIFT) remoteSeek(target + REMOTE_SEEK_LEAD, false);
      return;
    }
    // The room moved (play/pause/seek by someone, a new video, our own click):
    // follow it, even mid-buffering — the download at the old spot is useless now.
    if (snapPending) {
      snapPending = false;
      if (Math.abs(drift) > HARD_DRIFT) {
        seekTo(target);
        // We may be paused only because we had run out of video (localEnd above): resume now, not next tick.
        if (room.playing && player.isPaused() && !atEnd) player.play();
        player.setRate(1);
        renderSyncButton(0);
        return;
      }
    }
    // Buffering: leave it alone. Seeking again would restart the download.
    if (buffering) { player.setRate(1); renderSyncButton(me.isHost ? 0 : drift); return; }
    // From here on the drift is nobody's deliberate action: we buffered, the tab
    // was throttled, or the host re-anchored the room to itself after its stall.
    if (me.isHost) {
      // The host is the room's reference: move the room to the host, not the host to the room.
      if (Math.abs(drift) > HARD_DRIFT) anchorRoom();
      else player.setRate(chooseRate(drift, player.getRate(), RATE_STEPS[player.source]));
      renderSyncButton(0);
      return;
    }
    // A viewer is never jumped on its own: nudge the rate (both directions) and,
    // beyond HARD_DRIFT, offer the 同步 button so the viewer decides.
    player.setRate(chooseRate(drift, player.getRate(), RATE_STEPS[player.source]));
    renderSyncButton(drift);
  }

  // Host only: after the host's own stall, bring the room to the host's position.
  // `auto` tells the other pages this was not a person's seek, so they don't jump.
  function anchorRoom() {
    const now = performance.now();
    if (now - lastAnchor < ANCHOR_GAP_MS) return;
    lastAnchor = now;
    sendControl("seek", player.getTime(), { auto: true });
  }

  // Shown to a viewer (not the host) who is more than HARD_DRIFT away from the
  // room for reasons nobody chose; clicking jumps to the room position.
  function renderSyncButton(drift) {
    const show = Math.abs(drift) > HARD_DRIFT;
    if (show) ui.syncBtn.textContent = `${drift > 0 ? "落后" : "超前"} ${Math.round(Math.abs(drift))} 秒 · 同步`;
    ui.syncBtn.hidden = !show;
  }

  // Every seek we make goes through here so the jump detector can tell our own
  // seeks from the player moving on its own.
  function seekTo(t, opts) {
    ownSeekAt = performance.now();
    player.seek(t, opts);
  }

  // Diagnostics only: the position moved forward clearly more than the time
  // that passed, and we did not seek. hls.js skipping a buffer hole, a TV box
  // dropping frames to catch up, a browser quirk — whatever it is, it goes to
  // the server log (`report`, kind "jump") with the player's state.
  function noteTick(pos, drift, buffering) {
    const now = performance.now();
    const prev = lastTick;
    lastTick = { t: now, pos, rate: player.getRate(), paused: player.isPaused() };
    if (!prev || now - ownSeekAt < 3000 || now - lastJumpReport < JUMP_REPORT_GAP_MS) return;
    const elapsed = (now - prev.t) / 1000;
    if (elapsed > 5) return;   // throttled background tab: the timing means nothing
    const extra = (pos - prev.pos) - (prev.paused ? 0 : elapsed * prev.rate);
    if (extra < JUMP_REPORT_SECONDS) return;
    lastJumpReport = now;
    const diag = typeof player.diag === "function" ? player.diag() : "";
    const v = room.video || {};
    send({ type: "report", kind: "jump",
           detail: `画面前跳 ${extra.toFixed(1)} 秒（${elapsed.toFixed(1)} 秒内从 ${prev.pos.toFixed(1)} 到 ${pos.toFixed(1)}，`
             + `倍速 ${prev.rate}，和房间差 ${drift.toFixed(1)} 秒${buffering ? "，正在缓冲" : ""}）${diag ? "；" + diag : ""}`,
           url: String(v.hls || v.mpd || "").slice(0, 300),
           env: `${player.mode || player.source}; ${navigator.userAgent}`.slice(0, 300) });
  }

  function mediaDiag(video, errors) {
    const ranges = [];
    try {
      for (let i = 0; i < video.buffered.length; i++) {
        ranges.push(`${video.buffered.start(i).toFixed(1)}–${video.buffered.end(i).toFixed(1)}`);
      }
    } catch { /* ignore */ }
    const parts = [`readyState=${video.readyState}`, `buffered=[${ranges.join(", ")}]`];
    if (errors && errors.length) parts.push(`hls.js 最近错误：${errors.join(" | ")}`);
    return parts.join("，");
  }

  // TV remotes, keyboard media keys and lock-screen controls pause/play the
  // <video> directly, past our buttons. From someone with control that is a
  // room command; anyone else is told why it won't stick (the sync undoes it).
  // Our own play()/pause() calls are recognised by time (ownPlayPauseAt), so
  // this does not break the echo-loop rule: a pushed state never bounces back.
  function watchNativeControls(video, adapter) {
    video.addEventListener("pause", () => onNativeToggle(adapter, false));
    video.addEventListener("play", () => onNativeToggle(adapter, true));
  }

  function onNativeToggle(adapter, playing) {
    if (player !== adapter || !started || ended || !room || isRemote()) return;
    if (room.playing === playing) return;                            // already what the room wants
    if (performance.now() - ownPlayPauseAt < OWN_ACTION_MS) return;  // we did it
    if (!playing && adapter.video.ended) return;                     // end of stream, not a person
    const dur = currentDuration();
    if (!playing && dur > 0 && adapter.getTime() >= dur - 0.5) return;
    if (me.canControl) { sendControl(playing ? "play" : "pause", adapter.getTime()); return; }
    if (!playing) resumeSnap = true;
    const now = performance.now();
    if (now - noControlToastAt > NO_CONTROL_TOAST_MS) {
      noControlToastAt = now;
      toast(playing ? "只有房主或有控制权的人能播放" : "只有房主或有控制权的人能暂停");
    }
  }

  function noteStall(buffering, drift) {
    const now = performance.now();
    if (buffering && !stall.active) {
      stall.active = true;
      stall.since = now;
    } else if (!buffering && stall.active) {
      stall.active = false;
      stall.log.push({ end: now, dur: (now - stall.since) / 1000 });
    }
    stall.log = stall.log.filter((s) => now - s.end < HEALTH_WINDOW_MS);
    updateHealth(drift, now);
  }

  function stallSummary(now) {
    const current = stall.active ? (now - stall.since) / 1000 : 0;
    return {
      count: stall.log.length + (stall.active ? 1 : 0),
      total: stall.log.reduce((a, s) => a + s.dur, 0) + current,
      current,
    };
  }

  // green: smooth; yellow: stalled recently or a bit behind; red: stalling now
  // for a while, stalling a lot, or far behind.
  function healthLevel(drift, now) {
    const s = stallSummary(now);
    const behind = Math.max(0, drift);
    if (s.current >= 3 || s.total >= 10 || behind >= 8) return "red";
    if (s.count > 0 || behind >= 2) return "yellow";
    return "green";
  }

  function healthNote(drift, now) {
    const s = stallSummary(now);
    const parts = [];
    if (s.count) parts.push(`最近 1 分钟卡顿 ${s.count} 次共 ${Math.round(s.total)} 秒`);
    if (drift >= 1) parts.push(`落后 ${Math.round(drift)} 秒`);
    return parts.join("，") || "流畅";
  }

  function updateHealth(drift, now) {
    const level = healthLevel(drift, now);
    const changed = level !== health.level;
    if ((changed && now - health.sentAt > HEALTH_MIN_MS) || now - health.sentAt > HEALTH_HEARTBEAT_MS) {
      health = { level, note: healthNote(drift, now), sentAt: now };
      send({ type: "health", level: health.level, note: health.note });
    }
    renderStallButton(level, now);
  }

  // Offered when this viewer is stalling: viewers report it to the host (who
  // can switch the source); the host of a vod room gets the switch directly.
  function renderStallButton(level, now) {
    const v = room && room.video;
    const hostSwitch = me.isHost && v && v.source === "vod" && (Number(v.line_count) || 0) > 1;
    const recentLong = (stall.active && now - stall.since >= 3000)
      || stall.log.some((s) => s.dur >= 3 && now - s.end < 30000);
    const show = now >= stallBtnMuteUntil && (level === "red" || recentLong) && (!me.isHost || hostSwitch);
    if (show) ui.stallBtn.textContent = hostSwitch ? "网络卡顿？换一个片源" : "网络卡顿？报告给房主";
    ui.stallBtn.hidden = !show;
  }

  // Playback is happening on a TV (AirPlay target or a Cast session).
  function isRemote() {
    return !!(player && player.remote && player.remote());
  }

  let lastRemoteSeek = -Infinity;
  function remoteSeek(target, keepPaused) {
    const now = performance.now();
    if (now - lastRemoteSeek < REMOTE_SEEK_GAP_MS) return;
    lastRemoteSeek = now;
    seekTo(Math.max(0, target), { keepPaused });
  }

  // Live: follow playing/paused only; no position, no drift correction.
  function syncLive() {
    player.setRate(1);
    if (!room.playing) {
      liveWasPlaying = false;
      if (!player.isPaused()) player.pause();
      resetStallCheck();
      return;
    }
    if (!liveWasPlaying) { liveWasPlaying = true; liveEdgePending = true; }
    if (liveEdgePending && player.seekLive()) liveEdgePending = false;
    if (player.isPaused()) player.play();
    checkLiveStall();
  }

  function resetStallCheck() {
    stallLastTime = -1;
    stallSince = performance.now();
  }

  // Called every sync tick while the room plays. A hidden tab may be throttled
  // or paused by the browser, so it neither counts nor reports.
  function checkLiveStall() {
    if (document.visibilityState !== "visible") { resetStallCheck(); return; }
    const t = player.getTime();
    if (t !== stallLastTime) { stallLastTime = t; stallSince = performance.now(); return; }
    if (performance.now() - stallSince >= LIVE_STALL_MS) reportStall();
  }

  function reportStall() {
    const version = playerVersion;
    if (version === null || stallSentFor === version) return;
    if (!room || !room.video || room.video.version !== version) return;
    stallSentFor = version;
    send({ type: "tv_stall", version });
  }

  // ---------------------------------------------------------------- script loading

  const scriptPromises = {};
  function loadScript(src) {
    if (!scriptPromises[src]) {
      scriptPromises[src] = new Promise((resolve, reject) => {
        const el = document.createElement("script");
        el.src = src;
        el.async = true;
        el.onload = resolve;
        el.onerror = () => { delete scriptPromises[src]; el.remove(); reject(new Error("load failed: " + src)); };
        document.head.appendChild(el);
      });
    }
    return scriptPromises[src];
  }

  let ytApiPromise = null;
  function loadYouTubeApi() {
    if (window.YT && window.YT.Player) return Promise.resolve();
    if (!ytApiPromise) {
      ytApiPromise = new Promise((resolve, reject) => {
        const prev = window.onYouTubeIframeAPIReady;
        window.onYouTubeIframeAPIReady = () => { if (prev) prev(); resolve(); };
        loadScript(YT_SRC).catch((e) => { ytApiPromise = null; reject(e); });
      });
    }
    return ytApiPromise;
  }

  // ---------------------------------------------------------------- player adapters
  // Common interface: source, ready, getTime(), getDuration(), isPaused(), play(),
  // pause(), seek(t), getRate(), setRate(r), setVolume(v 0..1, muted), destroy().

  function createBiliPlayer(mpdUrl) {
    const video = document.createElement("video");
    video.playsInline = true;
    video.setAttribute("playsinline", "");
    video.preload = "auto";
    ui.host.appendChild(video);
    const dash = window.dashjs.MediaPlayer().create();
    const adapter = {
      source: "bilibili",
      mode: "dash.js",
      ready: true,
      failed: false,
      video,
      diag: () => mediaDiag(video, null),
      getTime: () => video.currentTime || 0,
      getDuration: () => (Number.isFinite(video.duration) ? video.duration : 0),
      isPaused: () => video.paused,
      isBuffering: () => video.readyState < 3,   // < HAVE_FUTURE_DATA: waiting for data
      play: () => {
        ownPlayPauseAt = performance.now();
        const p = video.play();
        if (p && p.catch) {
          p.catch((err) => { if (err && err.name === "NotAllowedError") showStartOverlay(); });
        }
      },
      pause: () => { ownPlayPauseAt = performance.now(); video.pause(); },
      seek: (t) => { video.currentTime = t; },
      getRate: () => video.playbackRate,
      setRate: (r) => { if (video.playbackRate !== r) video.playbackRate = r; },
      setVolume: (v, m) => { video.volume = v; video.muted = m; },
      destroy: () => {
        try { dash.off(window.dashjs.MediaPlayer.events.ERROR, onError); } catch { /* ignore */ }
        video.removeEventListener("error", onVideoError);
        try { dash.reset(); } catch { /* ignore */ }
        video.removeAttribute("src");
        video.remove();
      },
    };
    // MPD 502 (B站 refused the stream) or a broken media segment: tell the
    // viewer instead of leaving a black stage, and stop syncing this player.
    function onError(e) {
      if (player !== adapter || adapter.failed) return;
      adapter.failed = true;
      adapter.ready = false;
      failPlayer(UNPLAYABLE_MSG, describeDashError(e) || describeMediaError(video.error), mpdUrl, false, "dash.js");
    }
    const onVideoError = () => onError(null);
    dash.on(window.dashjs.MediaPlayer.events.ERROR, onError);
    watchNativeControls(video, adapter);
    video.addEventListener("error", onVideoError);
    dash.initialize(video, mpdUrl, false);
    return adapter;
  }

  // Searched shows: an HLS playlist served (rewritten) by our server. Native HLS
  // where the browser has it (Safari/iOS), hls.js elsewhere. Vod failures are
  // local only: we show a message and never tell the server. With `live` (TV)
  // the playlist is our relay's live window; a failure also reports tv_stall.
  // `startAt`: where the room is right now, so hls.js loads its first segment
  // there instead of at 0 (one segment fewer before the first frame; on a slow
  // network that is seconds).
  function createVodPlayer(hlsUrl, live = false, startAt = 0) {
    const video = document.createElement("video");
    video.playsInline = true;
    video.setAttribute("playsinline", "");
    video.setAttribute("x-webkit-airplay", "allow");
    video.preload = "auto";
    ui.host.appendChild(video);
    // Safari (the only browser with webkitShowPlaybackTargetPicker) keeps native
    // HLS for vod so AirPlay can take the stream; hls.js feeds a MediaSource,
    // which AirPlay cannot forward. Live TV stays on hls.js everywhere.
    const airplay = !live && typeof video.webkitShowPlaybackTargetPicker === "function"
      && !!video.canPlayType(HLS_MIME);
    const useHls = !airplay && !!(window.Hls && window.Hls.isSupported());
    const native = !useHls && !!video.canPlayType(HLS_MIME);
    const mode = useHls ? `hls.js ${window.Hls.version || "?"}` : native ? "native HLS" : "no HLS support";
    let hls = null;
    let lastHlsError = "";   // last non-fatal hls.js error: context when the <video> errors first
    const recentErrors = []; // last few non-fatal hls.js errors, for jump reports

    const adapter = {
      source: live ? "tv" : "vod",
      mode,
      live,
      ready: true,
      failed: false,
      failMsg: VOD_FAILED_MSG,
      video,
      native,
      diag: () => mediaDiag(video, recentErrors),
      remoteAvailable: false,              // an AirPlay / Remote Playback target exists
      remote: () => remotePlaying(video),  // playing on that target right now
      busy: () => video.seeking,
      promptRemote: () => promptRemote(video),
      // Same element, new playlist: keeps an AirPlay session alive across episodes.
      load: (url) => { if (native) video.src = url; else if (hls) hls.loadSource(url); },
      // Jump to the live edge; false while the player doesn't know it yet.
      seekLive: () => {
        let edge = null;
        if (hls) {
          edge = hls.liveSyncPosition;
        } else if (video.seekable && video.seekable.length) {
          edge = video.seekable.end(video.seekable.length - 1);
        }
        if (typeof edge !== "number" || !Number.isFinite(edge)) return false;
        video.currentTime = edge;
        return true;
      },
      getTime: () => video.currentTime || 0,
      getDuration: () => (Number.isFinite(video.duration) ? video.duration : 0),
      isPaused: () => video.paused,
      isBuffering: () => video.readyState < 3,   // < HAVE_FUTURE_DATA: waiting for data
      play: () => {
        ownPlayPauseAt = performance.now();
        const p = video.play();
        if (p && p.catch) {
          p.catch((err) => { if (err && err.name === "NotAllowedError") showStartOverlay(); });
        }
      },
      pause: () => { ownPlayPauseAt = performance.now(); video.pause(); },
      seek: (t) => { video.currentTime = t; },
      getRate: () => video.playbackRate,
      setRate: (r) => { if (video.playbackRate !== r) video.playbackRate = r; },
      setVolume: (v, m) => { video.volume = v; video.muted = m; },
      destroy: () => {
        video.removeEventListener("error", onVideoError);
        if (hls) { try { hls.destroy(); } catch { /* ignore */ } }
        video.removeAttribute("src");
        try { video.load(); } catch { /* ignore */ }  // stop native HLS downloading
        video.remove();
      },
    };
    // `reason` says which step failed and why (see describeHlsError); it goes on
    // the stage and to the server log so the failure can be triaged without the
    // viewer's console.
    function onError(reason, data) {
      if (player !== adapter || adapter.failed) return;
      adapter.failed = true;
      adapter.ready = false;
      const switching = failPlayer(VOD_FAILED_MSG, reason, hlsUrl, !live, mode);
      if (live) {
        reportStall();
        // The server may not switch (cooldown, no other source) and the network
        // may come back: try the same stream again instead of staying dead.
        const version = playerVersion;
        setTimeout(() => {
          if (player === adapter && !ended && room && room.video.version === version) buildPlayer(room.video);
        }, LIVE_RETRY_MS);
        return;
      }
      if (switching) return;
      // Our own playlist and key routes answer 4xx/5xx with the server-side
      // reason in the body (e.g. which source lines failed and why); hls.js
      // only keeps the status code, so fetch it once and add it to the stage.
      const code = data && data.response && data.response.code;
      const failedUrl = data ? errorUrl(data) : "";
      if (data && code >= 400 && failedUrl && sameOrigin(failedUrl)) {
        fetch(failedUrl, { cache: "no-store" }).then((r) => r.text()).then((t) => {
          t = (t || "").trim();
          if (player === adapter && t && t.length < 600 && !t.startsWith("#")) {
            setStageMessage(stageText + "\n服务器说：" + t);
          }
        }).catch(() => { /* already failed; nothing more to say */ });
      }
    }
    const onVideoError = () => onError(describeMediaError(video.error)
      + (lastHlsError ? `；hls.js 之前的错误：${lastHlsError}` : ""));
    video.addEventListener("error", onVideoError);
    watchNativeControls(video, adapter);
    if (useHls) {
      // maxAudioFramesDrift: at a discontinuity (every place the server cut an ad
      // out) the audio of the next segment starts ~70 ms before its video, which
      // hls.js reads as a gap and fills with silent AAC frames. With no CODECS in
      // the playlist those are HE-AAC frames, and in an AAC-LC stream they leave
      // Chromium's decoder producing distorted audio until it is rebuilt (a long
      // pause, a seek). 8 frames (~186 ms) keeps hls.js from filling such gaps.
      const hlsConfig = { maxAudioFramesDrift: 8 };
      if (live) hlsConfig.liveSyncDurationCount = 3;
      else if (startAt > 0) hlsConfig.startPosition = startAt;
      hls = new window.Hls(hlsConfig);
      hls.on(window.Hls.Events.ERROR, (_event, data) => {
        if (!data) return;
        // Non-fatal errors are retried by hls.js; keep them in the console for triage.
        console.warn("[watch] hls.js error" + (data.fatal ? " (fatal)" : ""), data.details, data);
        if (data.fatal) onError(describeHlsError(data), data);
        else {
          lastHlsError = describeHlsError(data);
          recentErrors.push(lastHlsError);
          if (recentErrors.length > 3) recentErrors.shift();
        }
      });
      hls.loadSource(hlsUrl);
      hls.attachMedia(video);
    } else if (native) {
      video.src = hlsUrl;
      // Only a playlist the browser plays itself can be handed to a TV.
      if (!live) watchRemote(video, adapter);
    } else {
      // No way to play HLS here; report once the caller has installed us.
      Promise.resolve().then(() => onError("这个浏览器不支持 HLS 播放"));
    }
    return adapter;
  }

  // ---- AirPlay / Remote Playback API (Safari, iOS; Chrome on Android) ----
  // The <video> keeps playing "through" the TV: currentTime, play() and pause()
  // still work, so the vod adapter stays in charge; only the sync policy changes.

  function remotePlaying(video) {
    if (video.remote && video.remote.state === "connected") return true;
    return !!video.webkitCurrentPlaybackTargetIsWireless;
  }

  // Opens the system picker; it is also the only way to stop (pick "iPhone" again).
  function promptRemote(video) {
    if (video.remote && typeof video.remote.prompt === "function") {
      return video.remote.prompt().catch(() => {});
    }
    if (typeof video.webkitShowPlaybackTargetPicker === "function") video.webkitShowPlaybackTargetPicker();
    return Promise.resolve();
  }

  function watchRemote(video, adapter) {
    const onChange = () => { if (player === adapter) onRemoteChange(adapter); };
    const setAvailable = (v) => {
      if (adapter.remoteAvailable === v) return;
      adapter.remoteAvailable = v;
      if (player === adapter) renderCastButton();
    };
    if (video.remote && typeof video.remote.watchAvailability === "function") {
      video.remote.watchAvailability((v) => setAvailable(!!v))
        // NotSupportedError: this browser can't tell in advance; show the button anyway.
        .catch(() => setAvailable(true));
      for (const ev of ["connecting", "connect", "disconnect"]) video.remote.addEventListener(ev, onChange);
    } else if (typeof video.webkitShowPlaybackTargetPicker === "function") {
      video.addEventListener("webkitplaybacktargetavailabilitychanged", (e) => {
        setAvailable(e.availability === "available");
      });
    }
    video.addEventListener("webkitcurrentplaybacktargetiswirelesschanged", onChange);
  }

  let wasRemote = false;
  function onRemoteChange(adapter) {
    const now = adapter.remote();
    if (now !== wasRemote) {
      wasRemote = now;
      lastRemoteSeek = -Infinity;
      if (now) toast("正在投屏到电视");
    }
    renderCastButton();
    syncTick();
  }

  // ---- Chromecast: the receiver plays the playlist, we only steer it ----
  // Volume is the TV's own: on connect we take its level instead of pushing
  // ours, so a page at 100% never blasts the living room.
  function createCastPlayer(video) {
    const C = window.WatchCast;
    const url = new URL(video.hls, location.href).href;
    let loading = true;
    let cancelled = false;
    const adapter = {
      source: "vod",
      ready: false,
      failed: false,
      failMsg: CAST_FAILED_MSG,
      cast: true,
      remote: () => true,
      busy: () => loading || C.player.isBuffering(),
      getTime: () => C.player.getTime(),
      getDuration: () => C.player.getDuration(),
      isPaused: () => C.player.isPaused(),
      play: () => C.player.play(),
      pause: () => C.player.pause(),
      seek: (t) => C.player.seek(t),
      getRate: () => 1,
      setRate: () => {},
      setVolume: (v, m) => C.player.setVolume(v, m),
      destroy: () => { cancelled = true; },
    };
    (async () => {
      let fmp4 = false;
      try {
        // The receiver wants to know the segment container; our playlist says.
        const text = await (await fetch(video.hls, { cache: "no-store" })).text();
        fmp4 = text.includes("#EXT-X-MAP");
      } catch { /* let the receiver guess */ }
      if (cancelled) return;
      try {
        await C.load({
          url, title: video.title, fmp4,
          startTime: room ? expectedPosition(room) : 0,
          autoplay: !!(room && room.playing),
        });
      } catch {
        if (cancelled) return;
        // The receiver refused the playlist (codec, CORS on the CDN…): drop the
        // session; its end event brings the local player back.
        adapter.failed = true;
        setStageMessage(CAST_FAILED_MSG);
        toast(CAST_FAILED_MSG);
        C.stop();
        return;
      }
      if (cancelled) return;
      loading = false;
      adapter.ready = true;
      const v = C.player.getVolume();
      volume = v.level;
      muted = v.muted;
      applyVolume();
      wasRemote = true;
      lastRemoteSeek = -Infinity;
      onPlayerReady(adapter);
    })();
    return adapter;
  }

  function castConnected() {
    return !!(window.WatchCast && window.WatchCast.connected());
  }

  // A Cast session came or went (user picked a TV, TV stopped, auto-rejoin on reload).
  function onCastSession(connected) {
    if (connected) {
      if (ended || !room) return;  // onState builds the cast player once a state arrives
      if (!isVod()) {
        window.WatchCast.stop();
        toast(CAST_ONLY_VOD_MSG);
        return;
      }
      started = true;              // the TV needs no tap to start
      ui.start.hidden = true;
      buildPlayer(room.video);
    } else {
      if (player && player.cast) {
        toast(CAST_STOPPED_MSG);
        if (room && !ended) buildPlayer(room.video);
      }
      wasRemote = false;
      renderCastButton();
    }
  }

  // ---- why a player failed, in words the viewer (and whoever reads the server
  // log) can act on: which step, the HTTP status, the host, then the raw code.

  // The URL whose request failed. For key errors that is the key's URL (from
  // the response, or the fragment's decrypt data), not the fragment's.
  function errorUrl(data) {
    const resp = data.response || {};
    const frag = data.frag || {};
    if (/key/i.test(String(data.details || ""))) {
      return resp.url || (frag.decryptdata && frag.decryptdata.uri) || data.url || "";
    }
    return frag.url || resp.url || data.url || "";
  }

  function sameOrigin(url) {
    try { return new URL(url, location.href).origin === location.origin; } catch { return false; }
  }

  function describeHlsError(data) {
    const details = String(data.details || data.type || "unknown");
    const resp = data.response || {};
    const code = typeof resp.code === "number" ? resp.code : null;
    const url = errorUrl(data);
    const step = /manifest|level|playlist/i.test(details) ? "播放列表"
      : /key/i.test(details) ? "密钥" : /frag/i.test(details) ? "片段" : details;
    let why = "";
    if (data.type === "networkError") {
      if (/timeout/i.test(details)) why = "超时";
      else if (code === null || code === 0) why = "请求被拦截或连不上（跨域 CORS、网络或广告拦截器）";
      else why = `HTTP ${code}`;
    } else if (data.type === "mediaError") {
      why = /parsing|demux|fragParsing/i.test(details) ? "内容不是有效的视频片段" : "无法解码";
    } else if (data.type === "muxError") {
      why = "转封装失败";
    } else if (data.error && data.error.message) {
      why = String(data.error.message);
    }
    return `${step} ${why}`.trim() + hostSuffix(url) + ` [${details}]`;
  }

  function describeDashError(e) {
    const err = e && e.error;
    if (!err) return "";
    if (typeof err === "string") return err;
    return [err.code, err.message].filter(Boolean).join(" ");
  }

  function describeMediaError(err) {
    if (!err) return "";
    const names = { 1: "加载被中止", 2: "网络错误", 3: "解码失败", 4: "格式不支持" };
    return (names[err.code] || `MediaError ${err.code}`) + (err.message ? `：${err.message}` : "");
  }

  function hostSuffix(url) {
    try { return url ? ` · ${new URL(url, location.href).host}` : ""; } catch { return ""; }
  }

  // Shows "<msg>：<reason>" on the stage, logs it, and sends it to the server
  // as `report` (with the player mode and browser) so it lands in the server
  // log with the room and video. Never changes room state; others are not told.
  // Returns true when the host's page asked the server for the next line
  // instead (the failure is still logged); false when it is final.
  function failPlayer(msg, reason, srcUrl, hostCanSwitch, mode) {
    const text = reason ? `${msg}：${reason}` : msg;
    console.error("[watch] " + text, srcUrl || "", mode || "");
    send({ type: "report", detail: text, url: String(srcUrl || "").slice(0, 300),
           env: `${mode || "?"}; ${navigator.userAgent}`.slice(0, 300) });
    const switching = hostCanSwitch && tryAutoSwitch(reason);
    // Stays under 正在准备… while the switch is pending; shown if the server
    // answers that no other line can play.
    setStageMessage(text + failHint(hostCanSwitch, switching));
    renderStartButton();
    return switching;
  }

  function failHint(hostCanSwitch, switching) {
    if (!hostCanSwitch || !me.isHost) return "";
    if (switching) return "\n正在自动换下一个来源…";
    const v = room && room.video;
    const count = v ? Number(v.line_count) || 0 : 0;
    if (v && autoSwitch.episode === episodeId(v) && count > 1 && autoSwitch.tried.length >= count) {
      return "\n已自动试过全部来源，都放不出来";
    }
    return "\n房主可以在 🔑 面板里「换一个片源」";
  }

  // Titled segments (variety shows) sit at a different index on every line, so
  // the server names the episode; numbered shows fall back to the index.
  function episodeId(v) {
    return v.episode_id != null ? String(v.episode_id) : String(v.episode);
  }

  function tryAutoSwitch(reason) {
    const v = room && room.video;
    if (!me.isHost || !v || v.source !== "vod" || preparing) return false;
    const count = Number(v.line_count) || 0;
    if (count <= 1) return false;
    if (autoSwitch.episode !== episodeId(v)) autoSwitch = { episode: episodeId(v), tried: [] };
    const line = Number(v.line) || 0;
    if (autoSwitch.tried.includes(line)) return false;    // the server came back around: give up
    autoSwitch.tried.push(line);
    if (autoSwitch.tried.length >= count) return false;
    send({ type: "next_line" });
    startPreparing();
    toast(`来源${line + 1}在你这边放不出来（${reason}），自动换下一个（${autoSwitch.tried.length}/${count}）`);
    return true;
  }

  function createYouTubePlayer(videoId, version, onReady) {
    const mount = document.createElement("div");
    ui.host.appendChild(mount);
    // -1 unstarted, 0 ended, 1 playing, 2 paused, 3 buffering, 5 cued
    const notStarted = () => { const s = adapter.yt.getPlayerState(); return s === -1 || s === 5; };
    let cuedAt = null;      // startSeconds of the last cueVideoById
    let playCheck = null;   // timer that detects a silently refused playVideo()
    const adapter = {
      source: "youtube",
      ready: false,
      yt: null,
      getTime: () => {
        if (!adapter.ready) return 0;
        if (cuedAt !== null && notStarted()) return cuedAt;
        return adapter.yt.getCurrentTime() || 0;
      },
      getDuration: () => (adapter.ready ? adapter.yt.getDuration() || 0 : 0),
      isPaused: () => { const s = adapter.yt.getPlayerState(); return s !== 1 && s !== 3; },
      isBuffering: () => adapter.ready && adapter.yt.getPlayerState() === 3,
      play: () => {
        adapter.yt.playVideo();
        // Outside a user gesture (e.g. iOS) playVideo() can be refused silently,
        // leaving the player unstarted/cued. Then ask for a tap again.
        if (playCheck) return;
        playCheck = setTimeout(() => {
          playCheck = null;
          if (player === adapter && room && room.playing && notStarted()) showStartOverlay();
        }, 2000);
      },
      pause: () => adapter.yt.pauseVideo(),
      seek: (t, opts) => {
        // seekTo on an unstarted/cued player starts playback; cue instead when
        // the room is paused.
        if (opts && opts.keepPaused && notStarted()) {
          cuedAt = t;
          adapter.yt.cueVideoById({ videoId, startSeconds: t });
        } else {
          cuedAt = null;
          adapter.yt.seekTo(t, true);
        }
      },
      getRate: () => adapter.yt.getPlaybackRate(),
      setRate: (r) => { if (adapter.yt.getPlaybackRate() !== r) adapter.yt.setPlaybackRate(r); },
      setVolume: (v, m) => {
        if (!adapter.ready) return;
        adapter.yt.setVolume(Math.round(v * 100));
        if (m) adapter.yt.mute(); else adapter.yt.unMute();
      },
      destroy: () => {
        clearTimeout(playCheck);
        try { if (adapter.yt) adapter.yt.destroy(); } catch { /* ignore */ }
        mount.remove();
        ui.host.textContent = "";
      },
    };
    adapter.yt = new window.YT.Player(mount, {
      videoId,
      width: "100%",
      height: "100%",
      playerVars: { controls: 0, disablekb: 1, playsinline: 1, rel: 0, fs: 0, iv_load_policy: 3, modestbranding: 1 },
      events: {
        onReady: () => { adapter.ready = true; onReady(adapter); maybeReportDuration(adapter, version); },
        onStateChange: () => maybeReportDuration(adapter, version),
      },
    });
    return adapter;
  }

  function maybeReportDuration(adapter, version) {
    if (!room || room.video.version !== version || room.video.duration != null) return;
    // The server only accepts `duration` from the host or someone with control.
    if (!me.canControl || durationSentFor === version) return;
    const value = adapter.getDuration();
    if (!(value > 0)) return;
    durationSentFor = version;
    send({ type: "duration", value });
  }

  function destroyPlayer() {
    buildToken++;
    if (player) player.destroy();
    player = null;
    playerVersion = null;
    ui.host.textContent = "";
    renderPip();
  }

  async function buildPlayer(video) {
    // AirPlay and picture in picture are bound to the <video> element: for the
    // next episode swap the playlist instead of the element, or the TV would
    // drop the session / the PiP window would close (iOS: often while the page
    // is in the background, where nobody can press the button again).
    if (video.source === "vod" && player && player.source === "vod" && player.native
        && !player.failed && (player.remote() || inPip(player.video)) && !castConnected()) {
      buildToken++;
      playerVersion = video.version;
      player.load(video.hls);
      lastRemoteSeek = -Infinity;
      syncTick();
      return;
    }
    destroyPlayer();
    const token = buildToken;
    playerVersion = video.version;
    stall.active = false;
    lastAnchor = -Infinity;
    lastTick = null;
    ui.syncBtn.hidden = true;
    liveWasPlaying = false;
    liveEdgePending = false;
    resetStallCheck();
    setStageMessage("加载中…");
    renderStartButton();
    if (castConnected() && video.source !== "vod") {
      window.WatchCast.stop();
      toast(CAST_ONLY_VOD_MSG);
    }
    try {
      if (video.source === "bilibili") {
        await loadScript(DASH_SRC);
        if (token !== buildToken) return;
        player = createBiliPlayer(video.mpd);
        onPlayerReady(player);
      } else if (video.source === "vod" && castConnected()) {
        player = createCastPlayer(video);   // reports ready itself once the TV accepted
        renderCastButton();
      } else if (video.source === "vod" || video.source === "tv") {
        // Prefer hls.js (MSE) wherever it works: browsers that claim native HLS
        // (Android Chrome, some TVs) often fail on real streams with a bare
        // "format not supported". Native is only for browsers without MSE
        // (iPhone Safari), when the hls.js script cannot be loaded, or Safari
        // playing vod (native keeps AirPlay possible; see createVodPlayer).
        try {
          await loadScript(HLS_SRC);
        } catch (err) {
          if (!document.createElement("video").canPlayType(HLS_MIME)) throw err;
        }
        if (token !== buildToken) return;
        player = createVodPlayer(video.hls, video.source === "tv",
                                 video.source === "vod" && room ? expectedPosition(room) : 0);
        onPlayerReady(player);
      } else if (video.source === "youtube") {
        await loadYouTubeApi();
        if (token !== buildToken) return;
        player = createYouTubePlayer(video.id, video.version, (p) => {
          if (token === buildToken) onPlayerReady(p);
        });
      } else {
        setStageMessage("不支持的视频来源");
      }
    } catch (err) {
      if (token !== buildToken) return;
      playerVersion = null; // allow a retry on the next state
      setStageMessage("播放器加载失败");
      toast("播放器加载失败，刷新页面试试");
    }
  }

  function onPlayerReady(p) {
    p.setVolume(volume, muted);
    setStageMessage("");
    renderStartButton();
    renderCastButton();
    renderPip();
    syncTick();
  }

  // ---------------------------------------------------------------- UI

  function setStageMessage(text) {
    stageText = text;
    renderStageMessage();
  }

  function renderStageMessage() {
    // While a Cast session plays, the stage is empty: say where the picture went.
    const casting = player && player.cast && !player.failed
      ? `正在投屏到 ${window.WatchCast.deviceName() || "电视"}` : "";
    const text = preparing ? PREPARING_MSG : stageText || casting;
    ui.stageMsg.textContent = text;
    ui.stageMsg.hidden = !text;
  }

  // 📺 button: shown when a TV can be reached (Cast device on the network, or
  // an AirPlay target); lit while casting.
  function renderCastButton() {
    const casting = isRemote();
    const C = window.WatchCast;
    const reachable = isVod() && !ended && ((C && C.available) || !!(player && player.remoteAvailable));
    ui.cast.hidden = !(reachable || casting);
    ui.cast.classList.toggle("on", casting);
    const label = casting ? "停止投屏" : "投屏";
    ui.cast.setAttribute("aria-label", label);
    ui.cast.title = label;
    renderStageMessage();
  }

  // Shown on the stage from a vod switch request until ANY state or error
  // arrives (the server may drop a request silently, e.g. when auto-next won),
  // or until the timeout.
  function startPreparing() {
    preparing = true;
    clearTimeout(preparingTimer);
    preparingTimer = setTimeout(stopPreparing, PREPARING_TIMEOUT_MS);
    renderStageMessage();
    renderVodPanel();
    renderTvPanel();
    renderQueue();
  }

  function stopPreparing() {
    clearTimeout(preparingTimer);
    preparingTimer = null;
    if (!preparing) return;
    preparing = false;
    renderStageMessage();
    renderVodPanel();
    renderTvPanel();
    renderQueue();
  }

  function showStartOverlay() {
    started = false;
    ui.start.hidden = ended;
    renderStartButton();
    renderBigPlay();
  }

  // The big glass play button in the middle of a paused picture: the same
  // action as the small one, only for someone who may control.
  function renderBigPlay() {
    const can = me.canControl && !ended && !!room;
    ui.bigPlay.hidden = !(can && started && !room.playing);
  }

  // ---- floating panels (选集 / 片单 / 权限): one open at a time ----
  function setPanel(which) {
    const ep = which === "ep" && !ui.epBtn.hidden;
    const perm = which === "perm" && !ui.permBtn.hidden;
    const queue = which === "queue" && !ui.queueBtn.hidden;
    ui.epPanel.hidden = !ep;
    ui.panel.hidden = !perm;
    ui.queuePanel.hidden = !queue;
    ui.epBtn.setAttribute("aria-expanded", String(ep));
    ui.permBtn.setAttribute("aria-expanded", String(perm));
    ui.queueBtn.setAttribute("aria-expanded", String(queue));
    // the player gives way: left for the side panel (wide), up for the panel below (narrow)
    ui.row.classList.toggle("side-open", ep || perm || queue);
    if (ep) {
      // remote users land on the current episode, not back on the button
      const cur = ui.episodes.querySelector(".ep.current") || ui.vodPanel.querySelector("button:not([disabled])");
      if (cur && !ui.vodPanel.hidden) {
        cur.focus({ preventScroll: true });
        cur.scrollIntoView({ block: "nearest" });
      }
    }
    touch();
  }

  // ---- overlay controls fade out while a video plays and nobody touches anything ----
  // Wide layout only (the narrow one has the controls below the picture). They
  // stay clickable while faded; a touch tap on them only brings them back.
  const IDLE_MS = 3000;
  let idleTimer = null;
  let wokeAt = -1e9;
  function overlayLayout() {
    return !window.matchMedia || window.matchMedia("(min-width: 721px)").matches;
  }
  function touch() {
    ui.stageWrap.classList.remove("idle");
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => {
      const busy = !started || ended || !room || !room.playing || seeking
        || !ui.epPanel.hidden || !ui.panel.hidden || !ui.queuePanel.hidden || !overlayLayout();
      if (!busy) ui.stageWrap.classList.add("idle");
    }, IDLE_MS);
  }

  // The start tap must reach a ready player so play() runs inside the gesture.
  function renderStartButton() {
    const ready = !!(player && player.ready);
    const failed = !!(player && player.failed);
    ui.start.disabled = !ready;
    ui.start.classList.toggle("failed", failed);
    ui.start.textContent = ready ? "点击开始观看" : failed ? player.failMsg || UNPLAYABLE_MSG : "加载中…";
  }

  function formatTime(sec) {
    if (!Number.isFinite(sec) || sec < 0) sec = 0;
    sec = Math.floor(sec);
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = String(sec % 60).padStart(2, "0");
    return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
  }

  function currentDuration() {
    const d = room && room.video && room.video.duration;
    if (d) return d;
    if (isVod() || isLive()) return 0; // vod: only the server's value; live: none
    return player && player.ready ? player.getDuration() : 0;
  }

  function currentPosition() {
    if (player && player.ready && started) return player.getTime();
    return room ? expectedPosition(room) : 0;
  }

  function setRangeFill(input, fraction) {
    input.style.setProperty("--pct", `${Math.min(100, Math.max(0, fraction * 100))}%`);
  }

  function renderProgress() {
    if (isLive()) return;
    const dur = currentDuration();
    if (seeking) {
      const pos = (ui.seek.value / 1000) * dur;
      ui.time.textContent = `${formatTime(pos)} / ${formatTime(dur)}`;
      setRangeFill(ui.seek, ui.seek.value / 1000);
      return;
    }
    const pos = currentPosition();
    const frac = dur ? pos / dur : 0;
    ui.seek.value = String(Math.round(frac * 1000));
    setRangeFill(ui.seek, frac);
    ui.time.textContent = `${formatTime(pos)} / ${formatTime(dur)}`;
  }

  function renderControls() {
    renderPip();
    const can = me.canControl && !ended && !!room;
    ui.play.disabled = !can;
    ui.seek.disabled = !can;
    const live = isLive();
    ui.seek.hidden = live;
    ui.time.hidden = live;
    ui.liveBadge.hidden = !live;
    const playing = room && room.playing;
    ui.play.classList.toggle("playing", !!playing);
    ui.play.setAttribute("aria-label", playing ? "暂停" : "播放");
    ui.me.textContent = me.name ? `ID：「${me.name}」` : "";
    const hostUi = me.isHost && !ended;
    ui.permBtn.hidden = !hostUi;
    ui.epBtn.hidden = !(hostUi && (isVod() || live));
    ui.epLabel.textContent = live ? "换源" : "选集";
    if (ui.permBtn.hidden && !ui.panel.hidden) setPanel(null);
    if (ui.epBtn.hidden && !ui.epPanel.hidden) setPanel(null);
    // 片单: whoever can add (control + search) sees it; everyone else only once something is queued
    ui.queueBtn.hidden = ended || !room || !((me.canControl && searchOn) || queueItems.length > 0);
    ui.queueLabel.textContent = queueItems.length ? `片单 ${queueItems.length}` : "片单";
    if (ui.queueBtn.hidden && !ui.queuePanel.hidden) setPanel(null);
    renderQueue();
    ui.conn.hidden = connected || ended;
    ui.status.classList.toggle("offline", !connected && !ended);
    renderBigPlay();
    touch();
    ui.bsBtn.hidden = ended || !room;
    if (ui.bsBtn.hidden) ui.bsPanel.hidden = true;
    renderResume();
    renderVodPanel();
    renderCastButton();
    renderTvPanel();
  }

  // ---- 在电视上看: QR code + room code for a TV browser (joins as a viewer) ----
  // The QR carries the plain viewer link, never the host key.
  function openBigScreen() {
    if (!/^[a-z0-9]{1,12}$/.test(roomId)) return;
    const url = `${location.origin}/r/${roomId}`;
    ui.bsHost.textContent = location.host;
    ui.bsCode.textContent = roomId;
    ui.qr.textContent = "";
    ui.bsPanel.hidden = false;
    ui.bsClose.focus();
    loadScript(QR_SRC).then(() => {
      if (ui.bsPanel.hidden) return;
      const qr = window.qrcode(0, "M");
      qr.addData(url);
      qr.make();
      ui.qr.innerHTML = qr.createSvgTag({ cellSize: 4, margin: 0, scalable: true });
    }).catch(() => { ui.qr.textContent = url; });
  }

  ui.bsBtn.addEventListener("click", openBigScreen);
  ui.bsClose.addEventListener("click", () => { ui.bsPanel.hidden = true; });
  ui.bsPanel.addEventListener("click", (e) => { if (e.target === ui.bsPanel) ui.bsPanel.hidden = true; });
  // ---- TV remote / keyboard ----
  // TV browsers rarely move focus with the arrow keys themselves, so a long
  // episode list could not be reached with a remote. Arrows move focus to the
  // nearest visible control in that direction (focusing an episode scrolls the
  // list to it); OK/Enter presses it. With nothing focused, ←/→ seek 10 s for
  // whoever may control and OK plays/pauses. Back/Esc closes an open panel.
  // Channel ± and the media next/previous keys change episode (host only).
  const NAV_SEL = "button, input[type=range], input[type=search]";
  const BACK_CODES = new Set([461, 10009]);   // LG webOS, Samsung Tizen "back"
  const SEEK_STEP = 10;

  function navTargets() {
    const scope = ui.bsPanel.hidden ? document : ui.bsPanel;
    return Array.from(scope.querySelectorAll(NAV_SEL)).filter((el) => {
      if (el.disabled) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    });
  }

  function moveFocus(dir) {
    const list = navTargets();
    const from = document.activeElement;
    if (!from || !list.includes(from)) {
      const first = [ui.start, ui.epBtn, ui.play, ...list].find((el) => list.includes(el));
      if (first) first.focus();
      return !!first;
    }
    const a = from.getBoundingClientRect();
    const ax = a.left + a.width / 2, ay = a.top + a.height / 2;
    let best = null, bestScore = Infinity;
    for (const el of list) {
      if (el === from) continue;
      const b = el.getBoundingClientRect();
      const dx = b.left + b.width / 2 - ax, dy = b.top + b.height / 2 - ay;
      const along = dir === "left" ? -dx : dir === "right" ? dx : dir === "up" ? -dy : dy;
      const across = dir === "left" || dir === "right" ? dy : dx;
      if (along <= 1) continue;
      const score = along + Math.abs(across) * 2;   // prefer what is straight ahead
      if (score < bestScore) { bestScore = score; best = el; }
    }
    if (best) {
      best.focus();
      best.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
    return !!best;
  }

  function stepSeek(delta) {
    if (!me.canControl || !room || isLive()) return false;
    const dur = currentDuration();
    let pos = currentPosition() + delta;
    if (dur) pos = Math.min(pos, dur);
    sendControl("seek", Math.max(0, pos));
    toast(delta < 0 ? `后退 ${-delta} 秒` : `前进 ${delta} 秒`);
    return true;
  }

  function stepEpisode(delta) {
    if (!me.isHost || !isVod() || preparing) return false;
    const v = room.video;
    const count = Array.isArray(v.episodes) ? v.episodes.length : Number(v.episode_count) || 0;
    const index = Number(v.episode) + delta;
    if (!(index >= 0 && index < count)) return false;
    send({ type: "episode", index });
    startPreparing();
    return true;
  }
  ui.epPrev.addEventListener("click", () => stepEpisode(-1));
  ui.epNext.addEventListener("click", () => stepEpisode(1));

  document.addEventListener("keydown", (e) => {
    if (e.altKey || e.ctrlKey || e.metaKey) return;
    const t = e.target;
    if (t && ((t.tagName === "INPUT" && t.type !== "range") || t.tagName === "TEXTAREA" || t.isContentEditable)) {
      // a TV remote has no other way out of the search box
      if (t === ui.qInput && (e.key === "ArrowUp" || e.key === "ArrowDown") && moveFocus(e.key === "ArrowUp" ? "up" : "down")) {
        e.preventDefault();
      }
      return;
    }
    const back = e.key === "Escape" || e.key === "GoBack" || e.key === "BrowserBack" || BACK_CODES.has(e.keyCode);
    if (back) {
      const open = !ui.bsPanel.hidden || !ui.epPanel.hidden || !ui.panel.hidden || !ui.queuePanel.hidden
        || !ui.tvPrompt.hidden;
      hideTvPrompt();
      ui.bsPanel.hidden = true;
      setPanel(null);
      if (open && e.key !== "Escape") e.preventDefault();   // stay on the page: only the panel closes
      return;
    }
    const onBody = !t || t === document.body || t === document.documentElement;
    const dir = { ArrowLeft: "left", ArrowRight: "right", ArrowUp: "up", ArrowDown: "down" }[e.key];
    if (dir) {
      const sideways = dir === "left" || dir === "right";
      if (t === ui.volume && sideways) return;                          // the slider's own steps
      if ((t === ui.seek || onBody) && sideways && stepSeek(dir === "left" ? -SEEK_STEP : SEEK_STEP)) {
        e.preventDefault();
        return;
      }
      if (moveFocus(dir)) e.preventDefault();
      return;
    }
    if (e.key === "Enter" && onBody && me.canControl && room) {
      e.preventDefault();
      togglePlay();
      return;
    }
    const ep = { ChannelUp: 1, ChannelDown: -1, MediaTrackNext: 1, MediaTrackPrevious: -1 }[e.key];
    if (ep && stepEpisode(ep)) e.preventDefault();
  });

  function isVod() {
    return !!(room && room.video && room.video.source === "vod");
  }

  function isLive() {
    return !!(room && room.video && room.video.source === "tv");
  }

  // "上次一起看到…": hidden when the room is already at the snapshot.
  // Dismissing is per snapshot and per device: a later snapshot (another
  // episode or position) shows the line again.
  const RESUME_KEY = `watch_resume_dismissed:${roomId}`;
  let resumeDismissed = null;
  try { resumeDismissed = localStorage.getItem(RESUME_KEY); } catch { /* private mode etc. */ }
  function resumeSignature(r) {
    return `${Math.round(Number(r.position) || 0)}|${r.text || ""}`;
  }

  function renderResume() {
    const r = room && room.resume;
    const atSnapshot = r && isVod() && room.video.episode === r.episode
      && Math.abs(expectedPosition(room) - r.position) < RESUME_NEAR;
    const dismissed = !!r && resumeDismissed === resumeSignature(r);
    ui.resume.hidden = !r || ended || atSnapshot || isLive() || dismissed;
    if (ui.resume.hidden) return;   // keep the content while it fades out
    ui.resume.textContent = "";
    const text = String(r.text || "");
    if (me.canControl) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "resume-btn";
      btn.textContent = text;
      btn.addEventListener("click", () => {
        send({ type: "resume" });
        if (room && room.video.episode !== r.episode) startPreparing();
      });
      ui.resume.appendChild(btn);
    } else {
      const label = document.createElement("span");
      label.className = "resume-text";
      label.textContent = text;
      ui.resume.appendChild(label);
    }
    const close = document.createElement("button");
    close.type = "button";
    close.className = "resume-x";
    close.title = "不再提示";
    close.setAttribute("aria-label", "关闭「上次一起看到」的提示");
    close.addEventListener("click", () => {
      resumeDismissed = resumeSignature(r);
      try { localStorage.setItem(RESUME_KEY, resumeDismissed); } catch { /* same */ }
      renderResume();
    });
    ui.resume.appendChild(close);
  }

  // Host-only episode list and source switch inside the 🔑 panel.
  function renderVodPanel() {
    const vod = me.isHost && !ended && isVod();
    ui.vodPanel.hidden = !vod;
    if (!vod) return;
    const v = room.video;
    // Numbered shows get a grid of numbers. Titled segments ("第3期上",
    // "沉浸版…") get one button per segment with the source's own label; that
    // list belongs to the current line, so it is rebuilt when the line changes.
    const names = Array.isArray(v.episodes) ? v.episodes : null;
    const count = names ? names.length : Number(v.episode_count) || 0;
    const key = names ? `${v.id}\n${v.line}\n${names.join("\n")}` : `${v.id}\n${count}`;
    if (key !== episodesKey) {
      episodesKey = key;
      ui.episodes.textContent = "";
      ui.episodes.classList.toggle("titled", !!names);
      for (let i = 0; i < count; i++) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "ep";
        const name = names ? String(names[i]) : `第 ${i + 1} 集`;
        btn.textContent = names ? name : String(i + 1);
        btn.title = name;
        btn.setAttribute("aria-label", name);
        btn.addEventListener("click", () => {
          if (preparing) return;
          send({ type: "episode", index: i });
          startPreparing();
        });
        ui.episodes.appendChild(btn);
      }
    }
    const shown = `${key}\n${v.episode}`;
    Array.from(ui.episodes.children).forEach((btn, i) => {
      const current = i === v.episode;
      btn.classList.toggle("current", current);
      if (current) btn.setAttribute("aria-current", "true"); else btn.removeAttribute("aria-current");
      btn.disabled = preparing;
      if (current && names && shown !== episodesShown) btn.scrollIntoView({ block: "nearest" });
    });
    episodesShown = shown;
    ui.epPrev.disabled = preparing || !(v.episode > 0);
    ui.epNext.disabled = preparing || !(v.episode + 1 < count);
    // Sources are numbered, never named: viewers should not see which site a stream comes from.
    ui.lineLabel.textContent = `来源${(Number(v.line) || 0) + 1}（共 ${v.line_count || 0} 个）`;
    ui.nextLine.disabled = preparing || (Number(v.line_count) || 0) <= 1;
  }

  function paintDot(dot, m) {
    dot.className = "dot" + (m.health ? ` ${m.health}` : "");
    dot.title = m.health ? m.health_note || "" : "还不知道";
  }

  // Rows are kept per member id and only updated: rebuilding them on every
  // `members` message would make a switch or a health dot jump in one frame
  // instead of easing (the transitions in player.css need the same element).
  function syncRows(map, list, parent, create, update) {
    const seen = new Set();
    for (const m of list) {
      const key = String(m.id);
      seen.add(key);
      let row = map.get(key);
      if (!row) {
        row = create();
        map.set(key, row);
        parent.appendChild(row.el);
      }
      row.m = m;
      update(row, m);
    }
    for (const [key, row] of map) {
      if (seen.has(key)) continue;
      row.el.remove();
      map.delete(key);
    }
  }

  // Everyone in the room, with a health dot each (host marked with a crown).
  const peopleRows = new Map();
  function renderPeople(members) {
    syncRows(peopleRows, members, ui.people, () => {
      const el = document.createElement("span");
      el.className = "person";
      const dot = document.createElement("span");
      const name = document.createElement("span");
      const mark = document.createElement("span");
      mark.className = "host-mark";
      mark.title = "房主";
      mark.setAttribute("role", "img");
      mark.setAttribute("aria-label", "房主");
      el.append(dot, name, mark);
      return { el, dot, name, mark, m: null };
    }, (row, m) => {
      paintDot(row.dot, m);
      row.name.textContent = (m.tv ? "📺 " : "") + m.name;
      row.mark.hidden = !m.is_host;
      row.el.title = m.health ? m.health_note || "" : "还不知道";
    });
  }

  // ---- 片单: search a show (controllers), switch to it now (host) or queue it ----
  function qButton(label, onClick, opts) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "line-btn" + (opts && opts.icon ? " q-icon" : "");
    b.textContent = label;
    if (opts && opts.aria) b.setAttribute("aria-label", opts.aria);
    if (opts && opts.title) b.title = opts.title;
    b.disabled = !!(opts && opts.disabled);
    b.addEventListener("click", onClick);
    return b;
  }

  function qRow(title, meta, buttons) {
    const li = document.createElement("li");
    const text = document.createElement("span");
    text.className = "q-text";
    const t = document.createElement("span");
    t.className = "q-title";
    t.textContent = title;
    const m = document.createElement("span");
    m.className = "q-meta";
    m.textContent = meta;
    text.append(t, m);
    li.append(text, ...buttons);
    return li;
  }

  function showMeta(x) {
    const parts = [];
    if (x.year) parts.push(String(x.year));
    if (x.episodes > 1) parts.push(`${x.episodes} 集`);
    return parts;
  }

  function switchNow(msg) {
    if (preparing) return;
    send(msg);
    startPreparing();
  }

  // Rebuilt on every render; keeps focus on the same row/button so a TV remote
  // does not get thrown back to the top of the list.
  function keepFocus(list, build) {
    const a = document.activeElement;
    const rows = Array.from(list.children);
    const row = a && list.contains(a) ? rows.indexOf(a.closest("li")) : -1;
    const col = row >= 0 ? Array.from(rows[row].querySelectorAll("button")).indexOf(a) : -1;
    list.textContent = "";
    build();
    if (row >= 0) {
      const r = list.children[Math.min(row, list.children.length - 1)];
      const btns = r ? r.querySelectorAll("button") : [];
      const target = btns[Math.min(col, btns.length - 1)];
      if (target) target.focus({ preventScroll: true });
    }
  }

  let queueShown = null;
  function renderQueue() {
    const can = me.canControl && searchOn && !ended;
    ui.qForm.hidden = !can;
    ui.qGo.disabled = searching;
    ui.qEmpty.hidden = queueItems.length > 0;
    // only rebuild when something on it changed (a rebuild under the pointer can eat a click)
    const sig = JSON.stringify([can, me.isHost, ended, preparing, searchResults, queueItems]);
    if (sig === queueShown) return;
    queueShown = sig;
    keepFocus(ui.qResults, () => {
      if (!can) return;
      searchResults.forEach((r, i) => {
        const meta = showMeta(r);
        if (r.type_name) meta.push(String(r.type_name));
        if (r.seen) meta.push(String(r.seen));
        const btns = [qButton("加入片单", () => send({ type: "queue_add", index: i }))];
        if (me.isHost) btns.push(qButton("现在放", () => switchNow({ type: "switch_show", index: i }), { disabled: preparing }));
        ui.qResults.appendChild(qRow(String(r.title || ""), meta.join(" · "), btns));
      });
    });
    keepFocus(ui.qItems, () => {
      queueItems.forEach((q, i) => {
        const meta = showMeta(q);
        if (q.by) meta.push(`${q.by} 加的`);
        const btns = [];
        if (me.isHost && !ended) {
          btns.push(qButton("现在放", () => switchNow({ type: "queue_play", id: q.id }), { disabled: preparing }));
          btns.push(qButton("↑", () => send({ type: "queue_move", id: q.id, delta: -1 }),
            { icon: true, aria: `${q.title} 往前`, title: "往前", disabled: i === 0 }));
          btns.push(qButton("↓", () => send({ type: "queue_move", id: q.id, delta: 1 }),
            { icon: true, aria: `${q.title} 往后`, title: "往后", disabled: i === queueItems.length - 1 }));
          btns.push(qButton("✕", () => send({ type: "queue_remove", id: q.id }),
            { icon: true, aria: `从片单删掉 ${q.title}`, title: "删掉" }));
        }
        ui.qItems.appendChild(qRow(`${i + 1}. ${q.title}`, meta.join(" · "), btns));
      });
    });
  }

  function onSearchResults(msg) {
    searching = false;
    searchResults = Array.isArray(msg.results) ? msg.results : [];
    const err = msg.error ? String(msg.error) : "";
    ui.qStatus.hidden = !(err || !searchResults.length);
    ui.qStatus.textContent = err || `没搜到「${msg.query || ""}」`;
    renderQueue();
    const first = ui.qResults.querySelector("button");
    if (first && document.activeElement === ui.qInput) first.focus({ preventScroll: true });
  }

  ui.qForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const q = ui.qInput.value.trim();
    if (!q || searching) return;
    searching = true;
    ui.qStatus.hidden = false;
    ui.qStatus.textContent = "搜索中…";
    renderQueue();
    send({ type: "search", query: q });
    // the server drops a search sent while one is running; never stay stuck on 搜索中…
    setTimeout(() => { if (searching) { searching = false; ui.qStatus.textContent = "搜索超时，再试一次"; renderQueue(); } }, 20000);
  });

  // Host-only source switch for live TV, inside the 🔑 panel.
  function renderTvPanel() {
    const tv = me.isHost && !ended && isLive();
    ui.tvPanel.hidden = !tv;
    if (!tv) return;
    const count = Number(room.video.line_count) || 0;
    const index = Number(room.video.line) || 0;
    ui.tvLineLabel.textContent = `直播源：第 ${index + 1} 个（共 ${count} 个）`;
    ui.tvNext.disabled = preparing || count <= 1;
  }

  const memberRows = new Map();
  let membersEmpty = null;
  function renderMembers(members) {
    members = members.filter((m) => !m.is_host);
    if (!membersEmpty) {
      membersEmpty = document.createElement("li");
      membersEmpty.className = "empty";
      membersEmpty.textContent = "还没有其他人";
      ui.members.appendChild(membersEmpty);
    }
    membersEmpty.hidden = members.length > 0;
    syncRows(memberRows, members, ui.members, () => {
      const el = document.createElement("li");
      const name = document.createElement("span");
      name.className = "name";
      const dot = document.createElement("span");
      const label = document.createElement("span");
      name.append(dot, label);
      const sw = document.createElement("button");
      sw.type = "button";
      sw.className = "switch";
      sw.setAttribute("role", "switch");   // the knob is drawn (and eased) by player.css
      // Hand the host role over. The server keeps the old host's control
      // permission, so this is not a way to lose the room.
      const crown = document.createElement("button");
      crown.type = "button";
      crown.className = "make-host";       // crown icon: player.css
      crown.title = "设为房主";
      const row = { el, dot, label, sw, crown, m: null };
      sw.addEventListener("click", () => {
        send({ type: "grant", target: row.m.id, allowed: !row.m.can_control });
      });
      crown.addEventListener("click", () => {
        if (window.confirm(`把房主交给「${row.m.name}」？你会保留控制播放的权限。`)) {
          send({ type: "transfer", target: row.m.id });
        }
      });
      el.append(name, crown, sw);
      return row;
    }, (row, m) => {
      paintDot(row.dot, m);
      row.label.textContent = (m.tv ? "📺 " : "") + m.name;
      row.sw.setAttribute("aria-checked", String(!!m.can_control));
      row.sw.setAttribute("aria-label", `${m.name} 控制播放`);
      row.crown.setAttribute("aria-label", `把房主交给 ${m.name}`);
    });
  }

  let toastTimer = null;
  function toast(text, opts) {
    ui.toast.textContent = text;
    ui.toast.classList.toggle("info", !!(opts && opts.info));
    ui.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { ui.toast.hidden = true; }, (opts && opts.ms) || TOAST_MS);
  }

  function showEnded() {
    ended = true;
    stopPreparing();
    ui.syncBtn.hidden = true;
    if (castConnected()) window.WatchCast.stop();
    destroyPlayer();
    ui.start.hidden = true;
    setStageMessage(tvPaired ? "房间已结束，马上回到等待页" : "房间已结束");
    renderControls();
    tvGoHome();
  }

  // ---------------------------------------------------------------- user actions
  // These are the ONLY places that send `control`.

  function sendControl(action, position, opts) {
    if (!me.canControl || !room) return;
    if (isLive()) {
      if (action === "seek") return;   // the server refuses it anyway
      position = 0;
    }
    const auto = !!(opts && opts.auto);
    send({ type: "control", action, position, auto });
    // Apply optimistically; the server's broadcast `state` confirms it. A rejected
    // control gets a fresh `state` sent back to us only, which snaps us back.
    room = { ...room, playing: action === "play" ? true : action === "pause" ? false : room.playing,
             position, server_time: serverNow(), auto };
    snapPending = true;
    renderControls();
    syncTick();
  }

  function togglePlay() {
    if (!room) return;
    const pos = currentPosition();
    sendControl(room.playing ? "pause" : "play", pos);
  }
  ui.play.addEventListener("click", togglePlay);
  ui.bigPlay.addEventListener("click", togglePlay);

  ui.seek.addEventListener("input", () => { seeking = true; touch(); renderProgress(); });
  ui.seek.addEventListener("change", () => {
    seeking = false;
    const dur = currentDuration();
    if (dur) sendControl("seek", (ui.seek.value / 1000) * dur);
    renderProgress();
  });

  function applyVolume() {
    ui.volume.value = String(Math.round(volume * 100));
    setRangeFill(ui.volume, muted ? 0 : volume);
    ui.mute.classList.toggle("muted", muted || volume === 0);
    ui.mute.setAttribute("aria-label", muted || volume === 0 ? "取消静音" : "静音");
    if (player && player.ready) player.setVolume(volume, muted);
  }
  ui.volume.addEventListener("input", () => {
    volume = ui.volume.value / 100;
    muted = volume === 0;
    applyVolume();
  });
  ui.mute.addEventListener("click", () => {
    muted = !muted;
    if (!muted && volume === 0) volume = 1;
    applyVolume();
  });

  ui.fs.addEventListener("click", () => {
    const el = ui.row;   // the whole row, so the side panels work in fullscreen too
    const fsEl = document.fullscreenElement || document.webkitFullscreenElement;
    if (fsEl) {
      (document.exitFullscreen || document.webkitExitFullscreen).call(document);
    } else if (el.requestFullscreen) {
      el.requestFullscreen().catch(() => {});
    } else if (el.webkitRequestFullscreen) {
      el.webkitRequestFullscreen();
    } else if (player && player.video && player.video.webkitEnterFullscreen) {
      player.video.webkitEnterFullscreen(); // iOS Safari
    }
  });

  // Chromecast first (its picker also lists AirPlay-less TVs); otherwise the
  // system AirPlay picker, which is where an AirPlay session is ended too.
  ui.cast.addEventListener("click", () => {
    const C = window.WatchCast;
    if (player && player.cast) { C.stop(); return; }
    if (C && C.available && !isRemote()) {
      C.request().catch(() => {});  // cancelled picker: nothing to do
      return;
    }
    if (player && player.promptRemote) player.promptRemote();
  });

  // ---------------------------------------------------------------- picture in picture
  // Only for our own <video> players (bilibili, vod, tv); YouTube's iframe
  // manages its own. iOS Safari uses the webkit presentation-mode API, other
  // browsers the standard one. Play/pause pressed in the system PiP window is
  // local only, like any other local action: the next sync puts it back.

  function pipVideo() {
    return player && player.video ? player.video : null;
  }

  function webkitPip(video) {
    return typeof video.webkitSetPresentationMode === "function"
      && typeof video.webkitSupportsPresentationMode === "function"
      && video.webkitSupportsPresentationMode("picture-in-picture");
  }

  function pipSupported(video) {
    return webkitPip(video) || (!!document.pictureInPictureEnabled
      && typeof video.requestPictureInPicture === "function" && !video.disablePictureInPicture);
  }

  function inPip(video) {
    return document.pictureInPictureElement === video || video.webkitPresentationMode === "picture-in-picture";
  }

  function renderPip() {
    const video = pipVideo();
    ui.pip.hidden = ended || !(video && pipSupported(video));
    const on = !!video && inPip(video);
    ui.pip.classList.toggle("on", on);
    ui.pip.setAttribute("aria-pressed", on ? "true" : "false");
    const label = on ? "退出小窗" : "小窗播放";
    ui.pip.setAttribute("aria-label", label);
    ui.pip.title = label;
  }

  ui.pip.addEventListener("click", () => {
    const video = pipVideo();
    if (!video) return;
    const failed = () => toast("这个浏览器暂时不能小窗播放");
    try {
      if (webkitPip(video)) {
        video.webkitSetPresentationMode(inPip(video) ? "inline" : "picture-in-picture");
      } else if (document.pictureInPictureElement === video) {
        document.exitPictureInPicture().catch(() => {});
      } else {
        video.requestPictureInPicture().catch(failed);
      }
    } catch { failed(); }
  });
  // These events don't bubble: listen in the capture phase on the player host.
  for (const ev of ["enterpictureinpicture", "leavepictureinpicture", "webkitpresentationmodechanged"]) {
    ui.host.addEventListener(ev, renderPip, true);
  }

  ui.start.addEventListener("click", () => {
    if (!player || !player.ready) return; // button is disabled until ready anyway
    started = true;
    ui.start.hidden = true;
    // Call play inside the click handler so the browser counts it as a gesture.
    if (player.live) {
      if (room && room.playing) {
        liveWasPlaying = true;
        liveEdgePending = !player.seekLive();
        player.play();
      }
    } else if (room && room.playing) {
      if (clockReady()) seekTo(expectedPosition(room));
      player.play();
    } else if (room) {
      seekTo(expectedPosition(room), { keepPaused: true });
    }
    renderBigPlay();
    touch();
    syncTick();
  });

  ui.permBtn.addEventListener("click", () => setPanel(ui.panel.hidden ? "perm" : null));
  ui.epBtn.addEventListener("click", () => setPanel(ui.epPanel.hidden ? "ep" : null));
  ui.queueBtn.addEventListener("click", () => {
    setPanel(ui.queuePanel.hidden ? "queue" : null);
    if (!ui.queuePanel.hidden && !ui.qForm.hidden && !searchResults.length) ui.qInput.focus({ preventScroll: true });
  });
  ui.shield.addEventListener("click", () => setPanel(null));

  // ---- the control bar can be put away by hand; remembered on this device ----
  const DOCK_KEY = "watch_dock_hidden";
  function setDockHidden(on, remember) {
    ui.dock.hidden = on;
    ui.dockShow.hidden = !on;
    if (remember) {
      try { localStorage.setItem(DOCK_KEY, on ? "1" : ""); } catch { /* private mode etc. */ }
    }
    touch();
  }
  ui.dockHide.addEventListener("click", () => { setDockHidden(true, true); ui.dockShow.focus(); });
  ui.dockShow.addEventListener("click", () => { setDockHidden(false, true); ui.dockHide.focus(); });
  try { if (localStorage.getItem(DOCK_KEY) === "1") setDockHidden(true, false); } catch { /* same */ }

  // Any sign of life brings the overlay controls back.
  for (const type of ["pointermove", "pointerdown", "keydown", "touchstart", "focusin"]) {
    document.addEventListener(type, touch, { passive: true });
  }
  // A touch tap that lands on a faded-out control only wakes the controls.
  ui.stageWrap.addEventListener("pointerdown", (e) => {
    if (e.pointerType === "touch" && ui.stageWrap.classList.contains("idle")) wokeAt = performance.now();
  }, true);
  ui.stageWrap.addEventListener("click", (e) => {
    if (performance.now() - wokeAt > 700) return;
    wokeAt = -1e9;
    e.stopPropagation();
    e.preventDefault();
  }, true);

  ui.nextLine.addEventListener("click", () => {
    if (preparing) return;
    send({ type: "next_line" });
    startPreparing();
  });

  ui.syncBtn.addEventListener("click", () => {
    if (!started || !room || !player || !player.ready || isLive()) return;
    snapPending = true;   // like a room change: jump now, even mid-buffering
    syncTick();
  });

  ui.stallBtn.addEventListener("click", () => {
    const now = performance.now();
    const v = room && room.video;
    stallBtnMuteUntil = now + 60000;
    ui.stallBtn.hidden = true;
    if (me.isHost) {
      if (preparing) return;
      send({ type: "next_line" });
      startPreparing();
      return;
    }
    const line = v && v.source === "vod" ? `来源${(Number(v.line) || 0) + 1}` : "";
    send({ type: "stall", detail: [healthNote(lastDrift, now), line].filter(Boolean).join("，") });
    toast("已报告给房主");
  });

  ui.tvNext.addEventListener("click", () => {
    if (preparing) return;
    send({ type: "tv_next" });
    startPreparing();
  });

  // ---------------------------------------------------------------- WebSocket

  function send(msg) {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(msg));
  }

  function connect() {
    if (ended) return;
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    try {
      ws = new WebSocket(`${proto}//${location.host}/ws/${roomId}`);
    } catch {
      scheduleReconnect();
      return;
    }
    ws.addEventListener("open", () => {
      send({ type: "hello", viewer_id: viewerId || null, key: hostKey || null, tv: tvGet(TV_PAIRED_KEY) === "1" });
    });
    ws.addEventListener("message", (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg && typeof msg.type === "string") handleMessage(msg);
    });
    ws.addEventListener("close", onSocketClosed);
  }

  function onSocketClosed() {
    connected = false;
    clearInterval(pingTimer);
    pingTimer = null;
    ws = null;
    renderControls();
    scheduleReconnect();
  }

  function scheduleReconnect() {
    if (ended || reconnectTimer) return;
    reconnectTimer = setTimeout(() => { reconnectTimer = null; connect(); }, RECONNECT_MS);
  }

  function sendPing() { send({ type: "ping", t: performance.now() }); }

  function handleMessage(msg) {
    switch (msg.type) {
      case "welcome": {
        connected = true;
        viewerId = msg.viewer_id;
        saveViewerId(viewerId);
        me = { name: msg.name, isHost: !!msg.is_host, canControl: !!msg.can_control };
        searchOn = !!msg.search;
        if (hostKey && location.search) {
          const url = new URL(location.href);
          url.searchParams.delete("k");
          history.replaceState(null, "", url.pathname + url.search + url.hash);
        }
        sendPing();
        clearInterval(pingTimer);
        pingTimer = setInterval(sendPing, PING_MS);
        renderControls();
        updateMediaSession();
        break;
      }
      case "pong":
        addClockSample(msg.t, msg.server_time);
        break;
      case "state":
        onState(msg);
        break;
      case "you":
        me = { ...me, isHost: !!msg.is_host, canControl: !!msg.can_control };
        renderControls();
        updateMediaSession();
        break;
      case "members": {
        const list = Array.isArray(msg.members) ? msg.members : [];
        lastMembers = list;
        renderMembers(list);
        renderPeople(list);
        break;
      }
      case "queue":
        queueItems = Array.isArray(msg.items) ? msg.items : [];
        renderControls();
        break;
      case "search_results":
        onSearchResults(msg);
        break;
      case "notice":
        toast(String(msg.message || ""));
        break;
      case "notice":
        toast(String(msg.message || ""), { info: true, ms: NOTICE_MS });
        break;
      case "error":
        stopPreparing();
        toast(String(msg.message || "出错了") + (msg.detail ? `（${msg.detail}）` : ""));
        revertOptimistic();
        break;
      case "ended":
        showEnded();
        break;
      case "blocked":
        showBlocked(msg);
        break;
    }
  }

  // 地区不在放行名单：服务器只发这一条就断开。不重连，不建播放器；把编号给用户看，方便找管理员对照。
  function showBlocked(msg) {
    ended = true;
    stopPreparing();
    destroyPlayer();
    ui.start.hidden = true;
    const id = msg.id ? String(msg.id) : "";
    setStageMessage(String(msg.message || "你所在的地区暂时不能观看") + (id ? `\n访客编号：${id}` : ""));
    renderControls();
    ui.me.textContent = id ? `房间 ${roomId} · 访客编号 ${id}` : `房间 ${roomId}`;
    ui.title.textContent = "一起看 · 地区受限";
    document.title = "一起看 · 地区受限";
  }

  function revertOptimistic() {
    if (!serverState || room === serverState) return;
    room = serverState;
    snapPending = true;
    renderControls();
    syncTick();
  }

  function onState(msg) {
    stopPreparing();
    if (ended || !msg.video) return;
    const prev = room;
    const firstState = prev === null;
    room = msg;
    serverState = msg;
    // The server sends state when the playback or video changed, and again on
    // every (re)connect. Follow it at once only if the room really moved from
    // what we were already following (so a reconnect alone never jumps anyone),
    // and not for the host re-anchoring the room after its own stall (`auto`):
    // then a viewer only drifts a little and gets the 同步 button.
    const newVideo = msg.video.version !== playerVersion;
    const moved = firstState || newVideo || prev.playing !== msg.playing
      || Math.abs(expectedPosition(prev) - expectedPosition(msg)) > HARD_DRIFT;
    if (moved && (!msg.auto || firstState || newVideo)) snapPending = true;
    const title = msg.video.title || "";
    ui.title.textContent = title;
    document.title = title ? `${title} · 一起看` : "一起看";
    // The Cast SDK is only worth loading once there is something castable.
    if (msg.video.source === "vod" && window.WatchCast) window.WatchCast.init();
    if (msg.video.version !== playerVersion) buildPlayer(msg.video);
    if (firstState && !started) ui.start.hidden = false;
    renderControls();
    syncTick();
    updateMediaSession();
  }

  // ---------------------------------------------------------------- lock-screen controls
  // Media Session follows the room permissions: play/pause reuse the page's own
  // send path (togglePlay -> sendControl); seeking is never offered on the lock screen.
  let mediaSessionTitle = null;
  function updateMediaSession() {
    if (!("mediaSession" in navigator)) return;
    const ms = navigator.mediaSession;
    try {
      const title = (room && room.video && room.video.title) || "";
      if (title && title !== mediaSessionTitle && typeof MediaMetadata === "function") {
        ms.metadata = new MediaMetadata({ title, artist: "一起看" });
        mediaSessionTitle = title;
      }
    } catch (e) { /* ignore */ }
    // A null handler falls back to the browser default (Safari would play/pause the
    // element locally), so "disabled" is a no-op handler.
    const noop = () => {};
    const handlers = {
      play: me.canControl ? () => { if (room && !room.playing) togglePlay(); } : noop,
      pause: me.canControl ? () => { if (room && room.playing) togglePlay(); } : noop,
      seekbackward: noop, seekforward: noop, seekto: noop,
    };
    for (const [action, fn] of Object.entries(handlers)) {
      try { ms.setActionHandler(action, fn); } catch (e) { /* unsupported action */ }
    }
  }

  // ---------------------------------------------------------------- 绑定的电视
  // 首页（join.html）配对过的电视：localStorage 里有设备令牌。在房间里也每隔几秒问一次 /device，
  // 电视绑的频道里开了新房间：这里只剩电视（没有手机、电脑在看）就跳过去；还有人在看就弹一条问「去看 / 留在这里」。
  // 每个新房间只处理一次（跳过去记 FOLLOWED_KEY，和首页共用；问过记 PROMPTED_KEY）。房间结束了回首页，
  // 首页在频道里开着好几个房间时列出来让人选。
  const TV_TOKEN_KEY = "watchTvDevice";
  const TV_FOLLOWED_KEY = "watchTvFollowed";
  const TV_PROMPTED_KEY = "watchTvPrompted";
  const TV_PROMPT_MS = 30000;
  const TV_PAIRED_KEY = "watchTvPaired";   // 首页和这里都会写；hello 里据此报 tv（自动交房主时电视排最后）
  const TV_POLL_MS = 5000;
  const TV_HOME_MS = 5000;
  let tvPaired = false;
  let tvHomeTimer = null;
  let lastMembers = null;     // null = 还没收到 members：先别判断这里有没有人在看
  let tvPromptTarget = null;
  let tvPromptTimer = null;

  function othersWatching() {
    return !!lastMembers && lastMembers.some((m) => !m.tv);
  }
  function showTvPrompt(target) {
    tvPromptTarget = target.id;
    ui.tvPromptText.textContent = `又开了一个房间：${target.live ? "📺 " : ""}${target.title || target.id}`;
    ui.tvPrompt.hidden = false;
    ui.tvPromptGo.focus({ preventScroll: true });
    clearTimeout(tvPromptTimer);
    tvPromptTimer = setTimeout(hideTvPrompt, TV_PROMPT_MS);
  }
  function hideTvPrompt() {
    clearTimeout(tvPromptTimer);
    ui.tvPrompt.hidden = true;
    tvPromptTarget = null;
  }
  ui.tvPromptGo.addEventListener("click", () => {
    const id = tvPromptTarget;
    hideTvPrompt();
    if (!id) return;
    tvSet(TV_FOLLOWED_KEY, id);
    location.href = `/r/${encodeURIComponent(id)}`;
  });
  ui.tvPromptStay.addEventListener("click", hideTvPrompt);
  function tvGet(k) { try { return localStorage.getItem(k); } catch { return null; } }
  function tvSet(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode */ } }
  async function tvPoll() {
    const token = tvGet(TV_TOKEN_KEY);
    if (!token) return;
    try {
      const resp = await fetch("/device", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ device: token }), cache: "no-store" });
      if (resp.ok) {
        const r = await resp.json();
        tvPaired = !!r.paired;
        tvSet(TV_PAIRED_KEY, tvPaired ? "1" : "");
        const rooms = !r.paired ? [] : Array.isArray(r.rooms) ? r.rooms : r.room ? [r.room] : [];
        const newest = rooms.length && typeof rooms[0].id === "string" ? rooms[0] : null;
        if (newest && newest.id === roomId) tvSet(TV_FOLLOWED_KEY, roomId);
        else if (newest && newest.id !== tvGet(TV_FOLLOWED_KEY) && newest.id !== tvGet(TV_PROMPTED_KEY)
                 && (ended || lastMembers)) {
          if (ended || !othersWatching()) {
            tvSet(TV_FOLLOWED_KEY, newest.id);
            location.href = `/r/${encodeURIComponent(newest.id)}`;
            return;
          }
          tvSet(TV_PROMPTED_KEY, newest.id);
          showTvPrompt(newest);
        }
        if (tvPromptTarget && !rooms.some((x) => x.id === tvPromptTarget)) hideTvPrompt();   // 那个房间已经结束了
        if (ended && tvPaired && !tvHomeTimer) tvGoHome();
      }
    } catch { /* offline: next time */ }
    setTimeout(tvPoll, TV_POLL_MS);
  }
  function tvGoHome() {
    if (!tvPaired || tvHomeTimer) return;
    tvHomeTimer = setTimeout(() => { location.href = "/"; }, TV_HOME_MS);
  }

  // ---------------------------------------------------------------- boot

  if (window.WatchCast) {
    window.WatchCast.on("available", renderCastButton);
    window.WatchCast.on("session", onCastSession);
  }
  ui.roomCode.textContent = roomId;
  applyVolume();
  renderControls();
  renderStartButton();
  setInterval(syncTick, SYNC_MS);
  setInterval(renderProgress, 250);
  connect();
  tvPoll();
})();

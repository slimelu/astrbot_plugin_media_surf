(function () {
  "use strict";

  /* ───────────────────── Constants & Defaults ───────────────────── */

  const PLATFORM_ITEMS = {
    bilibili: "B站", xiaohongshu: "小红书", douyin: "抖音", kuaishou: "快手",
    channels: "视频号", wechat: "公众号", zhihu: "知乎", weibo: "微博", tieba: "贴吧",
    youtube: "YouTube", tiktok: "TikTok", x: "X", reddit: "Reddit",
  };
  const EXTRA_SETTINGS = {
    public_persona: { mode: "name", persona_id: "", custom_prompt: "" },
    douyin_surf: { enabled: false, share_enabled: false, rounds_per_day: 2, per_round_limit: 3, min_gap_minutes: 150 },
    xhs_surf: { xhs_surf_enabled: false, xhs_surf_daily_rounds: 3, xhs_surf_min_gap_minutes: 240,
      xhs_surf_max_notes_per_round: 2, xhs_surf_keywords: "", xhs_surf_share_min_score: 7.8 },
    hot_topics: { enabled: false, share_enabled: false },
    share_gate: { daily_limit: 4, qq_video_card: true, route_mode: "active_recent" },
  };

  const SOURCE_SWITCHES = [
    { key: "source_rcmd", label: "首页推荐" },
    { key: "source_following", label: "关注动态流" },
    { key: "source_search", label: "关键词搜索" },
    { key: "source_popular", label: "热门排行" },
    { key: "chat_topics", label: "从最近 24 小时的聊天中提取话题" },
  ];

  const STRATEGY_OPTIONS = [
    {
      value: "auto_funnel",
      title: "优先读字幕（推荐）",
      desc: "先读字幕，缺少字幕或需要看画面时再提取关键帧",
    },
    {
      value: "always_visual",
      title: "全部抽帧深看",
      desc: "每部入选视频都执行 关键帧提取与画面分析，视觉细节最全",
    },
    {
      value: "subtitle_only",
      title: "仅字幕轻读不抽帧",
      desc: "仅依赖字幕与语音转写理解内容，不触发视频下载与故事板视觉调用，极度省流",
    },
  ];

  const EVIDENCE_BADGE = {
    "visual+audio": { text: "画面+字幕", cls: "ev-visual-audio" },
    visual_only: { text: "仅画面", cls: "ev-visual-only" },
    audio_only: { text: "仅字幕", cls: "ev-audio-only" },
    metadata_only: { text: "仅简介", cls: "ev-metadata-only" },
  };

  const ACTION_LABELS = {
    like: { text: "赞", cls: "" },
    favorite: { text: "藏", cls: "is-fav" },
    follow: { text: "关", cls: "" },
    comment: { text: "评", cls: "is-comment" },
    reply: { text: "追评", cls: "is-comment" },
    share: { text: "推主人", cls: "is-share" },
  };

  const TIEBA_STATUS_META = {
    verified_public: { label: "公开可见", pill: "pill-ok", dot: "is-ok" },
    sent: { label: "待检查可见性", pill: "pill-tieba", dot: "is-pending" },
    shadowbanned: { label: "疑似暗吞", pill: "pill-warn", dot: "is-warn" },
    rejected: { label: "接口拒收", pill: "pill-danger", dot: "is-danger" },
    unknown: { label: "状态未知", pill: "pill-muted", dot: "" },
  };

  const TIEBA_AUTH_META = {
    ok: { label: "已登录", pill: "pill-ok", dot: "is-ok" },
    unconfigured: { label: "未登录", pill: "pill-muted", dot: "is-warn" },
    expired: { label: "登录过期", pill: "pill-danger", dot: "is-danger" },
    unknown: { label: "待核实", pill: "pill-warn", dot: "is-warn" },
  };

  const TIEBA_FILTERS = [
    ["all", "全部"],
    ["new_thread", "新主题帖"],
    ["reply", "回主楼"],
    ["sub_reply", "楼中楼"],
    ["recommended", "已推主人"],
    ["drawn", "含自绘图"],
    ["abnormal", "异常"],
  ];

  // 60+ 贴吧官方黄豆表情映射
  const TIEBA_EMOTICON_BASE = "https://tb2.bdstatic.com/tb/editor/images/client/image_emoticon";
  const TIEBA_EMOTICONS = new Map(
    (
      "呵呵 哈哈 吐舌 啊 酷 怒 开心 汗 泪 黑线 鄙视 不高兴 真棒 钱 疑问 阴险 吐 咦 委屈 花心 " +
      "呼~ 笑眼 冷 太开心 滑稽 勉强 狂汗 乖 睡觉 惊哭 哼 惊讶 喷 爱心 心碎 玫瑰 礼物 彩虹 " +
      "星星月亮 太阳 钱币 灯泡 茶杯 蛋糕 音乐 haha 胜利 大拇指 弱 OK"
    )
      .split(" ")
      .map((name, idx) => [name, idx + 1])
  );
  for (const [name, id] of Object.entries({
    小乖: 66,
    捂嘴笑: 67,
    你懂的: 68,
    what: 69,
    酸爽: 70,
    呀咩爹: 71,
    笑哭: 72,
    挖鼻: 73,
    犀利: 74,
    小红脸: 75,
    懒得理: 76,
    暗中观察: 85,
    吃瓜: 86,
    困成狗: 90,
    微微一笑: 91,
    托腮: 92,
    摊手: 93,
    生气: 31,
    笑尿: 72,
    doge: 90,
    斜眼笑: 25,
    赞: 48,
  })) {
    TIEBA_EMOTICONS.set(name, id);
  }

  const QUICK_EMOTICONS = ["滑稽", "吃瓜", "暗中观察", "笑哭", "捂嘴笑", "乖", "摊手", "泪", "真棒", "托腮"];

  const DEFAULT_MEDIA = {
    video_visual_provider_id: "",
    vision_provider_id: "",
    video_stt_provider_id: "",
    enable_bcut: false,
    short_video_threshold_sec: 60,
    storyboard_timeout_sec: 60,
    processing_timeout: 90,
    disabled_platforms: [],
    access_mode: "blacklist",
    group_list: [],
  };

  const DEFAULT_SURF = {
    enabled: false,
    provider_id: "",
    enable_decision_model: true,
    decision_model: "",
    decision_provider_id: "",
    popular_max_candidates: 5,
    watch_provider_id: "",
    comment_provider_id: "",
    search_provider_id: "",
    service_tier: "default",
    reasoning_effort: "medium",
    sleep_start: "23:00",
    sleep_end: "08:30",
    companion_quiet: true,
    schedule_mode: "companion",
    manual_times: "09:30, 14:00, 20:00",
    rounds_per_day: 4,
    min_gap_minutes: 120,
    per_round_limit: 5,
    daily_watch_limit: 20,
    strategy: "auto_funnel",
    frame_limit: 8,
    max_duration_minutes: 35,
    source_rcmd: true,
    source_following: true,
    source_search: true,
    source_popular: true,
    chat_topics: false,
    chat_groups: [],
    favorite_folder_id: "",
    special_follow_uids: [],
    like_enabled: false,
    like_min_score: 6.0,
    like_daily_limit: 20,
    favorite_enabled: false,
    favorite_min_score: 8.0,
    favorite_daily_limit: 10,
    follow_enabled: false,
    follow_min_score: 9.5,
    follow_daily_limit: 5,
    comment_enabled: false,
    comment_min_score: 8.0,
    comment_daily_limit: 12,
    verify_enabled: true,
    reply_enabled: false,
    reply_interval_minutes: 30,
    reply_daily_limit: 20,
    dynamic_enabled: false,
    dynamic_start: "18:00",
    dynamic_end: "22:30",
    dynamic_daily_limit: 1,
    pm_enabled: false,
    pm_interval_minutes: 30,
    pm_peer_daily_limit: 3,
    pm_daily_limit: 15,
    pm_block_links: true,
    share_enabled: false,
    share_min_score: 8.5,
    share_daily_limit: 3,
    watchlist_callback_enabled: false,
    owner_umo: "",
    owner_user_id: "",
    owner_umo_configured: false,
    owner_user_id_configured: false,
    prefer_tags: [],
    avoid_tags: [],
    explore_seeds: [],
    blocked_words: [],
    blocked_uids: [],
    extra_prompt: "",
  };

  const DEFAULT_TIEBA = {
    enabled: false,
    share_enabled: false,
    ENABLE_SIGN: false,
    ENABLE_LIKE: false,
    ENABLE_ROAM: false,
    ROAM_MAX_ACTIVE_BARS: 6,
    ROAM_DAILY_REPLY_LIMIT: 12,
    ROAM_DAILY_LIKE_LIMIT: 15,
    ROAM_BLOCKED_BARS: [],
    ENABLE_REPLY: false,
    schedule_mode: "companion",
    BARS: [],
    READ_ONLY_BARS: [],
    PROVIDER_ID: "",
    PUBLIC_PROVIDER_ID: "",
    EMBEDDING_PROVIDER_ID: "",
    IMAGE_GEN_PROVIDER_ID: "",
    DAILY_DRAW_LIMIT: 12,
    DAILY_MEME_LIMIT: 8,
    DAILY_REPLY_LIMIT: 25,
    ROUND_REPLY_LIMIT: 5,
    THREADS_PER_ROUND: 10,
    PER_THREAD_DAILY_LIMIT: 3,
    PER_USER_DAILY_LIMIT: 3,
    MAX_THREAD_IDLE_DAYS: 10,
    ENABLE_NEW_THREAD: false,
    DAILY_NEW_THREAD_LIMIT: 2,
    RECOMMEND_OWNER_DAILY_LIMIT: 1,
    VERIFY_DELAY_SECONDS: 600,
    BREAKER_MINUTES: 30,
    NOTICE_POLL_MINUTES: 1,
    AUTO_SCHEDULE: false,
    DAILY_ROUNDS_MIN: 6,
    DAILY_ROUNDS_MAX: 8,
    MIN_ROUND_GAP_MINUTES: 45,
    FIXED_ROUND_TIMES: [],
    SLEEP_START: "23:00",
    SLEEP_END: "08:30",
    OWNER_TIEBA_UID: "",

    has_bduss: false,
  };

  /* ───────────────────── Central State ───────────────────── */

  const state = {

    stage: "overview", // overview | bili | tieba | douyin | media | brief
    loadedStages: new Set(),

    // Overview & Clock
    overview: null,
    runtimePulse: null,
    runtimePulseRequest: 0,
    douyin: null,
    selectedClockNodeId: "",
    clockTickTimer: null,
    cooldownTimer: null,
    overviewExtrasRequest: 0,

    // Saved items and the independent RSS draft survive stage changes.
    favorites: [],
    favoritesAvailable: false,
    favoritesRequest: 0,
    favoriteBusy: new Set(),
    brief: null,
    briefRequest: 0,
    dayRequest: 0,
    briefDate: "",
    rssDraft: [],
    rssDirty: false,
    rssSaving: false,
    storage: null,
    cleaning: false,
    mediaRequest: 0,

    // Bilibili stage
    biliTab: "watches", // watches | watchlist | dynamics | verify
    watchQuery: "",
    watchEvidence: "",
    watchMinScore: "",
    watchAction: "",
    expandedWatches: new Set(),
    watchRequest: 0,
    watchFilterKey: "",
    watchOffset: 0,
    watchHasMore: false,
    watchLoading: false,
    watches: [],
    watchlist: [],
    dynamics: { items: [], summary: {} },
    verifyPm: { verifications: [], pms: [], summary: {} },
    biliSubmitting: false,

    // Tieba stage (single DOM)
    tiebaAvailable: true,
    tiebaUnavailableReason: "",
    tiebaOverview: null,
    tiebaTab: "threads", // threads | digests | gallery | bars
    tiebaViewMode: "threads", // threads (按帖盖楼) | actions (时间线)
    tiebaFilter: "all",
    tiebaBarFilter: "",
    tiebaDayFilter: "",
    tiebaSearch: "",
    tiebaThreads: [],
    tiebaThreadsOffset: 0,
    hasMoreTiebaThreads: false,
    tiebaThreadsLoading: false,
    tiebaThreadsRequest: 0,
    tiebaActions: [],
    tiebaActionsOffset: 0,
    tiebaActionsHasMore: false,
    tiebaActionsLoading: false,
    tiebaExpandedThreads: new Set(),
    tiebaExpandedTexts: new Set(),
    tiebaDayFolds: {},
    tiebaHighlightTid: "",
    tiebaDigests: [],
    tiebaDigestsOffset: 0,
    tiebaDigestsHasMore: false,
    tiebaDigestsLoading: false,
    digestBarFilter: "",
    digestDayFilter: "",
    digestSearch: "",
    tiebaGallery: [],
    tiebaGalleryStatus: "idle",
    tiebaGalleryQuota: {},
    tiebaGalleryKind: "",
    tiebaImageCache: new Map(), // drawn_id -> data_url
    tiebaImagePending: new Set(),
    tiebaDeleteArm: "",
    tiebaPeers: [],
    tiebaPeerQuery: "",
    tiebaBarRules: [],
    tiebaBarRuleDrafts: {},
    tiebaBarRuleRefreshing: {},
    tiebaBarRuleSaving: {},
    tiebaQuickBarsDraft: [],
    tiebaQuickBarsSaving: false,
    tiebaSubmitting: false,
    tiebaBreakerTimer: null,

    // Media stage
    mediaDiag: null,
    mediaFeeds: [],
    mediaFilter: "all",
    cacheDeletingRef: "",

    // Novel stage
    novelStageRequest: 0,
    novelDeleteArm: "",
    novelDeleteTimer: null,
    novelBusyKeys: new Set(),
    novelEnabled: true,

    // Settings Drawer
    settingsOpen: false,
    settingsGroup: "schedule", // schedule | routing | bili | tieba | platforms
    configLoaded: false,
    configLoading: null,
    personas: [],
    providers: { chat: [], stt: [] },

    configBaseline: {
      ...clone(EXTRA_SETTINGS),
      media: clone(DEFAULT_MEDIA),
      surf: clone(DEFAULT_SURF),
      tieba: clone(DEFAULT_TIEBA),
    },
    configDraft: {
      ...clone(EXTRA_SETTINGS),
      media: clone(DEFAULT_MEDIA),
      surf: clone(DEFAULT_SURF),
      tieba: clone(DEFAULT_TIEBA),
    },
    tiebaBdussDraft: "",
    dirty: false,
    saving: false,
    refreshCheckMsg: "",

    // Modals & Timers
    pollTimer: null,
    searchTimer: null,
    qr: {
      open: false,
      mode: "bili", // bili | tieba | douyin | xhs
      pollTimer: null,
      countdownTimer: null,
      expiresLeft: 0,
      phase: "idle",

    },
    lightbox: {
      open: false,
      items: [],
      index: 0,
      allowDelete: false,
      deleteArmed: false,
    },
  };

  /* ───────────────────── Utility Helpers ───────────────────── */

  const $ = (id) => document.getElementById(id);

  function clone(val) {
    return JSON.parse(JSON.stringify(val));
  }

  function cssEsc(val) {
    const s = String(val ?? "");
    return window.CSS && typeof window.CSS.escape === "function" ? window.CSS.escape(s) : s.replace(/["\\]/g, "\\$&");
  }

  function esc(val) {
    return String(val ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));
  }

  function metric(value) {
    return value == null || value === "" || value === "—" || value === "--"
      ? '<span class="empty-value">—</span>' : esc(value);
  }

  function num(val, fallback = 0) {
    const n = Number(val);
    return Number.isFinite(n) ? n : fallback;
  }

  function clamp(val, lo, hi) {
    return Math.min(hi, Math.max(lo, val));
  }

  function safeUrl(raw) {
    if (typeof raw !== "string" || raw.length > 4096 || !/^https?:\/\/[^/\\\s?#]/i.test(raw) ||
        /[\x00-\x20\x7f\\<>"'`]/.test(raw)) return "";
    try {
      const url = new URL(raw);
      if (!["https:", "http:"].includes(url.protocol) || !url.hostname || url.username || url.password) return "";
      return url.href;
    } catch {
      return "";
    }
  }

  // Only QR and gallery endpoints return inline, re-encoded raster images.
  function rasterImage(raw) {
    return typeof raw === "string" && raw.length < 16 * 1024 * 1024 &&
      /^data:image\/(?:png|jpeg|webp);base64,[A-Za-z0-9+/]+={0,2}$/.test(raw) ? raw : "";
  }

  function galleryImage(item) {
    return rasterImage(item?.data_url) || rasterImage(item?.thumb_data_url) || safeUrl(item?.url);
  }

  function safeBvid(raw) {
    const s = String(raw || "").trim();
    return /^BV[0-9A-Za-z]{10}$/.test(s) ? s : "";
  }

  function watchPage(value) {
    const page = typeof value === "string" && /^[1-9]\d*$/.test(value) ? Number(value) : value;
    return Number.isSafeInteger(page) && page > 0 ? page : 1;
  }

  function watchKey(row) {
    return `${row.bvid ?? ""}:${watchPage(row.page)}`;
  }

  function safeTid(raw) {
    const s = String(raw ?? "").trim();
    return /^[1-9]\d*$/.test(s) ? s : "";
  }

  function canVisitTieba(tb) {
    return Boolean(tb.schedule?.read_only_bars?.length || (tb.auth_status === "ok" && tb.schedule?.bars?.length));
  }

  function normalizeBarName(name) {
    const text = String(name || "").trim();
    if (!text) return "";
    return text.endsWith("吧") ? text : text + "吧";
  }

  function stripBarSuffix(name) {
    return String(name || "").trim().replace(/吧+$/, "");
  }

  function tiebaBarKey(name) {
    return stripBarSuffix(String(name || "").normalize("NFKC").replace(/\s+/g, "")).toLowerCase();
  }

  function isReadOnlyBar(name, bars = getTiebaData().schedule?.read_only_bars ?? state.configBaseline.tieba.READ_ONLY_BARS) {
    return (bars || []).some((bar) => tiebaBarKey(bar) === tiebaBarKey(name));
  }

  function mergeQuickBars(config, baseline, draft) {
    const removed = baseline.filter((b) => !draft.includes(b));
    const added = draft.filter((b) => !baseline.includes(b));
    if (added.some((b) => isReadOnlyBar(b, config.READ_ONLY_BARS))) {
      throw new Error("该吧已在「只逛不发」名单中，请先移出后再添加为常驻");
    }
    const bars = config.BARS.filter((b) => !removed.includes(b.trim()) || isReadOnlyBar(b, config.READ_ONLY_BARS));
    for (const b of added) {
      if (!bars.some((name) => tiebaBarKey(name) === tiebaBarKey(b))) bars.push(b);
    }
    return bars;
  }

  function toEpochMs(ts) {
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return 0;
    return n < 1e11 ? n * 1000 : n;
  }

  function localDayKey(date) {
    const pad = (v) => String(v).padStart(2, "0");
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
  }

  function formatTs(ts) {
    if (!ts) return "";
    let ms = toEpochMs(ts);
    if (!ms) {
      const parsed = Date.parse(String(ts));
      if (!Number.isFinite(parsed)) return String(ts);
      ms = parsed;
    }
    const d = new Date(ms);
    const now = new Date();
    const pad = (v) => String(v).padStart(2, "0");
    const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    if (d.toDateString() === now.toDateString()) return `今天 ${hm}`;
    const yest = new Date(now);
    yest.setDate(now.getDate() - 1);
    if (d.toDateString() === yest.toDateString()) return `昨天 ${hm}`;
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`;
  }

  function formatDurationCountdown(ms) {
    if (ms <= 0) return "即将恢复";
    const total = Math.ceil(ms / 1000);
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return `剩余 ${h}小时 ${m}分`;
    if (m > 0) return `剩余 ${m}分 ${s}秒`;
    return `剩余 ${s}秒`;
  }

  function formatClockMinute(minute) {
    const m = ((Math.round(minute) % 1440) + 1440) % 1440;
    return `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
  }

  function parseClockToMinute(hhmm) {
    const m = /^(\d{2}):(\d{2})$/.exec(String(hhmm || "").trim());
    if (!m) return null;
    const h = Number(m[1]);
    const min = Number(m[2]);
    if (h > 23 || min > 59) return null;
    return h * 60 + min;
  }

  function renderTiebaText(content) {
    return String(content || "")
      .split(/#\(([^()\r\n]+)\)/g)
      .map((part, idx) => {
        if (idx % 2 === 0) return esc(part);
        const id = TIEBA_EMOTICONS.get(part);
        if (!id) return esc(`#(${part})`);
        const url = `${TIEBA_EMOTICON_BASE}${id}.png`;
        return `<img class="tieba-emoticon" src="${esc(url)}" alt="#(${esc(part)})" title="${esc(part)}" loading="lazy" referrerpolicy="no-referrer" />`;
      })
      .join("");
  }

  function showToast(msg, tone = "info") {
    const el = $("toast");
    if (!el) return;
    el.textContent = String(msg ?? "");
    el.classList.remove("is-ok", "is-warn", "is-error");
    if (tone === "ok" || tone === "warn" || tone === "error") {
      el.classList.add(`is-${tone}`);
    }
    el.classList.add("is-show");
    clearTimeout(el._timer);
    const delay = tone === "error" || tone === "warn" ? 3600 : 2800;
    el._timer = setTimeout(() => el.classList.remove("is-show"), delay);
  }

  function skeletonRows(n = 3) {
    const count = clamp(Math.floor(num(n, 3)), 1, 12);
    let rows = "";
    for (let i = 0; i < count; i += 1) {
      rows +=
        '<div class="sk-row" aria-hidden="true">' +
          '<div class="sk-thumb"></div>' +
          '<div class="sk-col">' +
            '<div class="sk-line is-title"></div>' +
            '<div class="sk-line is-mid"></div>' +
            '<div class="sk-line is-short"></div>' +
          "</div>" +
        "</div>";
    }
    return `<div class="sk-group" role="status" aria-busy="true" aria-label="正在加载">${rows}</div>`;
  }

  function emptyState(message, hint = "", compact = false) {
    const msg = String(message || "暂无内容").trim();
    const sub = String(hint || "").trim();
    return (
      `<div class="empty-state${compact ? " is-compact" : ""}">` +
        `<div class="empty-title">${esc(msg)}</div>` +
        (sub ? `<p>${esc(sub)}</p>` : "") +
      "</div>"
    );
  }

  function isDarkTheme() {
    return document.documentElement.dataset.theme === "dark";
  }

  function updateThemeIcon() {
    const icon = $("themeIcon");
    if (!icon) return;
    const dark = isDarkTheme();
    const btn = $("btnTheme");
    if (btn) {
      const label = dark ? "切换到浅色主题" : "切换到深色主题";
      btn.setAttribute("aria-label", label);
      btn.title = label;
    }
    if (dark) {
      icon.innerHTML =
        '<circle cx="12" cy="12" r="5"></circle>' +
        '<line x1="12" y1="1" x2="12" y2="3"></line><line x1="12" y1="21" x2="12" y2="23"></line>' +
        '<line x1="4.22" y1="4.22" x2="5.64" y2="5.64"></line><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"></line>' +
        '<line x1="1" y1="12" x2="3" y2="12"></line><line x1="21" y1="12" x2="23" y2="12"></line>' +
        '<line x1="4.22" y1="19.78" x2="5.64" y2="18.36"></line><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"></line>';
    } else {
      icon.innerHTML = '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"></path>';
    }
  }

  function getBridge() {
    if (window.parent === window) return null;
    return window.AstrBotPluginView || window.AstrBotPluginPage || null;
  }

  function getDirectToken() {
    try {

      return localStorage.getItem("token") || "";
    } catch {
      return "";
    }
  }

  function canUseDirectHttp() {
    if (window.location.protocol !== "http:" && window.location.protocol !== "https:") return false;
    const sp = new URLSearchParams(window.location.search);
    return sp.get("live") === "1" && Boolean(getDirectToken());
  }

  function unwrap(res) {
    if (res && typeof res === "object") {
      if (res.status === "error" || res.ok === false) {
        throw new Error(res.message || res.error || "接口请求失败");
      }
      if (res.status === "ok" && Object.prototype.hasOwnProperty.call(res, "data")) {
        return res.data;
      }
    }
    return res ?? {};
  }

  /* ───────────────────── Authenticated Fetch / Bridge Wrapper ───────────────────── */

  async function apiGet(path, params) {
    const bridge = getBridge();
    if (bridge) {

      return unwrap(await bridge.apiGet(path, params || {}));
    }
    if (canUseDirectHttp()) {

      const qs = new URLSearchParams();
      Object.entries(params || {}).forEach(([k, v]) => {
        if (v !== undefined && v !== null && v !== "") qs.set(k, String(v));
      });
      const url = `/api/v1/plugins/extensions/astrbot_plugin_media_surf/${path}${qs.toString() ? "?" + qs.toString() : ""}`;
      const headers = {};
      const token = getDirectToken();
      if (token) headers.Authorization = `Bearer ${token}`;
      const resp = await fetch(url, { headers, signal: AbortSignal.timeout(60000), cache: "no-store", redirect: "error" });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data?.message || `HTTP ${resp.status}`);
      return unwrap(data);
    }
    throw new Error("请从 AstrBot 插件管理页打开冲浪工作台");
  }

  async function apiPost(path, body) {
    const bridge = getBridge();
    if (bridge) {

      return unwrap(await bridge.apiPost(path, body || {}));
    }
    if (canUseDirectHttp()) {

      const headers = { "Content-Type": "application/json" };
      const token = getDirectToken();
      if (token) headers.Authorization = `Bearer ${token}`;
      const resp = await fetch(`/api/v1/plugins/extensions/astrbot_plugin_media_surf/${path}`, {
        method: "POST", signal: AbortSignal.timeout(60000), redirect: "error", keepalive: path.endsWith("/qr/cancel"),
        headers,
        body: JSON.stringify(body || {}),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data?.message || `HTTP ${resp.status}`);
      return unwrap(data);
    }
    throw new Error("请先连接 AstrBot 工作台");
  }


  /* ───────────────────── Adaptive Top Bar & Stage Switching ───────────────────── */

  function getTiebaData() {
    return state.tiebaOverview || state.overview?.tieba || {};
  }

  function renderTopbar() {
    const name = state.overview?.persona_name;
    $("workbenchName").textContent = name && name !== "机器人" ? name + " · 冲浪工作台" : "冲浪工作台";
    document.title = $("workbenchName").textContent;
    $("settingsDirtyDot").hidden = !state.dirty;
    $("btnSettings").classList.toggle("is-active", state.settingsOpen);

    document.querySelectorAll(".sw-tab").forEach((btn) => {
      const active = btn.dataset.stage === state.stage;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });

    $("stageOverview").hidden = state.stage !== "overview";
    $("stageBili").hidden = state.stage !== "bili";
    $("stageTieba").hidden = state.stage !== "tieba";
    $("stageDouyin").hidden = state.stage !== "douyin";
    $("stageMedia").hidden = state.stage !== "media";
    $("stageBrief").hidden = state.stage !== "brief";
    if ($("stageNovel")) $("stageNovel").hidden = state.stage !== "novel";

    const ctx = $("topbarContext");
    const ov = state.overview || {};
    const acct = ov.account || {};
    const surf = ov.surf || {};
    const tb = getTiebaData();
    const media = ov.media || {};
    const canBrowse = Boolean(acct.logged_in && surf.enabled);
    const canVisit = canVisitTieba(tb);
    const intro = $("firstSteps");
    const empty = !acct.logged_in && tb.auth_status !== "ok" && !num(surf.today_watched) &&
      !num(tb.today?.reads) && !num(ov.douyin?.total_watched) && !state.watches.length && !state.tiebaThreads.length;
    intro.hidden = !state.overview || !(empty && state.stage === "overview" ||
      !canBrowse && state.stage === "bili" || !canVisit && state.stage === "tieba");
    const isTieba = state.stage === "tieba";
    $("introHeading").textContent = isTieba ? "先选好想逛的贴吧" :
      state.stage === "bili" ? "开始浏览 B 站" : "发一个链接，就能开始";
    $("introHint").textContent = isTieba
      ? "添加「只逛不发」吧名即可匿名逛一轮；如需常驻签到或互动，请先扫码登录并配置常驻贴吧。"
      : "公开链接可以直接发给机器人。要使用「立即刷一轮」，请先扫码登录 B 站，再到设置中开启 B 站冲浪。";
    $("introBili").hidden = isTieba || Boolean(acct.logged_in);
    $("introTieba").hidden = state.stage === "bili" || tb.auth_status === "ok" || !state.tiebaAvailable;
    $("introSettings").dataset.openSettings = isTieba ? "tieba" : "schedule";

    const boltIcon =
      '<svg class="ui-ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
      '<path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z"></path></svg>';

    if (state.stage === "overview") {
      const comp = surf.companion_state || {};
      const rhythmTxt = comp.available
        ? comp.silent ? "睡眠静默中" : comp.busy ? "日程忙碌中" : comp.idle_ready ? "清醒空闲" : "暂缓分享"
        : "独立作息";
      const rhythmDot = comp.available ? (comp.silent ? "is-warn" : comp.idle_ready ? "is-ok" : "") : "";
      const anyBreaker = Boolean(surf.breaker?.active || tb.breaker?.active);
      ctx.innerHTML = `
        <span class="status-pill ctx-secondary" title="陪伴作息联动实时状态">
          <span class="dot ${rhythmDot}"></span><span>${esc(rhythmTxt)}</span>
        </span>
        <button class="status-pill is-clickable" type="button" data-top-act="bili-qr" title="点击扫码登录或换绑 B 站账号">
          <span class="dot ${acct.logged_in ? "is-ok" : "is-warn"}"></span>
          <span>B站<span class="top-account"> ${esc(acct.logged_in ? acct.uname_masked || "已登录" : "未登录")}</span></span>
        </button>
        <button class="status-pill is-clickable" type="button" data-top-act="tieba-qr" title="点击扫码登录或换绑贴吧账号">
          <span class="dot ${tb.auth_status === "ok" ? "is-ok" : "is-warn"}"></span>
          <span>贴吧<span class="top-account"> ${esc(tb.auth_status === "ok" ? tb.account?.name || "已登录" : "未登录")}</span></span>
        </button>
        ${anyBreaker ? `<span class="pill pill-warn ui-ctx-alert">${boltIcon}<span>互动暂停</span></span>` : ""}
        <button class="btn btn-ghost btn-sm" type="button" data-top-act="refresh-overview">刷新</button>
      `;
    } else if (state.stage === "bili") {
      const running = Boolean(surf.running || surf.queued);
      ctx.innerHTML = `
        <button class="status-pill is-clickable" type="button" data-top-act="bili-qr" title="点击扫码登录或换绑 B 站账号">
          <span class="dot ${acct.logged_in ? "is-ok" : "is-warn"}"></span>
          <span class="ui-ctx-text">${esc(acct.logged_in ? acct.uname_masked || "已登录" : "未登录 · 扫码")}</span>
        </button>
        ${surf.enabled === false ? `<span class="status-pill ctx-secondary">定时已暂停</span>` : ""}
        <span class="status-pill ctx-secondary tnum" title="今日看片进度">今日 ${num(surf.today_watched)}/${num(surf.daily_watch_limit, 20)}</span>
        ${surf.breaker?.active ? `<button class="btn btn-warn btn-sm" type="button" data-top-act="bili-reset-breaker">${boltIcon}<span>恢复互动</span></button>` : ""}
        <button class="btn btn-bili btn-sm" type="button" data-top-act="bili-run" ${running || state.biliSubmitting || !acct.logged_in || !surf.enabled ? "disabled" : ""}>
          ${surf.running ? "刷片中…" : surf.queued ? "排队中…" : "立即刷一轮"}
        </button>
      `;
    } else if (state.stage === "brief") {
      ctx.innerHTML = `
        <button class="btn btn-ghost btn-sm ctx-secondary" type="button" data-open-settings="sharing">采集设置</button>
        <button class="btn btn-ghost btn-sm" type="button" data-top-act="brief-refresh">刷新简报</button>
      `;
    } else if (state.stage === "novel") {
      ctx.innerHTML = `
        <button class="btn btn-ghost btn-sm" type="button" data-top-act="novel-refresh">刷新书架</button>
      `;
    } else if (state.stage === "douyin") {
      const dy = state.douyin || ov.douyin;
      const dyDot = dy?.available === false ? "is-danger" : dy?.paused ? "is-warn" : "is-douyin";
      ctx.innerHTML = `
        <span class="status-pill">
          <span class="dot ${dyDot}"></span>
          <span class="ui-ctx-text">${esc(dy?.available === false ? "不可用" : dy?.status || "读取中…")}</span>
        </span>
        <button class="btn btn-ghost btn-sm" type="button" data-top-act="dy-refresh">刷新</button>
      `;
    } else if (state.stage === "tieba") {
      const auth = TIEBA_AUTH_META[tb.auth_status] || TIEBA_AUTH_META.unknown;
      const running = Boolean(tb.round_running);
      const t = tb.today || {};
      ctx.innerHTML = `
        <button class="status-pill is-clickable" type="button" data-top-act="tieba-qr" title="点击扫码登录或换绑贴吧账号">
          <span class="dot ${auth.dot}"></span>
          <span class="ui-ctx-text">${esc(tb.account?.name ? tb.account.name : auth.label)}</span>
        </button>
        <span class="status-pill ctx-secondary tnum" title="今日贴吧回帖上限">回帖 ${num(t.replies)}/${num(t.reply_limit, 25)}</span>
        ${tb.breaker?.active ? `<button class="btn btn-warn btn-sm" type="button" data-top-act="tieba-reset-breaker">${boltIcon}<span>恢复互动</span></button>` : ""}
        <button class="btn btn-sm" type="button" data-top-act="tieba-new-post" ${!state.tiebaAvailable || tb.auth_status !== "ok" || !tb.can_post ? "disabled" : ""}>发新帖</button>
        <button class="btn btn-tieba btn-sm" type="button" data-top-act="tieba-run" ${running || state.tiebaSubmitting || !state.tiebaAvailable || !canVisitTieba(tb) ? "disabled" : ""}>
          ${running ? "逛吧中…" : "立即逛一轮"}
        </button>
      `;
    } else {
      ctx.innerHTML = `
        ${media.codex_gateway_up == null ? "" : `<span class="status-pill ctx-secondary">
          <span class="dot ${media.codex_gateway_up ? "is-ok" : "is-warn"}"></span>
          <span>本机网关 ${media.codex_gateway_up ? "在线" : "离线"}</span>
        </span>`}
        <span class="status-pill ctx-secondary tnum">重看缓存 ${num(media.rewatch_cached_count)}/${num(media.rewatch_capacity, 8)}</span>
        <button class="btn btn-ghost btn-sm" type="button" data-ui-cache-jump aria-controls="mdCacheConfirm" ${num(media.rewatch_cached_count) ? "" : "disabled"}>清空重看缓存</button>
        <button class="btn btn-ghost btn-sm" type="button" data-top-act="media-refresh">刷新诊断</button>
      `;
    }
    const paths = {
      refresh: "M20 4v6h-6 M20 10a8 8 0 1 0-.6 6",
      run: "M6 4l13 8-13 8Z",
      add: "M12 4v16M4 12h16",
      clear: "M4 6h16M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7",
    };
    ctx.querySelectorAll("button.btn").forEach(btn => {
      const act = btn.dataset.topAct || "";
      const text = btn.textContent.trim();
      btn.title = text;
      btn.setAttribute("aria-label", text);
      if (btn.querySelector("svg") || btn.hasAttribute("data-open-settings")) return;
      const icon = btn.hasAttribute("data-ui-cache-jump") ? "clear"
        : act.endsWith("-run") ? "run" : act === "tieba-new-post" ? "add" : "refresh";
      btn.innerHTML = `<svg class="compact-icon" width="16" height="16" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${paths[icon]}"/></svg><span>${esc(text)}</span>`;
    });
  }

  function switchStage(stage) {
    if (!["overview", "bili", "tieba", "douyin", "media", "brief", "novel"].includes(stage)) return;
    if (stage !== "overview") {
      clearInterval(state.cooldownTimer);
      state.cooldownTimer = null;
    }
    if (stage !== "tieba") {
      clearInterval(state.tiebaBreakerTimer);
      state.tiebaBreakerTimer = null;
    }
    if (stage !== "novel" && state.novelDeleteArm) {
      disarmNovelDelete();
    }
    state.stage = stage;
    document.documentElement.dataset.stage = stage;
    renderTopbar();
    const activeTab = document.querySelector(".sw-tab.is-active");
    if (activeTab && typeof activeTab.scrollIntoView === "function") {
      const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      activeTab.scrollIntoView({ block: "nearest", inline: "center", behavior: reduced ? "auto" : "smooth" });
    }
    return loadActiveStage().catch(showLoadError);
  }

  /* ───────────────────── Stage 1: Overview & 24h Concentric SVG Clock ───────────────────── */

  function polarPoint(cx, cy, r, minute) {
    // 00:00 at top (12 o'clock), clockwise 360deg = 1440 min
    const angle = ((minute / 1440) * 360 - 90) * (Math.PI / 180);
    return {
      x: cx + r * Math.cos(angle),
      y: cy + r * Math.sin(angle),
    };
  }

  function svgArcPath(cx, cy, r, startMin, endMin) {
    const s = ((startMin % 1440) + 1440) % 1440;
    const e = ((endMin % 1440) + 1440) % 1440;
    let sweep = e - s;
    if (sweep <= 0) sweep += 1440;
    if (sweep >= 1438) sweep = 1438;
    const p1 = polarPoint(cx, cy, r, s);
    const p2 = polarPoint(cx, cy, r, (s + sweep) % 1440);
    const largeArc = sweep > 720 ? 1 : 0;
    return `M ${p1.x.toFixed(2)} ${p1.y.toFixed(2)} A ${r} ${r} 0 ${largeArc} 1 ${p2.x.toFixed(2)} ${p2.y.toFixed(2)}`;
  }

  function buildClockModel() {
    const ov = state.overview || {};
    const surf = ov.surf || {};
    const tb = getTiebaData();
    const raw = ov.clock || {};
    const now = new Date();
    const nowMinute = num(raw.now_minute, now.getHours() * 60 + now.getMinutes());

    // Quiet arcs (sleep / nap / busy)
    let quietArcs = Array.isArray(raw.quiet_arcs) ? raw.quiet_arcs : [];
    if (!Array.isArray(raw.quiet_arcs)) {
      const sStart = surf.schedule?.sleep_start || "23:00";
      const sEnd = surf.schedule?.sleep_end || "08:30";
      if (sStart && sEnd && sStart !== sEnd) {
        quietArcs = [{ start: sStart, end: sEnd, kind: "sleep", label: `静默时段 ${sStart}–${sEnd}` }];
      }
    }

    // Bilibili nodes
    let biliNodes = Array.isArray(raw.bili_nodes) ? raw.bili_nodes : [];
    if (!Array.isArray(raw.bili_nodes) && Array.isArray(surf.schedule?.rounds)) {
      biliNodes = surf.schedule.rounds
        .map((r, idx) => {
          const min = parseClockToMinute(r.time);
          if (min === null) return null;
          return {
            id: r.key || `bili-round-${idx}`,
            minute: min,
            time: r.time,
            status: r.status || "pending",
            count: 1,
            title: `B 站轮次 · ${r.time}`,
            detail: r.result || (r.status === "pending" ? "已安排" : r.status === "done" ? "本轮浏览已完成" : ""),
            bvid: "",
          };
        })
        .filter(Boolean);
    }

    // Tieba nodes
    let tiebaNodes = Array.isArray(raw.tieba_nodes) ? raw.tieba_nodes : [];
    if (!Array.isArray(raw.tieba_nodes) && Array.isArray(tb.schedule?.round_times)) {
      const skipped = new Set(tb.schedule.skipped_round_times || []);
      tiebaNodes = tb.schedule.round_times
        .map((t, idx) => {
          const min = parseClockToMinute(t);
          if (min === null) return null;
          const isSkipped = skipped.has(t);
          const status = isSkipped ? "skipped" : min < nowMinute ? "done" : "pending";
          return {
            id: `tieba-round-${idx}`,
            minute: min,
            time: t,
            status,
            count: 1,
            title: `贴吧浏览 · ${t}`,
            detail: status === "pending" ? "计划浏览时间" : status === "skipped" ? "已跳过" : "计划时间已过",
            tid: "",
          };
        })
        .filter(Boolean);
    }

    const comp = surf.companion_state || {};
    const companionMode = Boolean(comp.available || tb.schedule?.companion_state?.available) &&
      (raw.companion_mode ?? (surf.schedule?.mode === "companion" || tb.schedule?.schedule_mode === "companion"));
    let companionLabel = raw.companion_label || "";
    if (!companionLabel) {
      if (comp.available) {
        companionLabel = comp.silent ? "睡眠静默中" : comp.busy ? "日程忙碌中" : comp.idle_ready ? "清醒空闲" : "暂缓分享";
      } else {
        companionLabel = "独立作息";
      }
    }

    return {
      nowMinute,
      companionMode,
      companionLabel,
      quietArcs,
      biliNodes: biliNodes.map((n) => ({ ...n, platform: "bili" })),
      tiebaNodes: tiebaNodes.map((n) => ({ ...n, platform: "tieba" })),
      douyinNodes: (Array.isArray(raw.douyin_nodes) ? raw.douyin_nodes : []).map((n) => ({ ...n, platform: "douyin" })),
    };
  }

  /* ───────────────────── Local Constants & SVG Icons ───────────────────── */

  const FAV_PLATFORM_PILL = {
    bilibili: "pill-bili",
    tieba: "pill-tieba",
    douyin: "pill-douyin",
    brief: "pill-brief",
  };

  const SKIP_LABEL = {
    daily_limit: "总配额已满",
    source_limit: "来源配额已满",
    quota_full: "配额已满",
    quota_exceeded: "配额已满",
    limit_reached: "配额已满",
    cooldown: "冷却中",
    score_below_threshold: "未达评分门槛",
    low_score: "未达评分门槛",
    invalid_score: "评分无效",
    quiet_hours: "免打扰时段",
    silent: "会话静默",
    no_channel: "暂无可用会话",
    no_route: "暂无可用会话",
    route_changed: "接收渠道已变更",
    busy: "正在分享",
    conversation_busy: "正在对话",
    not_idle: "会话未空闲",
    same_topic: "重复话题",
    duplicate_key: "重复内容",
    duplicate: "重复内容",
    model_skip: "模型未推荐",
    metadata_only: "证据不足",
    insufficient_evidence: "证据不足",
    revoked: "条件已变更",
    not_confirmed: "发送未确认",
    cancelled: "分享已取消",
    check_error: "状态检查失败",
    delivery_error: "发送中断",
    disabled: "分享已关闭",
    share_disabled: "分享已关闭",
  };

  const SVG_ALERT_ICO =
    '<svg class="ov-ico" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0Z"></path>' +
    '<line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>';

  const SVG_CLOCK_ICO =
    '<svg class="ov-ico" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg>';

  const SVG_STAR_EMPTY_LG =
    '<svg class="fav-empty-ico" width="32" height="32" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="m12 3 2.8 5.7 6.3.9-4.55 4.45 1.08 6.25L12 17.36 6.37 20.3l1.08-6.25L2.9 9.6l6.3-.9Z"></path></svg>';

  const LIB_COPY_HTML =
    '<svg class="fav-copy-ico" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<rect x="8" y="8" width="12" height="13" rx="2"></rect>' +
    '<path d="M15 5V4a1 1 0 0 0-1-1H5a1 1 0 0 0-1 1v12a1 1 0 0 0 1 1h1"></path>' +
    '</svg><span class="fav-copy-lbl">复制回聊</span>';

  const LIB_COPIED_HTML =
    '<svg class="fav-check-ico" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<polyline points="20 6 9 17 4 12"></polyline>' +
    '</svg><span class="fav-copy-lbl">已复制 ✓</span>';

  /* ───────────────────── 1–2. 24h Rhythm Clock & Inspector ───────────────────── */

  /* ───────────────────── 3–6. 跨平台收藏与回聊复制 ───────────────────── */

  /* ───────────────────── 7–8. 今日简报与今日分享仪 ───────────────────── */

  /* ───────────────────── 9–10. Overview Stage & Recent Feeds ───────────────────── */

  function formatSkipReason(raw) {
    const text = typeof raw === "string"
      ? raw.trim()
      : String(raw?.reason_code || raw?.reason_text || raw?.reason || "").trim();
    if (!text) return "";
    const lower = text.toLowerCase();
    return Object.hasOwn(SKIP_LABEL, text)
      ? SKIP_LABEL[text]
      : Object.hasOwn(SKIP_LABEL, lower)
        ? SKIP_LABEL[lower]
        : text;
  }

  function renderRhythmClock() {
    const wrap = $("rhythmClockWrap");
    if (!wrap) return;
    const model = buildClockModel();
    const cx = 160;
    const cy = 160;
    const rOuter = 124;
    const rBili = 103;
    const rTieba = 82;
    const rDouyin = 61;

    $("clockModeBadge").textContent = model.companionMode ? "跟随陪伴作息" : "独立作息";
    $("clockSubtitle").textContent = "从外到内依次为静默时段、B 站、贴吧、抖音";

    let ticksSvg = "";
    for (let h = 0; h < 24; h++) {
      const min = h * 60;
      const major = h % 6 === 0;
      const mid = h % 3 === 0;
      const pIn = polarPoint(cx, cy, rOuter + 8, min);
      const pOut = polarPoint(cx, cy, rOuter + (major ? 16 : mid ? 13 : 11), min);
      ticksSvg += `<line class="clock-tick" x1="${pIn.x.toFixed(1)}" y1="${pIn.y.toFixed(1)}" x2="${pOut.x.toFixed(1)}" y2="${pOut.y.toFixed(1)}" stroke-width="${major ? 1.8 : 1}" opacity="${major ? 0.9 : 0.45}"/>`;
      if (major) {
        const lbl = polarPoint(cx, cy, rOuter + 26, min);
        ticksSvg += `<text class="clock-hour-label" x="${lbl.x.toFixed(1)}" y="${lbl.y.toFixed(1)}">${String(h).padStart(2, "0")}</text>`;
      }
    }

    let arcsSvg = "";
    model.quietArcs.forEach((arc) => {
      const s = parseClockToMinute(arc.start);
      const e = parseClockToMinute(arc.end);
      if (s === null || e === null || s === e) return;
      const cls = arc.kind === "nap" ? "clock-arc-nap" : arc.kind === "busy" ? "clock-arc-busy" : "clock-arc-sleep";
      arcsSvg += `<path class="${cls}" d="${svgArcPath(cx, cy, rOuter, s, e)}" stroke-width="11"><title>${esc(arc.label || `${arc.start}–${arc.end}`)}</title></path>`;
    });

    const allNodes = [...model.biliNodes, ...model.tiebaNodes, ...model.douyinNodes];
    const renderNodes = (nodes, radius, clsPrefix) =>
      nodes
        .map((n) => {
          const min = Number.isFinite(n.minute) ? n.minute : parseClockToMinute(n.time);
          if (min === null) return "";
          const pt = polarPoint(cx, cy, radius, min);
          const planned = n.status === "pending";
          const running = n.status === "running";
          const muted = n.status === "skipped" || n.status === "elapsed";
          const r = clamp(4.8 + Math.min(3, num(n.count, 1) - 1) * 0.9, 4.8, 7.6);
          const selected = state.selectedClockNodeId === n.id;
          const pulseColor = `var(--${clsPrefix})`;
          return `
          <g class="clock-node ${selected ? "is-selected" : ""} ${muted ? "is-muted" : ""}" data-clock-node="${esc(n.id)}" tabindex="0" role="button" aria-label="${esc(n.time || formatClockMinute(min))} ${esc(n.title || "")}">
            ${running ? `<circle class="clock-node-pulse" cx="${pt.x.toFixed(1)}" cy="${pt.y.toFixed(1)}" r="${(r + 3).toFixed(1)}" stroke="${pulseColor}"/>` : ""}
            <circle class="clock-node-${clsPrefix} ${planned ? "is-planned" : ""}" cx="${pt.x.toFixed(1)}" cy="${pt.y.toFixed(1)}" r="${r.toFixed(1)}"/>
          </g>
        `;
        })
        .join("");

    const nowStart = polarPoint(cx, cy, 46, model.nowMinute);
    const nowEnd = polarPoint(cx, cy, rOuter, model.nowMinute);
    const nowStr = formatClockMinute(model.nowMinute);

    wrap.innerHTML = `
    <svg class="rhythm-svg" viewBox="0 0 320 320" aria-hidden="false">
      <circle class="clock-track" cx="${cx}" cy="${cy}" r="${rOuter}" stroke-width="11"/>
      <circle class="clock-track" cx="${cx}" cy="${cy}" r="${rBili}" stroke-width="6" opacity="0.72"/>
      <circle class="clock-track" cx="${cx}" cy="${cy}" r="${rTieba}" stroke-width="6" opacity="0.62"/>
      <circle class="clock-track" cx="${cx}" cy="${cy}" r="${rDouyin}" stroke-width="6" opacity="0.62"/>
      ${ticksSvg}
      ${arcsSvg}
      <line class="clock-now-line" x1="${nowStart.x.toFixed(1)}" y1="${nowStart.y.toFixed(1)}" x2="${nowEnd.x.toFixed(1)}" y2="${nowEnd.y.toFixed(1)}" opacity="0.78"/>
      <circle class="clock-now-dot" cx="${nowEnd.x.toFixed(1)}" cy="${nowEnd.y.toFixed(1)}" r="4.5"/>
      ${renderNodes(model.biliNodes, rBili, "bili")}
      ${renderNodes(model.tiebaNodes, rTieba, "tieba")}
      ${renderNodes(model.douyinNodes, rDouyin, "douyin")}
      <text class="clock-center-time" x="${cx}" y="${cy - 6}">${esc(nowStr)}</text>
      <text class="clock-center-state" x="${cx}" y="${cy + 18}">${esc(model.companionLabel)}</text>
    </svg>
  `;

    wrap._clockNodes = allNodes;
    renderClockInspector(allNodes, model);
  }

  function renderClockInspector(allNodes, model) {
    const box = $("clockInspector");
    if (!box) return;
    const node = (allNodes || []).find((n) => n.id === state.selectedClockNodeId);
    if (!node) {
      const doneBili = (model?.biliNodes || []).filter((n) => n.status === "done").length;
      const doneTieba = (model?.tiebaNodes || []).filter((n) => n.status === "done").length;
      const doneDouyin = (model?.douyinNodes || []).filter((n) => n.status === "done").length;
      const nextPlanned = (allNodes || [])
        .filter((n) => n.status === "pending" && num(n.minute, -1) >= (model?.nowMinute || 0))
        .sort((a, b) => num(a.minute) - num(b.minute))[0];
      const nextTxt = nextPlanned
        ? `下一计划点 ${nextPlanned.time}（${nextPlanned.platform === "bili" ? "B 站" : nextPlanned.platform === "douyin" ? "抖音" : "贴吧"}）`
        : model?.companionMode
          ? "空闲时将按陪伴作息安排下一轮"
          : "";
      box.innerHTML = `
      <div class="inspector-copy">
        <div class="inspector-head tnum">今日已完成 · B 站 ${doneBili} 次 · 贴吧 ${doneTieba} 次 · 抖音 ${doneDouyin} 次</div>
        <div class="inspector-detail">${esc(nextTxt || "点按时钟上的任意节点，查看该时段的冲浪详情")}</div>
      </div>
    `;
      return;
    }

    const isBili = node.platform === "bili";
    const isDouyin = node.platform === "douyin";
    const statusMap = { done: "已完成", running: "执行中", pending: "计划中", skipped: "已跳过", elapsed: "已过点" };
    const source = isBili ? "B 站" : isDouyin ? "抖音" : "贴吧";
    const pillCls = isBili ? "pill-bili" : isDouyin ? "pill-douyin" : "pill-tieba";
    box.innerHTML = `
    <div class="inspector-copy">
      <div class="inspector-head">
        <span class="pill pill-xs ${pillCls}">${source}</span>
        <span class="mono tnum">${esc(node.time || formatClockMinute(node.minute))}</span>
        <span>${esc(node.title || "")}</span>
        <span class="pill pill-xs pill-muted">${esc(statusMap[node.status] || node.status || "")}</span>
      </div>
      ${node.detail ? `<div class="inspector-detail">${esc(node.detail)}</div>` : ""}
    </div>
    <button class="btn btn-sm" type="button" data-clock-jump="${esc(node.platform)}" data-clock-bvid="${esc(node.bvid || "")}" data-clock-tid="${esc(node.tid || "")}">
      查看${source}记录 →
    </button>
  `;
  }

  /* ───────────────────── 收藏与回聊 ───────────────────── */

  const SITE_LABEL = { bilibili: "B 站", douyin: "抖音", tieba: "贴吧", brief: "热榜简报" };
  const FEED_SITE = new Map([["B 站", "bilibili"], ["B站", "bilibili"], ["抖音", "douyin"], ["贴吧", "tieba"], ["网页 / RSS", "brief"]]);

  function publicText(value, limit = 240) {
    const text = String(value || "").trim();
    if (/cookie|token|sessionid|sid_tt|authorization|bearer|api[_ -]?key|secret|password|sessdata|bduss|bili_jct|https?:\/\//i.test(text)) return "***";
    return text.replace(/\d{6,}/g, "***").slice(0, limit);
  }

  function visiblePlatforms(rows) {
    return Array.isArray(rows) ? rows.filter((row) =>
      row && (row.key !== "enable_owner_documents" || row.enabled === true)) : [];
  }

  function publicLink(raw) {
    const link = safeUrl(raw);
    if (!link || link.length > 2048) return "";
    try {
      const decode = (value) => decodeURIComponent(decodeURIComponent(value).replace(/%(?![\da-f]{2})/gi, "%25"));
      const url = new URL(link);
      const credentialKey = /(?:^|[._ -])(?:(?:access|refresh|id|s|p)?token|cookie|session(?:[_-]?id)?|sid_tt|auth(?:orization)?|bearer|(?:api|access|private)?key|(?:client)?secret|password|passwd|pwd|sessdata|bduss|bili_jct|sign|sig|signature|ticket|credential)$/i;
      if (/(?:^|[^a-z0-9_])(?:sk-[a-z0-9_-]{12,}|eyJ[\w-]+\.[\w-]+\.[\w-]+|bearer[ +]+(?!token\b)[\w.~+/-]+)/i.test(decode(link))) return "";
      for (const [part, fragment] of [[url.search, false], [url.hash, true]]) {
        for (const field of decode(part.slice(1)).split(fragment ? /[?&#;/]/ : /[?&#;]/)) {
          const name = field.split("=", 1)[0].replace(/\+/g, " ").trim();
          if ((!fragment || field.includes("=")) && credentialKey.test(name)) return "";
        }
      }
      return link;
    } catch {
      return "";
    }
  }

  function copyLinkButton(raw) {
    const url = publicLink(raw);
    return url ? `<button type="button" class="copy-link" title="复制原文链接" data-copy-url="${esc(url)}">复制链接</button>` : "";
  }

  async function copyLink(button) {
    const anchor = button.tagName === "A";
    const url = publicLink(anchor ? button.href : button.dataset.copyUrl);
    if (!url) return libraryNotice("链接无效或含敏感参数，未复制");
    let timer;
    try {
      if (document.featurePolicy?.allowsFeature("clipboard-write") === false) throw new Error("clipboard_locked");
      await Promise.race([
        navigator.clipboard.writeText(url),
        new Promise((_, reject) => { timer = setTimeout(reject, 1500); }),
      ]);
    } catch {
      const field = document.createElement("textarea");
      field.readOnly = true;
      field.value = url;
      field.className = "copy-field";
      field.setAttribute("aria-label", "链接已选中，请手动复制");
      button.after(field);
      field.focus();
      field.select();
      let copied = false;
      try { copied = document.execCommand("copy"); } catch { /* Manual copy below. */ }
      if (!copied) {
        if (anchor) libraryNotice("链接已选中，请手动复制后在新标签页打开");
        else button.textContent = "请手动复制";
        field.addEventListener("blur", () => {
          field.remove();
          if (!anchor) button.textContent = "复制链接";
        }, { once: true });
        return;
      }
      field.remove();
      button.focus({ preventScroll: true });
    } finally {
      clearTimeout(timer);
    }
    if (anchor) return libraryNotice("已复制链接，请在新标签页粘贴打开");
    button.textContent = "已复制";
    setTimeout(() => {
      if (button.textContent === "已复制") button.textContent = "复制链接";
    }, 1600);
  }

  function savedItem(platform, row) {
    let url = row.url;
    const bvid = safeBvid(row.bvid);
    const tid = safeTid(row.tid);
    const page = watchPage(row.page);
    if (platform === "bilibili" && bvid) url = `https://www.bilibili.com/video/${bvid}${page > 1 ? "?p=" + page : ""}`;
    if (platform === "tieba" && tid) url = `https://tieba.baidu.com/p/${tid}`;
    return {
      platform, url: publicLink(url),
      source: publicText(row.source || normalizeBarName(row.bar) || SITE_LABEL[platform], 64),
      title: publicText(row.title || row.fact || row.text || row.content || SITE_LABEL[platform]),
      summary: publicText(row.summary || row.objective_fact || row.digest_text || row.text ||
        row.my_reaction || row.reaction || row.content || row.entries?.at(-1)?.content, 600),
    };
  }

  function savedKey(item) {
    return JSON.stringify([item.platform, item.url || [item.source, item.title]]);
  }

  function savedActions(platform, row, compact = false) {
    const item = savedItem(platform, row);
    const key = savedKey(item);
    const active = state.favorites.some((f) => savedKey(f) === key);
    const disabled = !state.favoritesAvailable || state.favoriteBusy.has(key);
    const hint = !state.favoritesAvailable ? "收藏暂不可用" : active ? "取消收藏" : "加入我的收藏";
    return `<span class="library-actions${compact ? " is-compact" : ""}" data-lib-item="${esc(JSON.stringify(item))}">
    <button type="button" class="btn btn-ghost btn-sm lib-star" data-lib-star aria-pressed="${active}" aria-label="${esc(hint)}" title="${esc(hint)}" ${disabled ? "disabled" : ""}>${active ? "★" : "☆"}</button>
    <button type="button" class="btn btn-ghost btn-sm lib-copy" data-lib-copy title="复制回聊提示词（含标题和可用摘要）" aria-label="复制回聊提示词">${LIB_COPY_HTML}</button>
  </span>`;
  }

  // 链接与复制按钮成对生成，渲染后把同一按钮放到本行收藏星标前。
  function alignCopyLinks(container, selector) {
    container.querySelectorAll(selector).forEach((row) => {
      const button = row.querySelector(".copy-link");
      const actions = row.querySelector(".library-actions");
      if (button && actions && button.parentElement !== actions) actions.prepend(button);
    });
  }

  function syncStars() {
    const keys = new Set(state.favorites.map(savedKey));
    document.querySelectorAll("[data-lib-item]").forEach((el) => {
      const key = savedKey(JSON.parse(el.dataset.libItem));
      const active = keys.has(key);
      const btn = el.querySelector("[data-lib-star]");
      if (!btn) return;
      btn.disabled = !state.favoritesAvailable || state.favoriteBusy.has(key);
      btn.setAttribute("aria-pressed", String(active));
      btn.title = !state.favoritesAvailable ? "收藏暂不可用" : active ? "取消收藏" : "加入我的收藏";
      btn.setAttribute("aria-label", btn.title);
      btn.textContent = active ? "★" : "☆";
    });
  }

  function renderFavorites() {
    const rows = state.favorites;
    const countBadge = $("favoriteTitle")?.querySelector(".fav-head-count");
    if (countBadge) {
      countBadge.hidden = !state.favoritesAvailable;
      countBadge.textContent = String(rows.length);
    }
    $("favoriteStatus").textContent = state.favoritesAvailable
      ? `共 ${rows.length} 条 · 仅保存在工作台，不影响平台收藏`
      : "暂时无法读取收藏，请稍后再试。";

    if (!state.favoritesAvailable) {
      $("favoriteList").innerHTML = "";
      return;
    }

    $("favoriteList").innerHTML =
      rows
        .map((item) => {
          const siteLabel = SITE_LABEL[item.platform] || "其他";
          const pillCls = FAV_PLATFORM_PILL[item.platform] || "pill-muted";
          const subSource = item.source && item.source !== siteLabel ? item.source : "";
          return `
          <article class="favorite-entry">
            <div class="fav-entry-head">
              <div class="fav-entry-meta">
                <span class="pill pill-xs ${pillCls}">${esc(siteLabel)}</span>
                ${subSource ? `<span class="fav-entry-source" title="${esc(subSource)}">${esc(subSource)}</span>` : ""}
              </div>
              ${savedActions(item.platform, item)}
            </div>
            <h3 class="fav-entry-title">${
              item.url
                ? `<a href="${esc(item.url)}" target="_blank" rel="noopener noreferrer">${esc(item.title)}<span class="fav-ext" aria-hidden="true"> ↗</span></a>${copyLinkButton(item.url)}`
                : esc(item.title)
            }</h3>
            ${item.summary ? `<p class="fav-entry-summary">${esc(item.summary)}</p>` : ""}
          </article>
        `;
        })
        .join("") ||
      `<div class="empty-state fav-empty">
      ${SVG_STAR_EMPTY_LG}
      <p class="empty-title">还没有收藏内容</p>
      <p class="fav-empty-hint">点任意条目旁的 ☆，把想留存的看片笔记、帖子或简报收进这里。</p>
    </div>`;
    alignCopyLinks($("favoriteList"), ".favorite-entry");
  }

  async function loadFavorites() {
    const ticket = ++state.favoritesRequest;
    const data = await apiGet("favorites", { limit: 100 }).catch(() => null);
    if (ticket !== state.favoritesRequest) return;
    state.favoritesAvailable = data?.available !== false && Array.isArray(data?.items);
    state.favorites = state.favoritesAvailable
      ? data.items.filter(row => row && Object.hasOwn(SITE_LABEL, row.platform)).map(row => savedItem(row.platform, row)) : [];
    if ($("favoritesDrawer").open) renderFavorites();
    syncStars();
  }

  function libraryNotice(message) {
    if ($("favoritesDrawer").open) $("favoriteStatus").textContent = message;
    else showToast(message);
  }

  async function libraryAction(button) {
    const item = JSON.parse(button.closest("[data-lib-item]").dataset.libItem);
    if (button.hasAttribute("data-lib-copy")) {
      const summary = item.summary && item.summary !== item.title ? `笔记里提到“${item.summary.slice(0, 90)}”。` : "";
      const prompt =
        `再聊聊${item.source}的《${item.title.slice(0, 80)}》吧。${summary}你觉得哪一点最值得展开？` +
        (item.url && item.url.length <= 160 ? "\n" + item.url : "");
      try {
        await navigator.clipboard.writeText(prompt);
        libraryNotice("已复制提示词，拿去和机器人再聊吧");
        clearTimeout(button._copyTimer);
        button.classList.add("is-copied");
        button.innerHTML = LIB_COPIED_HTML;
        button.title = "已复制";
        button._copyTimer = setTimeout(() => {
          if (button.isConnected) {
            button.classList.remove("is-copied");
            button.innerHTML = LIB_COPY_HTML;
            button.title = "复制回聊提示词（含标题和可用摘要）";
          }
          delete button._copyTimer;
        }, 1500);
      } catch {
        const ta = $("copyText");
        ta.value = prompt;
        $("copyDialog").showModal();
        ta.focus();
        ta.select();
      }
      return;
    }
    const key = savedKey(item);
    if (!state.favoritesAvailable || state.favoriteBusy.has(key)) return;
    state.favoriteBusy.add(key);
    syncStars();
    try {
      await apiPost("favorites/toggle", { item });
      await loadFavorites();
      if (state.favoritesAvailable && !$("favoritesDrawer").open) {
        showToast(state.favorites.some((f) => savedKey(f) === key) ? "已加入我的收藏" : "已取消收藏");
      }
    } catch {
      libraryNotice("收藏状态未确认，请打开我的收藏核对");
    } finally {
      state.favoriteBusy.delete(key);
      syncStars();
    }
  }

  /* ───────────────────── 今日简报与分享仪 ───────────────────── */

  function renderShareMeter(data) {
    clearInterval(state.cooldownTimer);
    state.cooldownTimer = null;
    const el = $("shareMeter");
    if (!el) return;
    el.removeAttribute("aria-busy");

    if (!data || data.available === false) {
      el.innerHTML = '<div class="empty-state is-compact">暂时没有分享配额数据</div>';
      return;
    }

    function gauge(label, used, limit, fillCls) {
      const known = used != null && limit != null;
      const usedN = known ? Math.max(0, num(used)) : 0;
      const limitN = known ? Math.max(0, num(limit)) : 0;
      const pct = known && limitN > 0 ? clamp(Math.round((usedN / limitN) * 100), 0, 100) : 0;
      const full = known && limitN > 0 && usedN >= limitN;
      const remainTxt = !known
        ? "暂无数据"
        : limitN === 0
          ? "配额已停用"
          : full
            ? "今日已满"
            : `剩余 ${Math.max(0, limitN - usedN)} 次`;
      return `
      <div class="ov-quota-cell">
        <div class="ov-quota-top">
          <span class="ov-quota-label">${esc(label)}</span>
          <span class="ov-quota-val tnum">${known ? `${usedN}<span class="ov-quota-denom"> / ${limitN}</span>` : metric(null)}</span>
        </div>
        <div class="meter-track" role="progressbar" aria-label="${esc(label)}" aria-valuenow="${usedN}" aria-valuemin="0" aria-valuemax="${Math.max(1, limitN)}" aria-valuetext="${esc(known ? `${usedN}/${limitN}` : "未知")}">
          <div class="meter-fill ${full ? "is-warn" : fillCls}" style="width:${pct}%"></div>
        </div>
        <div class="ov-quota-foot tnum">
          <span>${esc(remainTxt)}</span>
          <span>${known ? `${pct}%` : metric(null)}</span>
        </div>
      </div>
    `;
    }

    const reasons = [...new Set((data.recent_decisions || []).map(formatSkipReason).filter(Boolean))].slice(0, 3);
    const quietLabel = data.quiet_hours_active ? "免打扰中" : "非免打扰";
    const quietRange = data.quiet_range ? ` ${data.quiet_range}` : "";

    el.innerHTML = `
    <div class="ov-quota-grid">
      ${gauge("今日总配额", data.daily_total_used, data.daily_total_limit, "is-ocean")}
      ${gauge("视频配额", data.video_used, data.video_limit, "is-bili")}
    </div>
    <div class="ov-share-status">
      <span class="pill ov-cooldown-pill mono tnum" data-cooldown>${SVG_CLOCK_ICO}<span class="ov-cooldown-val"></span></span>
      <span class="pill ${data.quiet_hours_active ? "pill-warn" : "pill-ok"} tnum">
        <span class="dot ${data.quiet_hours_active ? "is-warn" : "is-ok"}" aria-hidden="true"></span>
        <span>${esc(quietLabel + quietRange)}</span>
      </span>
    </div>
    <div class="ov-skip-row">
      <span class="ov-meta-text">${reasons.length ? "最近跳过" : "暂无跳过记录"}</span>
      ${reasons.map((reason) => `<span class="mark-pill ov-skip-pill" title="${esc(reason)}">${esc(reason)}</span>`).join("")}
    </div>
  `;

    const cdPill = el.querySelector("[data-cooldown]");
    const cdVal = cdPill?.querySelector(".ov-cooldown-val");
    const hasCd = data.cooldown_remaining_sec != null;
    const deadline = hasCd ? Date.now() + Math.max(0, num(data.cooldown_remaining_sec)) * 1000 : 0;

    const update = () => {
      if (!cdPill || !cdVal || !cdPill.isConnected) {
        clearInterval(state.cooldownTimer);
        state.cooldownTimer = null;
        return;
      }
      const left = hasCd ? Math.max(0, Math.ceil((deadline - Date.now()) / 1000)) : 0;
      const time = [Math.floor(left / 3600), Math.floor((left % 3600) / 60), left % 60]
        .map((v) => String(v).padStart(2, "0"))
        .join(":");
      cdVal.textContent = !hasCd ? "冷却未知" : left ? `冷却 ${time}` : "冷却已结束";
      cdPill.classList.toggle("pill-warn", hasCd && left > 0);
      cdPill.classList.toggle("pill-ok", hasCd && left === 0);
      cdPill.classList.toggle("pill-muted", !hasCd);
      if (!left || state.stage !== "overview") {
        clearInterval(state.cooldownTimer);
        state.cooldownTimer = null;
      }
    };

    if (hasCd && deadline > Date.now() && state.stage === "overview") {
      state.cooldownTimer = setInterval(update, 1000);
    }
    update();
  }

  const CODEX_LANE_META = [
    { key: "astra63_chat", label: "主聊快道" },
    { key: "astra63_fast", label: "实时视觉" },
    { key: "astra63", label: "慢池反思" },
    { key: "astra63_surf", label: "冲浪慢车" },
  ];
  let lastCodexConfigured = false;

  function renderRuntimePulse(data) {
    const routeEl = $("ovRouteDCard");
    const lanesEl = $("ovCodexLanesCard");
    const quotaEl = $("ovCodexQuotaCard");
    if (!routeEl || !lanesEl || !quotaEl) return;
    [routeEl, lanesEl, quotaEl].forEach((el) => el.removeAttribute("aria-busy"));

    // 1. 沉浸追片 & 冲浪配额卡片
    const rd = data?.route_d || null;
    const xhs = data?.xhs || null;
    const novel = data?.novel || null;
    if (!rd) {
      routeEl.innerHTML = `
        <div class="card-head">
          <div class="ov-head-copy">
            <h2 class="card-title ov-title-with-dot"><span class="ov-dot ov-dot-bili" aria-hidden="true"></span><span>沉浸追片 &amp; 冲浪配额</span></h2>
            <p class="card-sub">B 站沉浸追片时段配额、小红书与小说书架</p>
          </div>
          <span class="pill pill-xs pill-muted">未采集</span>
        </div>
        <div class="empty-state is-compact">暂未读取到沉浸追片与冲浪配额数据</div>
      `;
    } else {
      const used = Math.max(0, num(rd.today_used));
      const released = Math.max(1, num(rd.released_limit, 66));
      const daily = Math.max(1, num(rd.daily_limit, 200));
      const remRel = Math.max(0, num(rd.remaining_released, Math.max(0, released - used)));
      const pct = clamp(Math.round((used / released) * 100), 0, 100);
      const fillTone = pct >= 95 ? "is-danger" : pct >= 80 ? "is-warn" : "is-bili";
      const phases = Array.isArray(rd.phases) && rd.phases.length ? rd.phases : [
        { phase: 1, label: "早段", limit: Math.max(1, Math.floor(daily / 3)) },
        { phase: 2, label: "午段", limit: Math.max(1, Math.floor((daily * 2) / 3)) },
        { phase: 3, label: "晚段", limit: daily },
      ];
      const xhsVal = !xhs || xhs.available === false
        ? "未挂载"
        : xhs.paused
          ? "已暂停"
          : !xhs.enabled
            ? "已关闭"
            : `${num(xhs.today)}/${num(xhs.daily_rounds, 3)}轮`;
      const novelVal = !novel || novel.available === false
        ? "未挂载"
        : novel.enabled === false
          ? "已关闭"
          : `${num(novel.daily_chapters_used)}/${num(novel.daily_chapter_limit, 6)}章`;
      const novelSub = !novel || novel.available === false || novel.enabled === false
        ? "小说书架"
        : `小说 · ${num(novel.reading_books)} 在读`;
      const bmUsed = num(rd.bookmarks_count);
      const bmMax = Math.max(1, num(rd.bookmark_max_count, 3));
      routeEl.innerHTML = `
        <div class="card-head">
          <div class="ov-head-copy">
            <h2 class="card-title ov-title-with-dot"><span class="ov-dot ov-dot-bili" aria-hidden="true"></span><span>沉浸追片 &amp; 冲浪配额</span></h2>
            <p class="card-sub">B 站沉浸追片三段释放、小红书巡览与小说书架</p>
          </div>
          <span class="pill pill-xs ${rd.enabled ? "pill-ok" : "pill-muted"}">${rd.enabled ? "追片已开" : "追片未开"}</span>
        </div>
        <div class="ov-kpi-hero">
          <div class="ov-kpi-primary">
            <div class="ov-kpi-num tnum">${used}<span class="ov-kpi-denom">/ ${released}</span></div>
            <div class="ov-kpi-label">${esc(rd.phase_label || "当前段")}释放上限 · 全日 ${daily}（兜底 ${num(rd.failsafe_daily_limit, 60)}）</div>
          </div>
          <span class="ov-meta-text tnum">剩 ${remRel} 次</span>
        </div>
        <div class="ov-kpi-meter">
          <div class="meter-track" role="progressbar" aria-label="沉浸追片当段配额进度" aria-valuenow="${used}" aria-valuemin="0" aria-valuemax="${released}">
            <div class="meter-fill ${fillTone}" style="width:${pct}%"></div>
          </div>
        </div>
        <div class="ov-phase-row tnum" aria-label="早午晚三段释放上限">
          ${phases.map((p) => {
            const active = num(p.phase) === num(rd.phase);
            return `<span class="ov-phase-chip${active ? " is-current" : ""}" title="${esc(p.range || "")}">${esc(p.label)} ≤${num(p.limit)}</span>`;
          }).join("")}
        </div>
        <div class="ov-kpi-substats tnum">
          <div class="ov-substat"><span class="ov-substat-val">${bmUsed}/${bmMax}</span><span class="ov-substat-lbl">当前书签</span></div>
          <div class="ov-substat"><span class="ov-substat-val">${esc(xhsVal)}</span><span class="ov-substat-lbl">小红书巡览</span></div>
          <div class="ov-substat"><span class="ov-substat-val">${esc(novelVal)}</span><span class="ov-substat-lbl">${esc(novelSub)}</span></div>
        </div>
        <div class="pulse-foot">
          <span class="ov-kpi-foot-note tnum">${xhs?.available && xhs.reason ? esc(xhs.reason) : novel?.available && novel.enabled !== false ? `本周短篇 ${num(novel.weekly_shorts_used)}/${num(novel.weekly_short_limit, 2)} · 书架 ${num(novel.total_books)} 本` : "只读统计，不消耗额度"}</span>
          <div class="pulse-actions">
            <button class="btn btn-ghost btn-sm" type="button" data-jump-stage="novel">书架 →</button>
          </div>
        </div>
      `;
    }

    // 2. Codex 泳道状态与 7 天额度卡片（未启用且未配置 Codex 网关时自动隐藏；临时拉取失败保留上次已配置状态）
    const codex = data?.codex || null;
    const codexAvailable = data?.codex_available === true || codex?.available === true || Boolean(codex?.online);
    let codexConfigured;
    if (data && typeof data === "object") {
      codexConfigured = codex?.configured === true || codexAvailable;
      lastCodexConfigured = codexConfigured;
    } else {
      codexConfigured = lastCodexConfigured;
    }
    const showCodex = codexAvailable || codexConfigured;
    const runtimeGrid = $("ovRuntimeGrid") || lanesEl.parentElement;
    lanesEl.hidden = !showCodex;
    quotaEl.hidden = !showCodex;
    if (runtimeGrid) runtimeGrid.classList.toggle("is-single", !showCodex);
    if (!showCodex) {
      lanesEl.innerHTML = "";
      quotaEl.innerHTML = "";
      return;
    }

    const online = Boolean(codex?.online);
    const portNum = codex?.port != null && Number.isFinite(Number(codex.port)) ? num(codex.port) : 0;
    const portTag = portNum > 0 ? `:${portNum}` : "本机";
    const portSub = portNum > 0 ? `本机 :${portNum}` : "本机";
    const healthPillCls = online ? "pill-ok" : codex?.state === "timeout" ? "pill-warn" : "pill-muted";
    const healthLabel = online
      ? `${portTag} 在线`
      : codex?.state === "timeout"
        ? "探测超时"
        : codex?.state === "unconfigured"
          ? "未配置"
          : "离线 / 未采集";
    const lanesMap = codex?.lanes || {};
    const laneMetaText = {
      idle: { text: "空闲", dot: "is-ok", pill: "pill-ok" },
      busy: { text: "忙碌", dot: "is-warn", pill: "pill-warn" },
      unreported: { text: "按需就绪", dot: "is-pulse", pill: "pill-muted" },
      offline: { text: "离线", dot: "", pill: "pill-muted" },
    };
    const busyCount = CODEX_LANE_META.filter((m) => lanesMap[m.key]?.status === "busy").length;
    lanesEl.innerHTML = `
      <div class="card-head">
        <div class="ov-head-copy">
          <h2 class="card-title ov-title-with-dot"><span class="ov-dot ov-dot-ocean" aria-hidden="true"></span><span>Codex 泳道状态</span></h2>
          <p class="card-sub">${esc(portSub)} 推理通道实时健康与占用</p>
        </div>
        <span class="pill pill-xs ${healthPillCls} tnum">${esc(healthLabel)}${online && codex.latency_ms != null ? ` · ${num(codex.latency_ms)}ms` : ""}</span>
      </div>
      <div class="ov-lane-grid">
        ${CODEX_LANE_META.map((item) => {
          const st = online ? (lanesMap[item.key]?.status || "unreported") : "offline";
          const meta = laneMetaText[st] || laneMetaText.offline;
          return `
            <div class="ov-lane-tile${st === "busy" ? " is-busy" : ""}">
              <div class="ov-lane-top">
                <span class="ov-lane-name">${esc(item.label)}</span>
                <span class="pill pill-xs ${meta.pill}"><span class="dot ${meta.dot}" aria-hidden="true"></span><span>${esc(meta.text)}</span></span>
              </div>
              <div class="ov-lane-id mono">${esc(item.key)}</div>
            </div>
          `;
        }).join("")}
      </div>
      <div class="pulse-foot">
        <span class="ov-kpi-foot-note">${
          online
            ? (busyCount ? `当前 ${busyCount} 条泳道推理中，后台自动礼让前台` : "四条泳道畅通，无排队阻塞")
            : "本机 Codex 网关离线或探测超时，已降级展示"
        }</span>
        <button class="btn btn-ghost btn-sm" type="button" data-jump-stage="media">网关诊断 →</button>
      </div>
    `;

    // 3. Codex 7 天额度卡片
    const quota = codex?.quota || null;
    const wins = quota?.windows || {};
    const w5h = wins["5h"] || null;
    const w7d = wins["7d"] || null;
    const hasQuota = Boolean(quota?.available && (w5h || w7d));
    const isStale = Boolean(!hasQuota || quota?.stale);
    const quotaPillCls = !hasQuota ? "pill-muted" : isStale ? "pill-warn" : "pill-ok";
    const quotaPillText = !hasQuota ? "未采集" : isStale ? "缓存陈旧 · stale" : "实时有效";

    function renderWindowGauge(label, win, warnAt, dangerAt) {
      if (!win || win.used_percent == null) {
        return `
          <div class="ov-quota-cell">
            <div class="ov-quota-top">
              <span class="ov-quota-label">${esc(label)}</span>
              <span class="ov-quota-val tnum">${metric(null)}</span>
            </div>
            <div class="meter-track"><div class="meter-fill is-ocean" style="width:0%"></div></div>
            <div class="ov-quota-foot"><span>未采集</span><span>—</span></div>
          </div>
        `;
      }
      const pct = clamp(num(win.used_percent), 0, 100);
      const fillCls = pct >= dangerAt ? "is-danger" : pct >= warnAt ? "is-warn" : "is-ok";
      return `
        <div class="ov-quota-cell">
          <div class="ov-quota-top">
            <span class="ov-quota-label">${esc(label)}</span>
            <span class="ov-quota-val tnum">${pct.toFixed(1)}<span class="ov-quota-denom">%</span></span>
          </div>
          <div class="meter-track" role="progressbar" aria-label="${esc(label)}" aria-valuenow="${Math.round(pct)}" aria-valuemin="0" aria-valuemax="100">
            <div class="meter-fill ${fillCls}" style="width:${pct}%"></div>
          </div>
          <div class="ov-quota-foot tnum">
            <span>重置 ${esc(win.resets_str || "未知")}</span>
            <span>余 ${Math.max(0, 100 - pct).toFixed(1)}%</span>
          </div>
        </div>
      `;
    }

    quotaEl.innerHTML = `
      <div class="card-head">
        <div class="ov-head-copy">
          <h2 class="card-title ov-title-with-dot"><span class="ov-dot ${hasQuota && !isStale ? "ov-dot-media" : "ov-dot-brief"}" aria-hidden="true"></span><span>Codex 7 天额度</span></h2>
          <p class="card-sub">官方 5h / 7d 限流窗口与重置倒计时</p>
        </div>
        <span class="pill pill-xs ${quotaPillCls}">${esc(quotaPillText)}</span>
      </div>
      <div class="ov-quota-stack">
        ${renderWindowGauge("5 小时窗口（5h）", w5h, 70, 85)}
        ${renderWindowGauge("7 天窗口（7d）", w7d, 75, 90)}
      </div>
      <div class="pulse-foot">
        <span class="ov-kpi-foot-note tnum">${
          !hasQuota
            ? "离线或尚未触发首轮采集，暂按本地兜底上限保护"
            : isStale
              ? `快照已陈旧（stale）${quota.fetched_str ? " · 上次 " + esc(quota.fetched_str) : ""}，沉浸追片切兜底配额`
              : `采样于 ${esc(quota.fetched_str || "刚刚")} · 5h≥85% / 7d≥95% 避让`
        }</span>
      </div>
    `;
  }

  async function loadRuntimePulse() {
    const ticket = ++state.runtimePulseRequest;
    const data = await apiGet("runtime/pulse").catch(() => null);
    if (ticket !== state.runtimePulseRequest) return;
    if (data !== null) state.runtimePulse = data;
    if (state.stage === "overview") renderRuntimePulse(data ?? state.runtimePulse);
  }

  async function loadToday() {
    const ticket = ++state.overviewExtrasRequest;
    const [brief, gate] = await Promise.all([
      apiGet("brief/overview").catch(() => null),
      apiGet("share-gate/status").catch(() => null),
    ]);
    if (ticket !== state.overviewExtrasRequest) return;
    renderShareMeter(gate);

    const briefBox = $("todayBrief");
    if (!briefBox) return;
    briefBox.removeAttribute("aria-busy");

    if (!brief || brief.available === false) {
      briefBox.innerHTML = '<div class="empty-state is-compact">简报暂不可用</div>';
      return;
    }

    const data = brief.items || [];
    const count = num(brief.days?.[0]?.count, data.length);
    briefBox.innerHTML = `
    <div class="pill-row">
      <span class="pill pill-xs pill-brief tnum">${count} 条精选</span>
      <span class="ov-meta-text tnum">${num(brief.health?.length)} 个来源 · ${brief.enabled ? "定时整理中" : "定时整理已关闭"}</span>
    </div>
    ${
      data.length
        ? `<div class="ov-brief-list">${data
              .slice(0, 3)
              .map(
                (item, i) => `
                <div class="brief-teaser">
                  <span class="brief-rank tnum${i < 3 ? " is-top" : ""}">${String(i + 1).padStart(2, "0")}</span>
                  <button type="button" class="recent-title" data-jump-stage="brief" data-brief-rank="${i}" title="${esc(item.title)}">${esc(item.title)}</button>
                  ${savedActions("brief", item, true)}
                </div>
              `
              )
              .join("")}</div>`
        : '<div class="empty-state is-compact">今天还没有收录内容，可先查看往期归档或管理订阅。</div>'
    }
  `;
  }

  function douyinSummary(d, compact) {
    const rounds = num(d.rounds);
    const roundsMax = Math.max(1, num(d.rounds_per_day, 1));
    const roundPct = clamp(Math.round((rounds / roundsMax) * 100), 0, 100);
    const metrics = [
      ["今日观看", num(d.today_watched) + " 条"],
      ["今日轮次", `${rounds}/${num(d.rounds_per_day)}`],
      ["累计观看", num(d.total_watched)],
      ["成功分享", d.shared],
    ];

    if (compact) {
      const statusTone = d.paused ? "pill-warn" : d.enabled ? "pill-douyin" : "pill-muted";
      return `<span class="pulse-head">
        <span class="pulse-title-group">
          <strong class="pulse-title">抖音冲浪</strong>
          <span class="pill pill-xs ${statusTone}">${esc(d.status || "待命")}</span>
        </span>
        <span class="pill pill-xs pill-muted">${esc(d.login || "待核实")}</span>
      </span>
      <span class="ov-kpi-hero">
        <span class="ov-kpi-primary">
          <span class="ov-kpi-num tnum">${num(d.today_watched)}<span class="ov-kpi-denom">条</span></span>
          <span class="ov-kpi-label">今日观看</span>
        </span>
        <span class="ov-meta-text tnum">${roundPct}% 每日轮次</span>
      </span>
      <span class="ov-kpi-meter">
        <span class="meter-track" role="progressbar" aria-label="抖音今日轮次进度" aria-valuenow="${rounds}" aria-valuemin="0" aria-valuemax="${roundsMax}">
          <span class="meter-fill st-fill-douyin" style="width:${roundPct}%"></span>
        </span>
      </span>
      <span class="ov-kpi-substats tnum">${metrics.slice(1).map(([label, value]) =>
        `<span class="ov-substat"><span class="ov-substat-val">${metric(value)}</span><span class="ov-substat-lbl">${esc(label)}</span></span>`
      ).join("")}</span>
      <span class="pulse-foot"><span class="ov-kpi-foot-note">预计下轮 ${metric(d.next_at)}</span><span>进入 →</span></span>`;
    }

    const statusTone = d.paused ? "pill-warn" : d.enabled ? "pill-douyin" : "pill-muted";
    return `<div class="st-dy-bar-inner">
      <div class="st-dy-bar-brand">
        <span class="st-platform-dot st-dot-douyin" aria-hidden="true"></span>
        <strong class="card-title">抖音冲浪</strong>
        <span class="pill ${statusTone}">${esc(d.status || "待命")}</span>
        <span class="pill pill-muted">${esc(d.login || "待核实")}</span>
      </div>
      <div class="st-dy-stats tnum">${metrics.map(([label, value]) =>
        `<div class="st-dy-stat"><span class="st-dy-stat-val">${metric(value)}</span><span class="st-dy-stat-lbl">${esc(label)}</span></div>`
      ).join("")}</div>
    </div>
    <div class="st-dy-bar-foot tnum">
      <span>预计下轮 ${metric(d.next_at)} · 均分 ${metric(d.average_score)}</span>
      <span>冲浪 ${d.enabled ? "开" : "关"} · 分享 ${d.share_enabled ? "开" : "关"} · QQ 卡片 ${d.qq_video_card ? "开" : "关"}</span>
    </div>`;
  }

  function renderDouyinHistory() {
    const query = $("dySearch").value.trim().toLowerCase();
    const filter = $("dyFilters").querySelector(".is-active")?.dataset.filter || "all";
    const history = state.douyin?.history || [];
    const rows = history.filter((r) => (filter !== "high" || r.score >= 8.5)
      && (filter !== "shared" || r.actually_shared === true)
      && [r.title, r.author, r.topic, r.reaction, r.summary].join(" ").toLowerCase().includes(query));
    const persona = state.overview?.persona_name || "TA";

    $("dyHistory").innerHTML = rows.map((r) => {
      const title = esc(r.title || "抖音短片");
      const safeHref = publicLink(r.url);
      const hasValidLink = /^https:\/\/www\.douyin\.com\/video\/[0-9]{5,24}$/.test(safeHref);
      const linkHtml = hasValidLink
        ? `<a class="st-title-link" href="${esc(safeHref)}" target="_blank" rel="noopener noreferrer">${title} ↗</a>${copyLinkButton(safeHref)}`
        : `<span class="st-title-text">${title}</span>`;

      const scoreVal = r.score != null && Number.isFinite(Number(r.score)) ? Number(r.score) : null;
      const scoreTier = scoreVal != null ? (scoreVal >= 9 ? "is-top" : scoreVal >= 8 ? "is-high" : "") : "";
      const scoreText = scoreVal?.toFixed(1);

      const ev = Object.hasOwn(EVIDENCE_BADGE, r.evidence_level) ? EVIDENCE_BADGE[r.evidence_level] : null;
      const evHtml = ev
        ? `<span class="ev-badge ${ev.cls}"${r.evidence_level === "metadata_only" ? ' title="仅简介 · 不主动分享"' : ""}>${esc(ev.text)}</span>`
        : "";
      const shareHtml = r.actually_shared === true
        ? '<span class="pill pill-xs pill-ok">已分享</span>'
        : r.model_recommended
          ? '<span class="pill pill-xs pill-douyin">模型推荐</span>'
          : "";

      const noteBlocks = [];
      if (r.summary && r.summary !== r.reaction) {
        noteBlocks.push(`<div class="note-box ui-inset"><div class="note-label">摘要</div><div class="note-text">${esc(r.summary)}</div></div>`);
      }
      if (r.reaction) {
        noteBlocks.push(`<div class="note-box ui-inset"><div class="note-label">感想 <span class="st-note-author">· ${esc(persona)}</span></div><div class="note-text">${esc(r.reaction)}</div></div>`);
      }
      const evidenceLines = [];
      if (Array.isArray(r.evidence) && r.evidence.length) evidenceLines.push(r.evidence.join(" · "));
      if (r.evidence_level === "metadata_only") evidenceLines.push("仅简介，不主动分享");
      if (evidenceLines.length) {
        noteBlocks.push(`<div class="note-box ui-inset"><div class="note-label">依据</div><div class="note-text">${esc(evidenceLines.join("；"))}</div></div>`);
      }

      const hasDetail = noteBlocks.length > 0;
      const metaText = [r.author, r.topic, r.at].filter(Boolean).join(" · ");

      return `<article class="watch-entry st-entry dy-watch${hasDetail ? " is-open" : ""}">
        <div class="st-row st-row-dy">
          <div class="st-monogram st-monogram-douyin" aria-hidden="true"><span>抖</span></div>
          <div class="watch-main-col">
            <div class="watch-title-line">${linkHtml}</div>
            ${metaText ? `<div class="watch-meta-line tnum">${esc(metaText)}</div>` : ""}
          </div>
          <div class="st-row-aside">
            <span class="score-pill tnum ${scoreTier}">${metric(scoreText)}</span>
            ${evHtml}
            ${shareHtml}
          </div>
          <div class="dy-actions">
            ${savedActions("douyin", r, true)}
            ${hasDetail ? `<button type="button" class="btn btn-ghost btn-icon st-expand-btn" data-ui-toggle-dy aria-expanded="true" aria-label="展开或收起详情"><span class="chevron" aria-hidden="true"></span></button>` : ""}
          </div>
        </div>
        ${hasDetail ? `<div class="watch-detail"><div class="notes-grid">${noteBlocks.join("")}</div></div>` : ""}
      </article>`;
    }).join("") || `<div class="empty-state is-compact">${history.length ? "没有匹配的短片，试试其他关键词或筛选条件。" : "暂无观看记录。可在设置中开启抖音冲浪，并按登录提示完成验证。"}</div>`;
    alignCopyLinks($("dyHistory"), ".st-row-dy");
  }

  async function loadDouyin() {
    const d = await apiGet("douyin/overview");
    state.douyin = d;
    $("btnDyWindow").hidden = !d.desktop_available;
    $("dySummary").innerHTML = d.available ? douyinSummary(d, false) : "";
    markZeroCounts($("dySummary"), ".st-dy-stat-val");
    $("dySummary").hidden = !d.available;

    const alertEl = $("dyAlert");
    const alertMsg = d.available
      ? [d.reason, d.shared === null && "暂时无法读取分享记录。"].filter(Boolean).join(" ")
      : "抖音冲浪暂不可用。";
    if (alertMsg) {
      const alertTitle = !d.available ? "抖音冲浪暂不可用" : d.paused ? "抖音冲浪已暂停" : "抖音状态提示";
      alertEl.innerHTML = `
        <svg class="st-banner-ico" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path>
          <line x1="12" y1="9" x2="12" y2="13"></line>
          <line x1="12" y1="17" x2="12.01" y2="17"></line>
        </svg>
        <div class="breaker-copy">
          <div class="breaker-title">${esc(alertTitle)}</div>
          <div class="breaker-desc">${esc(alertMsg)}</div>
        </div>
      `;
      alertEl.hidden = false;
    } else {
      alertEl.innerHTML = "";
      alertEl.hidden = true;
    }

    const profileMap = {
      ready: { text: "已找到登录资料", cls: "pill-muted" },
      missing: { text: "首次登录", cls: "pill-muted" },
      incomplete: { text: "待完成扫码", cls: "pill-warn" },
    };
    const prof = d.login === "已登录" && d.profile_status !== "ready" ? { text: "已登录", cls: "pill-muted" } : profileMap[d.profile_status] || { text: "待验证", cls: "pill-muted" };
    const profileEl = $("dyProfile");
    profileEl.textContent = prof.text;
    profileEl.className = `pill ${prof.cls}`;

    const guideEl = $("dyGuide");
    const isReady = d.profile_status === "ready" || d.login === "已登录";
    const isPaused = Boolean(d.available && d.paused);
    guideEl.classList.toggle("is-ready", isReady);
    $("btnDyQr").classList.toggle("btn-primary", !isReady);
    guideEl.classList.toggle("is-paused", isPaused);

    const hintEl = $("dyGuideHint");
    hintEl.textContent = isPaused
      ? `暂停原因：${d.pause_reason || "触发登录或风控校验，完成后可点击右侧按钮恢复。"}`
      : !isReady ? "扫码后登录资料仅保存在本机。" : d.pause_reason || (d.enabled ? "登录资料已就绪，按计划自动冲浪。资料仅保存在本机。" : "定时冲浪已关闭，可在分享设置里开启。");
    hintEl.classList.toggle("st-warn-text", isPaused);
    profileEl.title = hintEl.textContent;
    guideEl.classList.toggle("is-compact", isReady && !isPaused && !d.pause_reason);

    $("btnDyUnpause").hidden = !isPaused;
    renderDouyinHistory();
    renderTopbar();
  }

  function renderOverviewStage() {
    const ov = state.overview || {};
    const acct = ov.account || {};
    const surf = ov.surf || {};
    const tb = getTiebaData();
    const media = ov.media || {};

    $("kpiDouyinCard").hidden = !ov.douyin?.available;
    if (ov.douyin?.available) $("kpiDouyinCard").innerHTML = douyinSummary(ov.douyin, true);

    // 暂停横幅（SVG 图标替代 emoji）
    const alerts = [];
    if (surf.breaker?.active) {
      alerts.push(`
      <div class="breaker-banner">
        <div class="breaker-copy">
          <div class="breaker-title">${SVG_ALERT_ICO}<span>B 站互动已暂停</span>${surf.breaker.until_str ? `<span class="pill pill-xs pill-warn tnum">至 ${esc(surf.breaker.until_str)}</span>` : ""}</div>
          <div class="breaker-desc">${esc(surf.breaker.reason || "已自动暂停互动以保护账号安全")}</div>
        </div>
        <button class="btn btn-warn btn-sm" type="button" data-top-act="bili-reset-breaker">恢复 B 站互动</button>
      </div>
    `);
    }
    if (tb.breaker?.active) {
      alerts.push(`
      <div class="breaker-banner">
        <div class="breaker-copy">
          <div class="breaker-title">${SVG_ALERT_ICO}<span>贴吧暂停发帖与回复</span></div>
          <div class="breaker-desc">${esc(tb.breaker.reason || "触发安全验证或疑似暗吞保护")}</div>
        </div>
        <button class="btn btn-warn btn-sm" type="button" data-top-act="tieba-reset-breaker">恢复贴吧互动</button>
      </div>
    `);
    }
    const alertBox = $("overviewAlerts");
    alertBox.innerHTML = alerts.join("");
    alertBox.hidden = !alerts.length;

    renderRhythmClock();

    // 1. B 站 KPI 卡
    const funnel = surf.funnel || {};
    const biliLimit = num(surf.daily_watch_limit, 20);
    const biliWatched = num(surf.today_watched);
    const biliPct = biliLimit > 0 ? clamp(Math.round((biliWatched / biliLimit) * 100), 0, 100) : 0;
    const biliModeCn =
      surf.schedule?.mode === "companion" && surf.companion_state?.available
        ? "跟随陪伴作息"
        : surf.schedule?.mode === "manual"
          ? "固定时间点"
          : "自动安排";
    $("kpiBiliCard").innerHTML = `
    <div class="pulse-head">
      <div class="pulse-title-group">
        <span class="pulse-title">B 站冲浪</span>
        <span class="pill pill-xs ${acct.logged_in ? "pill-bili" : "pill-warn"}">${esc(acct.logged_in ? acct.uname_masked || "已登录" : "未登录")}</span>
      </div>
      <span class="pill pill-xs pill-muted">${esc(surf.enabled === false ? "定时已暂停" : biliModeCn)}</span>
    </div>
    <div class="ov-kpi-hero">
      <div class="ov-kpi-primary">
        <div class="ov-kpi-num tnum">${biliWatched}<span class="ov-kpi-denom">/ ${biliLimit}</span></div>
        <div class="ov-kpi-label">今日已看视频</div>
      </div>
      <span class="ov-meta-text tnum">${biliPct}% 每日上限</span>
    </div>
    <div class="ov-kpi-meter">
      <div class="meter-track" role="progressbar" aria-label="B 站今日看片进度" aria-valuenow="${biliWatched}" aria-valuemin="0" aria-valuemax="${Math.max(1, biliLimit)}">
        <div class="meter-fill is-bili" style="width:${biliPct}%"></div>
      </div>
    </div>
    <div class="ov-kpi-substats tnum">
      <div class="ov-substat"><span class="ov-substat-val">${num(surf.today_likes)}</span><span class="ov-substat-lbl">点赞</span></div>
      <div class="ov-substat"><span class="ov-substat-val">${num(surf.today_comments)}</span><span class="ov-substat-lbl">主动短评</span></div>
      <div class="ov-substat"><span class="ov-substat-val">${num(surf.today_shares)}</span><span class="ov-substat-lbl">私聊推片</span></div>
    </div>
    <div class="pulse-foot">
      <span class="ov-kpi-foot-note tnum" title="仅字幕 ${num(funnel.l1_subtitle_only)} · 结合画面 ${num(funnel.l2_visual_audio) + num(funnel.l2_visual_only)}">仅字幕 ${num(funnel.l1_subtitle_only)} · 画面 ${num(funnel.l2_visual_audio) + num(funnel.l2_visual_only)}</span>
      <div class="pulse-actions">
        <button class="btn btn-sm" type="button" data-top-act="bili-run" ${surf.running || surf.queued || !acct.logged_in || !surf.enabled ? "disabled" : ""}>${surf.running ? "刷片中…" : "立即刷一轮"}</button>
        <button class="btn btn-ghost btn-sm" type="button" data-jump-stage="bili">进入 →</button>
      </div>
    </div>
  `;

    // 2. 贴吧 KPI 卡
    const tbAuth = TIEBA_AUTH_META[tb.auth_status] || TIEBA_AUTH_META.unknown;
    const tbToday = tb.today || {};
    const tbPub = num(tbToday.verified_public);
    const tbShad = num(tbToday.shadowbanned);
    const tbRate = tbPub + tbShad > 0 ? `${Math.round((tbPub / (tbPub + tbShad)) * 100)}%` : null;
    const tbReplies = num(tbToday.replies);
    const tbReplyLimit = num(tbToday.reply_limit, 25);
    const tbPct = tbReplyLimit > 0 ? clamp(Math.round((tbReplies / tbReplyLimit) * 100), 0, 100) : 0;
    const tbSchedMode =
      tb.schedule?.schedule_mode || (tb.schedule?.round_times?.length && !tb.schedule?.auto_schedule ? "fixed" : "companion");
    const tbModeCn =
      tbSchedMode === "companion" && tb.schedule?.companion_state?.available
        ? "跟随陪伴作息"
        : tbSchedMode === "fixed"
          ? "固定时间点"
          : "自动安排";
    $("kpiTiebaCard").innerHTML = `
    <div class="pulse-head">
      <div class="pulse-title-group">
        <span class="pulse-title">贴吧冲浪</span>
        <span class="pill pill-xs ${tbAuth.pill}">${esc(tb.account?.name || tbAuth.label)}</span>
      </div>
      <span class="pill pill-xs pill-muted tnum">常驻 ${num(tb.schedule?.bars?.length)} 吧</span>
      <span class="pill pill-xs pill-muted tnum">只读 ${num(tb.schedule?.read_only_bars?.length)} 吧</span>
    </div>
    <div class="ov-kpi-hero">
      <div class="ov-kpi-primary">
        <div class="ov-kpi-num tnum">${tbReplies}<span class="ov-kpi-denom">/ ${tbReplyLimit}</span></div>
        <div class="ov-kpi-label">今日回帖数</div>
      </div>
      <span class="ov-meta-text">${esc(tbModeCn)}</span>
    </div>
    <div class="ov-kpi-meter">
      <div class="meter-track" role="progressbar" aria-label="贴吧今日回帖进度" aria-valuenow="${tbReplies}" aria-valuemin="0" aria-valuemax="${Math.max(1, tbReplyLimit)}">
        <div class="meter-fill is-tieba" style="width:${tbPct}%"></div>
      </div>
    </div>
    <div class="ov-kpi-substats tnum">
      <div class="ov-substat"><span class="ov-substat-val">${num(tbToday.reads)}</span><span class="ov-substat-lbl">浏览帖子</span></div>
      <div class="ov-substat"><span class="ov-substat-val">${metric(tbRate)}</span><span class="ov-substat-lbl">公开可见率</span></div>
      <div class="ov-substat"><span class="ov-substat-val">${num(tbToday.signs)}</span><span class="ov-substat-lbl">今日签到</span></div>
    </div>
    <div class="pulse-foot">
      <span class="ov-kpi-foot-note tnum" title="公开 ${tbPub} · 疑似暗吞 ${tbShad} · 模型 ${num(tbToday.model_calls)}/${num(tbToday.model_limit, 240)}">公开 ${tbPub} · 暗吞 ${tbShad} · 调用 ${num(tbToday.model_calls)}/${num(tbToday.model_limit, 240)}</span>
      <div class="pulse-actions">
        <button class="btn btn-sm" type="button" data-top-act="tieba-run" ${tb.round_running || !state.tiebaAvailable || !canVisitTieba(tb) ? "disabled" : ""}>${tb.round_running ? "逛吧中…" : "立即逛一轮"}</button>
        <button class="btn btn-ghost btn-sm" type="button" data-jump-stage="tieba">进入 →</button>
      </div>
    </div>
  `;

    // 3. 媒体解析 KPI 卡
    const tc = media.today_counts || {};
    const mediaTotal = num(tc.video) + num(tc.card) + num(tc.image_doc) + num(tc.media);
    const platforms = visiblePlatforms(media.platforms);
    const enabledPlats = platforms.filter((p) => p.enabled).length;
    const totalPlats = platforms.length;
    const cacheUsed = num(media.rewatch_cached_count);
    const cacheCap = num(media.rewatch_capacity, 8);
    const cachePct = cacheCap > 0 ? clamp(Math.round((cacheUsed / cacheCap) * 100), 0, 100) : 0;
    const sttLabel = media.stt_provider_id || (media.stt_ready ? "语音转写" : "自动");
    $("kpiMediaCard").innerHTML = `
    <div class="pulse-head">
      <div class="pulse-title-group">
        <span class="pulse-title">媒体解析</span>
        ${media.codex_gateway_up == null ? "" : `<span class="pill pill-xs ${media.codex_gateway_up ? "pill-media" : "pill-warn"}">网关${media.codex_gateway_up ? "在线" : "离线"}</span>`}
      </div>
      <span class="pill pill-xs pill-muted tnum">已启用 ${enabledPlats}/${totalPlats}</span>
    </div>
    <div class="ov-kpi-hero">
      <div class="ov-kpi-primary">
        <div class="ov-kpi-num tnum">${mediaTotal}<span class="ov-kpi-denom">次</span></div>
        <div class="ov-kpi-label">今日媒体解析</div>
      </div>
      <span class="ov-meta-text tnum">重看缓存 ${cacheUsed} / ${cacheCap}</span>
    </div>
    <div class="ov-kpi-meter">
      <div class="meter-track" role="progressbar" aria-label="重看缓存占用" aria-valuenow="${cacheUsed}" aria-valuemin="0" aria-valuemax="${Math.max(1, cacheCap)}">
        <div class="meter-fill is-media" style="width:${cachePct}%"></div>
      </div>
    </div>
    <div class="ov-kpi-substats tnum">
      <div class="ov-substat"><span class="ov-substat-val">${num(tc.video)}</span><span class="ov-substat-lbl">视频音画</span></div>
      <div class="ov-substat"><span class="ov-substat-val">${num(tc.card)}</span><span class="ov-substat-lbl">分享卡片</span></div>
      <div class="ov-substat"><span class="ov-substat-val">${num(tc.image_doc)}</span><span class="ov-substat-lbl">长图文档</span></div>
    </div>
    <div class="pulse-foot">
      <span class="ov-kpi-foot-note" title="视觉模型 ${esc(media.visual_provider_id || "自动选择")} · 图文 ${num(tc.media)} 次 · 转写 ${esc(sttLabel)} · 必剪${media.enable_bcut ? "开启" : "关闭"}">图文 ${num(tc.media)} · 转写 ${esc(sttLabel)} · 必剪${media.enable_bcut ? "开" : "关"}</span>
      <div class="pulse-actions">
        <button class="btn btn-ghost btn-sm" type="button" data-jump-stage="media">查看诊断 →</button>
      </div>
    </div>
  `;

    markZeroCounts($("stageOverview"), ".ov-kpi-num, .ov-substat-val");
    renderOverviewRecent();
  }

  function renderOverviewRecent() {
    const biliBox = $("overviewRecentBili");
    const watches = state.watches.slice(0, 4);
    if (!watches.length) {
      biliBox.innerHTML = '<div class="empty-state is-compact">暂无近期 B 站看片记录</div>';
    } else {
      biliBox.innerHTML = watches
        .map((row) => {
          const pic = safeUrl(row.pic);
          const scoreStr = row.score > 0 ? num(row.score).toFixed(1) : "";
          return `
          <div class="saved-recent">
            <button class="recent-item" type="button" data-open-bili="${esc(watchKey(row))}">
              <div class="recent-thumb">
                ${
                  pic
                    ? `<img src="${esc(pic)}" alt="" loading="lazy" referrerpolicy="no-referrer" data-cover-fallback="1" />`
                    : '<span class="watch-cover-ph" aria-hidden="true"></span>'
                }
              </div>
              <div class="recent-body">
                <div class="recent-title" title="${esc(row.title)}">${esc(row.title)}</div>
                <div class="recent-sub">${esc(row.my_reaction || row.objective_fact || row.author || row.bvid)}</div>
                <div class="recent-meta tnum">
                  <span>${esc(row.time_str || "")}</span>
                  ${row.tname ? `<span>· ${esc(row.tname)}</span>` : ""}
                  ${scoreStr ? `<span class="score-pill ${row.score >= 8.5 ? "is-high" : ""}">${esc(scoreStr)}</span>` : ""}
                </div>
              </div>
            </button>${savedActions("bilibili", row, true)}
          </div>
        `;
        })
        .join("");
    }

    const tiebaBox = $("overviewRecentTieba");
    const threads = state.tiebaThreads.slice(0, 4);
    if (!threads.length) {
      tiebaBox.innerHTML = '<div class="empty-state is-compact">暂无近期贴吧互动记录</div>';
    } else {
      tiebaBox.innerHTML = threads
        .map((th) => {
          const latest = th.entries?.[th.entries.length - 1] || th.entries?.[0] || {};
          const st = TIEBA_STATUS_META[latest.status] || TIEBA_STATUS_META.unknown;
          return `
          <div class="saved-recent">
            <button class="recent-item" type="button" data-open-tieba="${esc(th.tid)}">
              <div class="recent-body">
                <div class="recent-title" title="${esc(th.title || "贴吧原帖")}">${esc(th.title || "贴吧原帖")}</div>
                <div class="recent-sub">${esc(latest.content || th.digest_text || "")}</div>
                <div class="recent-meta tnum">
                  <span class="pill pill-xs pill-tieba">${esc(normalizeBarName(th.bar || "贴吧"))}</span>
                  <span class="pill pill-xs ${st.pill}">${esc(st.label)}</span>
                  <span>共 ${num(th.floor_count || th.entries?.length, 1)} 条</span>
                  <span>· ${esc(formatTs(th.latest_ts || latest.ts))}</span>
                </div>
              </div>
            </button>${savedActions("tieba", th, true)}
          </div>
        `;
        })
        .join("");
    }
  }

  /* ───────────────────── Stage 2: Bilibili Surf ───────────────────── */

  function renderBiliBreaker() {
    const breaker = state.overview?.surf?.breaker || {};
    const el = $("biliBreakerBanner");
    if (!breaker.active) {
      el.hidden = true;
      return;
    }
    el.hidden = false;
    el.innerHTML = `
      <svg class="st-banner-ico" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path>
        <line x1="12" y1="9" x2="12" y2="13"></line>
        <line x1="12" y1="17" x2="12.01" y2="17"></line>
      </svg>
      <div class="breaker-copy">
        <div class="breaker-title">
          <span>B 站暂时停止互动</span>
          ${breaker.until_str ? `<span class="pill pill-xs pill-warn tnum">冷却至 ${esc(breaker.until_str)}</span>` : ""}
        </div>
        <div class="breaker-desc">${esc(breaker.reason || "平台暂时限制了互动，请稍后再试。")}</div>
      </div>
      <button class="btn btn-warn btn-sm" type="button" data-top-act="bili-reset-breaker">恢复互动</button>
    `;
  }

  function markZeroCounts(root, selector) {
    root.querySelectorAll(selector).forEach(el => {
      el.classList.toggle("is-zero", /^0(?:\s|\/|$)/.test(el.firstChild?.textContent.trim() || ""));
    });
  }

  function renderBiliSubnav() {
    document.querySelectorAll("[data-bili-tab]").forEach((btn) => {
      const active = btn.dataset.biliTab === state.biliTab;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });

    $("watchTools").hidden = state.biliTab !== "watches";
    $("paneWatches").hidden = state.biliTab !== "watches";
    $("paneWatchlist").hidden = state.biliTab !== "watchlist";
    $("paneDynamics").hidden = state.biliTab !== "dynamics";
    $("paneVerify").hidden = state.biliTab !== "verify";
    renderWatchPager();

    $("cntWatches").textContent = String(state.watches.length);
    $("cntWatchlist").textContent = String(
      state.watchlist.filter((i) => i.status === "pending" || i.status === "running").length
    );
    $("cntDynamics").textContent = String(state.dynamics.items?.length || 0);
    $("cntVerify").textContent = String(
      (state.verifyPm.verifications?.length || 0) + (state.verifyPm.pms?.length || 0)
    );
    markZeroCounts($("stageBili"), ".count-tag");
  }

  function renderWatchPager() {
    const bar = $("watchPager");
    const btn = $("btnMoreWatches");
    const show = state.biliTab === "watches" && (state.watchHasMore || state.watches.length > 0);
    bar.hidden = !show;
    if (!show) return;
    $("watchPagerMeta").textContent = `已加载 ${state.watches.length} 条观看记录`;
    btn.hidden = !state.watchHasMore;
    btn.disabled = state.watchLoading;
    btn.textContent = state.watchLoading ? "加载中…" : "加载更多";
  }

  function renderWatches(rows = state.watches, append = false) {
    const container = $("paneWatches");
    if (!state.watches.length) {
      container.innerHTML = `
        <div class="empty-state">
          <h3 class="empty-title">暂无匹配的看片记录</h3>
          <p>可以调整筛选条件，或点击右上角「立即刷一轮」开始冲浪。</p>
        </div>
      `;
      return;
    }

    const html = rows
      .map((row) => {
        const key = watchKey(row);
        const open = state.expandedWatches.has(key);
        const ev = EVIDENCE_BADGE[row.evidence_level] || EVIDENCE_BADGE.metadata_only;
        const scoreVal = row.score > 0 ? num(row.score) : null;
        const scoreText = scoreVal != null ? scoreVal.toFixed(1) : "";
        const scoreTier = scoreVal != null ? (scoreVal >= 9 ? "is-top" : scoreVal >= 8 ? "is-high" : "") : "";
        const bvidSafe = safeBvid(row.bvid);
        const page = watchPage(row.page);
        const biliUrl = bvidSafe ? `https://www.bilibili.com/video/${bvidSafe}${page > 1 ? "?p=" + page : ""}` : "";
        const pic = safeUrl(row.pic);
        const marks = (row.actions || [])
          .filter((a) => Object.hasOwn(ACTION_LABELS, a))
          .map((a) => `<span class="mark-pill ${ACTION_LABELS[a].cls}">${ACTION_LABELS[a].text}</span>`)
          .join("");

        const topVerify = Array.isArray(row.verifies) && row.verifies.length ? row.verifies[0] : null;
        const verifyPill = topVerify
          ? `<span class="pill pill-xs ${topVerify.status === "public" ? "pill-ok" : topVerify.status === "hidden" ? "pill-danger" : "pill-warn"}">${esc(topVerify.status_cn || "待检查可见性")}</span>`
          : "";

        // 统一三端详情结构：「摘要 / 感想 / 依据」置于 .ui-inset
        const noteBlocks = [];
        if (String(row.objective_fact || "").trim()) {
          noteBlocks.push(`<div class="note-box ui-inset"><div class="note-label">摘要</div><div class="note-text">${esc(row.objective_fact)}</div></div>`);
        }
        const reactions = [...new Set([row.my_reaction, row.comment].filter((text) => String(text || "").trim()))];
        if (reactions.length) {
          noteBlocks.push(`<div class="note-box ui-inset"><div class="note-label">感想</div>${reactions.map((text) => `<div class="note-text">${esc(text)}</div>`).join("")}</div>`);
        }
        const basisParts = [];
        if (String(row.evidence_cn || ev.text).trim()) basisParts.push(`内容来源：${row.evidence_cn || ev.text}`);
        if (String(row.comment_vibe || "").trim()) basisParts.push(`评论区风向：${row.comment_vibe}`);
        if (basisParts.length) {
          noteBlocks.push(`<div class="note-box ui-inset"><div class="note-label">依据</div>${basisParts.map((text) => `<div class="note-text">${esc(text)}</div>`).join("")}</div>`);
        }

        const bvidActions = Array.isArray(row.bvid_actions) ? row.bvid_actions : [];
        const verifies = Array.isArray(row.verifies) ? row.verifies : [];
        let interactHtml = "";
        if (bvidActions.length || verifies.length) {
          const actionKindCn = { comment: "主动短评", reply: "评论追评", share: "推给主人", like: "点赞", favorite: "收藏", follow: "关注 UP" };
          const itemsHtml = [
            ...bvidActions.map((a) => `
              <div class="bvid-interact-item">
                <div class="bvid-interact-head">
                  <span class="pill pill-xs ${a.kind === "share" ? "pill-bili" : "pill-ocean"}">${esc(actionKindCn[a.kind] || a.kind)}</span>
                  <span class="section-meta tnum">${esc(a.time_str || "")}</span>
                </div>
                ${a.reply_to_text ? `<div class="peer-quote">${a.peer_name ? `<span class="peer-quote-author">@${esc(a.peer_name)}：</span>` : ""}${esc(a.reply_to_text)}</div>` : ""}
                ${a.text ? `<div class="bvid-interact-text">${esc(a.text)}</div>` : ""}
              </div>
            `),
            ...verifies.map((v) => {
              const cls = v.status === "public" ? "pill-ok" : v.status === "hidden" ? "pill-danger" : "pill-warn";
              return `
                <div class="bvid-interact-item">
                  <div class="bvid-interact-head">
                    <span class="pill pill-xs ${cls}">检查可见性 · ${esc(v.status_cn || "待检查可见性")}</span>
                    <span class="section-meta tnum">90s：${metric(v.check_90s)} · 10m：${metric(v.check_10m)} · ${esc(v.time_str || "")}</span>
                  </div>
                  ${v.comment_text && !bvidActions.some((a) => a.text === v.comment_text) ? `<div class="bvid-interact-text">${esc(v.comment_text)}</div>` : ""}
                </div>
              `;
            }),
          ].join("");
          interactHtml = `
            <div class="bvid-interact-box ui-inset">
              <div class="note-label">本片站内互动、追评与检查可见性记录</div>
              <div class="bvid-interact-list">${itemsHtml}</div>
            </div>
          `;
        }

        const tagsHtml = (row.tags || []).map((t) => `<span class="mark-pill">#${esc(t)}</span>`).join("");

        return `
          <article class="watch-entry st-entry ${open ? "is-open" : ""}" data-watch-key="${esc(key)}">
            <div class="saved-watch">
              <button class="watch-row st-row" type="button" data-toggle-watch="${esc(key)}" aria-expanded="${open ? "true" : "false"}">
                <div class="watch-cover">
                  ${pic
                    ? `<img src="${esc(pic)}" alt="" loading="lazy" referrerpolicy="no-referrer" data-cover-fallback="1" />`
                    : `<div class="watch-cover-ph" aria-hidden="true"></div>`}
                </div>
                <div class="watch-main-col">
                  <div class="watch-title-line">
                    <span class="cell-title" title="${esc(row.title)}">${esc(row.title)}</span>
                  </div>
                  <div class="watch-meta-line tnum">
                    ${row.author ? `<span>${esc(row.author)}</span>` : ""}
                    ${row.tname ? `<span>· ${esc(row.tname)}</span>` : ""}
                    <span>${row.author || row.tname ? "· " : ""}${metric(row.time_str)}</span>
                  </div>
                </div>
                <span class="cell-preview" title="${esc(row.my_reaction || row.objective_fact || "")}">${esc(row.my_reaction || row.objective_fact || "")}</span>
                <span class="st-row-aside">
                  ${scoreText ? `<span class="score-pill tnum ${scoreTier}">${metric(scoreText)}</span>` : ""}
                  <span class="ev-badge ${ev.cls}">${esc(ev.text)}</span>
                  ${marks || verifyPill ? `<span class="cell-marks">${marks}${verifyPill}</span>` : ""}
                </span>
                <span class="chevron" aria-hidden="true"></span>
              </button>
              ${savedActions("bilibili", row, true)}
            </div>

            <div class="watch-detail" ${open ? "" : "hidden"}>
              <div class="watch-detail-top">
                ${pic ? `<div class="watch-detail-cover"><img src="${esc(pic)}" alt="" loading="lazy" referrerpolicy="no-referrer" data-cover-fallback="1" /></div>` : ""}
                <div class="watch-detail-info">
                  <h4 class="watch-detail-title">
                    ${biliUrl ? `<a href="${esc(biliUrl)}" target="_blank" rel="noopener noreferrer">${esc(row.title)} ↗</a>${copyLinkButton(biliUrl)}` : esc(row.title)}
                  </h4>
                  <div class="watch-detail-meta tnum">
                    <span class="mono">${esc(row.bvid)}</span>
                    ${row.author ? `<span>UP主：${esc(row.author)}</span>` : ""}
                    ${row.tname ? `<span class="pill pill-xs pill-muted">${esc(row.tname)}</span>` : ""}
                    <span class="ev-badge ${ev.cls}">${esc(ev.text)}</span>
                    <span>${esc(row.time_str || "")}</span>
                  </div>
                  ${tagsHtml ? `<div class="watch-detail-tags">${tagsHtml}</div>` : ""}
                </div>
              </div>

              ${noteBlocks.length
                ? `<div class="notes-grid">${noteBlocks.join("")}</div>`
                : `<div class="section-meta">仅有基本信息</div>`}
              ${interactHtml}
            </div>
          </article>
        `;
      })
      .join("");

    if (append) container.insertAdjacentHTML("beforeend", html);
    else container.innerHTML = html;
    alignCopyLinks(container, ".watch-entry");
  }

  function renderWatchlist() {
    const box = $("listWatchlist");
    if (!state.watchlist.length) {
      box.innerHTML = `
        <div class="empty-state">
          <h3 class="empty-title">72h 待看单为空</h3>
          <p>在上方贴入 BV 号或链接，会在清醒空闲窗口自动补看并带原话回聊。</p>
        </div>
      `;
      return;
    }
    const statusMap = {
      pending: { text: "待补看", cls: "pill-ocean" },
      running: { text: "补看中", cls: "pill-warn" },
      done: { text: "已完成", cls: "pill-ok" },
      cancelled: { text: "已移除", cls: "pill-muted" },
      expired: { text: "已过期", cls: "pill-muted" },
    };
    box.innerHTML = state.watchlist
      .map((item) => {
        const st = statusMap[item.status] || { text: item.status || "待补看", cls: "pill-muted" };
        const canRemove = item.status === "pending";
        return `
          <div class="flat-row">
            <div class="flat-main">
              <span class="pill pill-xs ${st.cls}">${esc(st.text)}</span>
              <div class="flat-copy">
                <div class="flat-title">${esc(item.title || item.bvid || item.video_ref)}</div>
                ${item.owner_note || item.result ? `<div class="flat-sub">${esc(item.owner_note || "")}${item.owner_note && item.result ? " · " : ""}${esc(item.result || "")}</div>` : ""}
              </div>
            </div>
            <div class="flat-meta tnum">
              <span class="mono">${esc(item.bvid || "")}</span>
              <span>${esc(item.created_str || "")}</span>
              ${canRemove ? `<button class="btn btn-ghost btn-sm" type="button" data-del-watchlist="${esc(item.key)}">移除</button>` : ""}
            </div>
          </div>
        `;
      })
      .join("");
  }

  function renderDynamics() {
    const dyn = state.dynamics || { items: [], summary: {} };
    const sum = dyn.summary || {};
    $("dynamicsSummary").textContent =
      sum.limit !== undefined ? `今日已发 ${num(sum.today)} / ${num(sum.limit)}` : `共 ${num(dyn.items?.length)} 条`;
    const box = $("listDynamics");
    if (!dyn.items?.length) {
      box.innerHTML = `
        <div class="empty-state">
          <h3 class="empty-title">暂无近期空间动态</h3>
          <p>在「设置 → B 站策略与口味」中开启每日空间动态后，会在允许时段分享当天印象最深的小事。</p>
        </div>
      `;
      return;
    }
    box.innerHTML = dyn.items
      .map((item) => {
        const cls = item.status === "done" ? "pill-ok" : item.status === "skipped" ? "pill-muted" : "pill-warn";
        const links = (item.linked_bvids || [])
          .map((bv) => safeBvid(bv))
          .filter(Boolean)
          .map((bv) => `<a class="mono" href="https://www.bilibili.com/video/${bv}" target="_blank" rel="noopener noreferrer">${bv} ↗</a>${copyLinkButton(`https://www.bilibili.com/video/${bv}`)}`)
          .join(" ");
        return `
          <div class="flat-row">
            <div class="flat-main">
              <span class="pill pill-xs ${cls}">${esc(item.status_cn || (item.status === "done" ? "已发布" : "已跳过"))}</span>
              <div class="flat-copy">
                <div class="flat-title st-flat-body">${esc(item.content || "")}</div>
                ${links ? `<div class="flat-sub">关联视频：${links}</div>` : ""}
              </div>
            </div>
            <div class="flat-meta tnum">${esc(item.time_str || formatTs(item.ts))}</div>
          </div>
        `;
      })
      .join("");
  }

  function renderVerifyAndPm() {
    const vp = state.verifyPm || { verifications: [], pms: [], summary: {} };
    const sum = vp.summary || {};
    $("verifySummary").textContent = `公开 ${num(sum.verify_public)} · 待检 ${num(sum.verify_pending)} · 异常 ${num(sum.verify_hidden)}`;
    $("pmSummary").textContent = `今日 ${num(sum.pm_today)}/${num(sum.pm_limit, 15)} · 静态拦截 ${num(sum.pm_blocked)}`;

    const pBox = $("listPms");
    if (!vp.pms?.length) {
      pBox.innerHTML = `<div class="empty-state is-compact">暂无近期简易私信记录</div>`;
    } else {
      pBox.innerHTML = vp.pms
        .map((row) => {
          const blocked = row.status === "blocked";
          const replyText = String(row.reply_text || row.reply || "").trim();
          const stCls = blocked ? "pill-danger" : replyText ? "pill-ok" : "pill-muted";
          const stTxt = blocked ? "已拦截" : replyText ? "已回复" : "已跳过";
          return `
            <div class="flat-row">
              <div class="flat-main">
                <span class="pill pill-xs ${stCls}">${stTxt}</span>
                <div class="flat-copy">
                  <div class="flat-title">${esc(row.peer_masked || "B 站网友")}：${esc(row.incoming || "（空内容）")}</div>
                  ${blocked
                    ? `<div class="flat-sub st-danger-text">拦截原因：${esc(row.blocked_reason || "疑似外链或隐私内容")}</div>`
                    : replyText
                      ? `<div class="pm-reply-bubble">我方回复：${esc(replyText)}</div>`
                      : `<div class="flat-sub">已读无需回复</div>`}
                </div>
              </div>
              <div class="flat-meta tnum">${esc(row.time_str || "")}</div>
            </div>
          `;
        })
        .join("");
    }

    const vBox = $("listVerifications");
    if (!vp.verifications?.length) {
      vBox.innerHTML = `<div class="empty-state is-compact">暂无近期评论检查可见性记录</div>`;
    } else {
      vBox.innerHTML = vp.verifications
        .map((row) => {
          const cls = row.status === "public" ? "pill-ok" : row.status === "hidden" ? "pill-danger" : "pill-warn";
          const bvidSafe = safeBvid(row.bvid);
          return `
            <div class="flat-row">
              <div class="flat-main">
                <span class="pill pill-xs ${cls}">${esc(row.status_cn || "待检查可见性")}</span>
                <div class="flat-copy">
                  <div class="flat-title">${esc(row.comment_text || row.title || row.bvid)}</div>
                  <div class="flat-sub">
                    ${esc(row.title || row.bvid)} · 90s：${metric(row.check_90s)} · 10m：${metric(row.check_10m)}
                  </div>
                </div>
              </div>
              <div class="flat-meta tnum">
                ${bvidSafe ? `<a class="mono" href="https://www.bilibili.com/video/${bvidSafe}" target="_blank" rel="noopener noreferrer">${bvidSafe}</a>${copyLinkButton(`https://www.bilibili.com/video/${bvidSafe}`)}` : `<span class="mono">${esc(row.bvid || "")}</span>`}
                <span>${esc(row.time_str || "")}</span>
              </div>
            </div>
          `;
        })
        .join("");
    }
  }

  function renderBiliDiagnostics() {
    const surf = state.overview?.surf || {};
    const sched = surf.schedule || {};
    const funnel = surf.funnel || {};
    const comp = surf.companion_state || {};

    let metaText = "";
    if (sched.mode === "companion") {
      if (comp.available) {
        const act = comp.silent ? "睡眠静默中" : comp.busy ? "日程忙碌中" : comp.idle_ready ? "当前空闲" : "近期暂缓分享";
        metaText = `陪伴作息联动 · ${act}`;
      } else {
        metaText = `独立作息 · 静默时段 ${sched.sleep_start || "23:00"}–${sched.sleep_end || "08:30"}`;
      }
    } else {
      const modeCn = sched.mode === "manual" ? "手动时间点" : "自动安排";
      const nextPart = sched.next_round_time ? ` · 下一轮 ${sched.next_round_time}` : "";
      metaText = `${modeCn} · 静默 ${sched.sleep_start || "23:00"}–${sched.sleep_end || "08:30"}${nextPart}`;
    }
    $("diagSummaryMeta").textContent = metaText;

    const roundLabel = { done: "已完成", running: "执行中", pending: "待执行", elapsed: "已过点", skipped: "已跳过" };
    const rounds = Array.isArray(sched.rounds) ? sched.rounds : [];
    if (rounds.length) {
      $("scheduleStrip").innerHTML = rounds
        .map((r) => `<span class="round-chip is-${esc(r.status || "pending")}">${esc(r.time)} · ${esc(roundLabel[r.status] || r.status)}</span>`)
        .join("");
    } else if (sched.mode === "companion" && comp.available) {
      $("scheduleStrip").innerHTML = `<span class="section-meta">跟随陪伴作息，空闲时开始浏览。</span>`;
    } else {
      $("scheduleStrip").innerHTML = `<span class="section-meta">今天还没有安排浏览时间</span>`;
    }

    const total = Math.max(1, num(funnel.total_today));
    const l1 = num(funnel.l1_subtitle_only);
    const l2 = num(funnel.l2_visual_audio) + num(funnel.l2_visual_only);
    const meta = num(funnel.metadata_only);
    $("funnelBar").innerHTML = funnel.total_today
      ? `<div class="funnel-seg-l1" style="width:${(l1 / total) * 100}%"></div>
         <div class="funnel-seg-l2" style="width:${(l2 / total) * 100}%"></div>
         <div class="funnel-seg-meta" style="width:${(meta / total) * 100}%"></div>`
      : "";
    const stratMap = { auto_funnel: "按需抽帧", always_visual: "全部抽帧", subtitle_only: "仅字幕" };
    $("funnelLegend").innerHTML = `
      <span>策略：${esc(stratMap[funnel.strategy] || funnel.strategy || "按需抽帧")}</span>
      <span>只读字幕：${l1}</span>
      <span>结合画面深看：${l2}（上限 ${num(funnel.frame_limit, 8)} 格）</span>
      <span>仅简介拦截：${meta}</span>
    `;
  }

  /* ───────────────────── Stage 3: Tieba Single-DOM Stage ───────────────────── */

  function renderTiebaHeader() {
    $("tiebaUnavailable").hidden = state.tiebaAvailable;
    $("tiebaMainWrap").hidden = !state.tiebaAvailable;
    if (!state.tiebaAvailable) {
      $("tiebaUnavailableReason").textContent = state.tiebaUnavailableReason || "贴吧冲浪模块当前未就绪";
      return;
    }

    const tb = getTiebaData();
    const auth = TIEBA_AUTH_META[tb.auth_status] || TIEBA_AUTH_META.unknown;
    const acc = tb.account || {};
    const pills = [
      `<span class="pill ${auth.pill}"><span class="dot ${auth.dot}"></span><strong>${esc(auth.label)}</strong></span>`,
    ];
    if (acc.name || acc.uid_masked) {
      pills.push(
        `<span class="pill"><strong>${esc(acc.name || "贴吧账号")}</strong>${acc.uid_masked ? ` <span class="mono tnum st-uid-masked">${esc(acc.uid_masked)}</span>` : ""}</span>`
      );
    } else {
      pills.push(`<button class="status-pill is-clickable" type="button" data-top-act="tieba-qr">扫码登录贴吧</button>`);
    }
    if (acc.tb_age !== undefined && acc.tb_age !== null && String(acc.tb_age).trim() !== "") {
      const rawAge = String(acc.tb_age).trim();
      pills.push(`<span class="pill tnum">吧龄 ${esc(rawAge.includes("年") ? rawAge : `${rawAge} 年`)}</span>`);
    }
    if (acc.name || num(acc.post_num) > 0) {
      pills.push(`<span class="pill tnum">累计发帖 ${num(acc.post_num)}</span>`);
    }
    const followed = Array.isArray(tb.followed_bars) ? tb.followed_bars : [];
    if (followed.length) {
      followed.forEach((b) => {
        const lvl = b.level_id !== undefined && b.level_id !== null ? `Lv.${num(b.level_id)}` : "";
        const xp = b.cur_score !== undefined && b.levelup_score !== undefined
          ? `<span class="bar-chip-xp tnum">${num(b.cur_score)}/${num(b.levelup_score)}</span>`
          : "";
        pills.push(`<span class="bar-chip">${esc(normalizeBarName(b.name))}${lvl ? ` <span>${esc(lvl)} ${esc(b.level_name || "")}</span>` : ""}${xp}</span>`);
      });
    } else if (Array.isArray(tb.schedule?.bars) && tb.schedule.bars.length) {
      const bars = tb.schedule.bars.map(normalizeBarName);
      const preview = bars.slice(0, 2).join("、");
      const label = preview.length > 16 ? `常驻 ${bars.length} 吧`
        : `常驻：${preview}${bars.length > 2 ? ` 等 ${bars.length} 吧` : ""}`;
      pills.push(`<span class="pill" title="${esc(bars.join("、"))}">${esc(label)}</span>`);
    }
    $("tiebaAccountPills").innerHTML = pills.join("");

    const today = tb.today || {};
    const pub = num(today.verified_public);
    const shad = num(today.shadowbanned);
    const rate = pub + shad > 0 ? `${Math.round((pub / (pub + shad)) * 100)}%` : null;
    $("tiebaTodayCompact").innerHTML = `
      <span>签到 <strong>${num(today.signs)}</strong></span>
      <span>读帖 <strong>${num(today.reads)}</strong></span>
      <span>公开率 <strong>${metric(rate)}</strong></span>
      <span>模型 <strong>${num(today.model_calls)}/${num(today.model_limit, 240)}</strong></span>
    `;
    markZeroCounts($("tiebaTodayCompact"), "strong");

    renderTiebaBreaker();
  }

  function renderTiebaBreaker() {
    const banner = $("tiebaBreakerBanner");
    const breaker = getTiebaData().breaker || {};
    clearInterval(state.tiebaBreakerTimer);
    state.tiebaBreakerTimer = null;
    if (!breaker.active) {
      banner.hidden = true;
      return;
    }
    banner.hidden = false;
    banner.innerHTML = `
      <svg class="st-banner-ico" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path>
        <line x1="12" y1="9" x2="12" y2="13"></line>
        <line x1="12" y1="17" x2="12.01" y2="17"></line>
      </svg>
      <div class="breaker-copy">
        <div class="breaker-title">
          <span>贴吧已暂停发帖与回复</span>
          <span id="tiebaBreakerEta" class="pill pill-xs pill-warn tnum"></span>
        </div>
        <div class="breaker-desc">${esc(breaker.reason || "触发贴吧安全验证或连续疑似暗吞，已自动暂停互动")}</div>
      </div>
      <button class="btn btn-warn btn-sm" type="button" data-top-act="tieba-reset-breaker">恢复互动</button>
    `;
    const tick = () => {
      const etaEl = $("tiebaBreakerEta");
      if (state.stage !== "tieba" || !etaEl) {
        clearInterval(state.tiebaBreakerTimer);
        state.tiebaBreakerTimer = null;
        return;
      }
      const ms = toEpochMs(breaker.until);
      etaEl.textContent = ms ? `${formatDurationCountdown(ms - Date.now())}（${formatTs(ms)}）` : "等待人工解除";
    };
    tick();
    if (state.stage === "tieba") {
      state.tiebaBreakerTimer = setInterval(tick, 1000);
    }
  }

  function renderTiebaSubnav() {
    document.querySelectorAll("[data-tieba-tab]").forEach((btn) => {
      const active = btn.dataset.tiebaTab === state.tiebaTab;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll("[data-tieba-mode]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.tiebaMode === state.tiebaViewMode);
    });

    $("tiebaViewTools").hidden = state.tiebaTab !== "threads";
    $("paneTiebaThreads").hidden = state.tiebaTab !== "threads";
    $("paneTiebaDigests").hidden = state.tiebaTab !== "digests";
    $("paneTiebaGallery").hidden = state.tiebaTab !== "gallery";
    $("paneTiebaBars").hidden = state.tiebaTab !== "bars";

    $("cntTiebaThreads").textContent = String(
      state.tiebaViewMode === "threads" ? state.tiebaThreads.length : state.tiebaActions.length
    );
    $("cntTiebaDigests").textContent = String(state.tiebaDigests.length);
    const badge = $("cntTiebaGallery");
    badge.hidden = state.tiebaGalleryStatus === "idle";
    badge.textContent = state.tiebaGalleryStatus === "ready"
      ? String(state.tiebaGallery.length + state.tiebaPeers.length)
      : state.tiebaGalleryStatus === "error" ? "加载失败" : "";
    $("cntTiebaBars").textContent = String(getMergedTiebaBarRules().length);
    markZeroCounts($("stageTieba"), ".count-tag");
  }

  function tiebaEntryKind(item) {
    if (item.kind === "new_thread") return "new_thread";
    return item.is_sub_reply ? "sub_reply" : "reply";
  }

  function isAbnormalTieba(item) {
    return ["shadowbanned", "rejected", "unknown"].includes(item.status);
  }

  function matchTiebaEntryFilter(item, filter) {
    if (filter === "all") return true;
    if (filter === "recommended") return Boolean(item.recommended_owner);
    if (filter === "drawn") return Boolean(item.drawn_id || item.drawn_url);
    if (filter === "abnormal") return isAbnormalTieba(item);
    return tiebaEntryKind(item) === filter;
  }

  function ensureLazyGalleryImage(drawnId) {
    if (!drawnId || state.tiebaImageCache.has(drawnId) || state.tiebaImagePending.has(drawnId)) return;
    state.tiebaImagePending.add(drawnId);
    apiGet("tieba/gallery/image", { id: drawnId })
      .then((res) => {
        const url = galleryImage(res);
        if (url) {
          state.tiebaImageCache.set(drawnId, url);
          document.querySelectorAll(`img[data-drawn-id="${cssEsc(drawnId)}"]`).forEach((img) => {
            img.src = url;
          });
        }
      })
      .catch(() => {})
      .finally(() => state.tiebaImagePending.delete(drawnId));
  }

  function renderTiebaFloorEntry(item, opts = {}) {
    const meta = TIEBA_STATUS_META[item.status] || TIEBA_STATUS_META.unknown;
    const kind = tiebaEntryKind(item);
    const kindBadge =
      kind === "new_thread"
        ? `<span class="pill pill-xs pill-ocean">新主题帖</span>`
        : kind === "sub_reply"
          ? `<span class="pill pill-xs pill-media">↳ 楼中楼</span>`
          : `<span class="pill pill-xs pill-muted">回主楼</span>`;

    let dueBadge = "";
    if (item.status === "sent" && item.due) {
      const diff = toEpochMs(item.due) - Date.now();
      if (diff > 0) {
        dueBadge = `<span class="pill pill-xs pill-tieba tnum">约 ${Math.max(1, Math.ceil(diff / 60000))}m 后检查可见性</span>`;
      }
    }

    const peerQuoteHtml =
      item.reply_to_text || item.peer_name
        ? `<div class="peer-quote">${item.peer_name ? `<span class="peer-quote-author">@${esc(item.peer_name)}：</span>` : ""}${renderTiebaText(item.reply_to_text || "")}</div>`
        : "";

    const textId = `tb-txt-${item.row_id || Math.random().toString(36).slice(2, 8)}`;
    const content = String(item.content || "");
    const expanded = state.tiebaExpandedTexts.has(String(item.row_id));
    const longText = Array.from(content).length > 110;

    let drawnHtml = "";
    if (item.drawn_id || item.drawn_url) {
      const resolvedUrl = safeUrl(item.drawn_url) || state.tiebaImageCache.get(item.drawn_id) || "";
      if (!resolvedUrl && item.drawn_id) ensureLazyGalleryImage(item.drawn_id);
      const kindLbl = item.drawn_kind === "meme" ? "自绘表情包" : "自绘插画";
      drawnHtml = `
        <div class="floor-drawn-wrap">
          <button class="floor-drawn-btn" type="button" data-open-drawn="${esc(item.drawn_id || "")}" data-drawn-src="${esc(resolvedUrl)}" data-drawn-kind="${esc(item.drawn_kind || "illustration")}">
            <img class="floor-drawn-thumb" ${resolvedUrl ? `src="${esc(resolvedUrl)}"` : ""} data-drawn-id="${esc(item.drawn_id || "")}" alt="${esc(kindLbl)}" loading="lazy" referrerpolicy="no-referrer" />
            <span class="floor-drawn-caption">
              <strong>${esc(kindLbl)}</strong>
              <span>点击查看大图</span>
            </span>
          </button>
        </div>
      `;
    }

    const errHtml = item.error_detail ? `<div class="floor-error">${item.status === "rejected" ? "贴吧拒收，已跳过本次发送。 " : ""}${esc(item.error_detail)}</div>` : "";
    const showThreadLink = opts.showThreadLink && item.title;
    const tid = safeTid(item.tid);

    return `
      <div class="floor-item ui-inset">
        <span class="floor-dot ${meta.dot}" aria-hidden="true"></span>
        <div class="floor-head">
          <div class="floor-badges">
            <span class="pill pill-xs ${meta.pill}">${esc(meta.label)}</span>
            ${kindBadge}
            ${item.recommended_owner ? `<span class="pill pill-xs pill-bili">已推主人</span>` : ""}
            ${opts.showBar && item.bar ? `<span class="bar-chip">${esc(normalizeBarName(item.bar))}</span>` : ""}
            ${showThreadLink
              ? tid
                ? `<a class="thread-title-link st-title-sm" href="https://tieba.baidu.com/p/${tid}" target="_blank" rel="noopener noreferrer">${esc(item.title)} ↗</a>${copyLinkButton(`https://tieba.baidu.com/p/${tid}`)}`
                : `<span class="st-title-sm">${esc(item.title)}</span>`
              : ""}
          </div>
          <div class="floor-badges tnum">
            ${dueBadge}
            <span class="section-meta">${esc(formatTs(item.ts || item.day))}</span>
            ${opts.showThreadLink ? savedActions("tieba", item, true) : ""}
          </div>
        </div>
        ${peerQuoteHtml}
        ${content
          ? `<div>
               <div id="${esc(textId)}" class="floor-body ${longText && !expanded ? "text-clamp" : ""}">${renderTiebaText(content)}</div>
               ${longText ? `<button class="btn-text-toggle" type="button" data-toggle-tb-text="${esc(String(item.row_id))}">${expanded ? "收起" : "展开全文"}</button>` : ""}
             </div>`
          : ""}
        ${drawnHtml}
        ${errHtml}
      </div>
    `;
  }

  function renderTiebaThreadsPane() {
    const mode = state.tiebaViewMode;
    const query = state.tiebaSearch.toLowerCase();
    const barVal = state.tiebaBarFilter;
    const days = Number(state.tiebaDayFilter || 0);
    const today = localDayKey(new Date());
    const sinceDate = new Date();
    sinceDate.setDate(sinceDate.getDate() - Math.max(0, days - 1));
    const earliestDay = localDayKey(sinceDate);

    const allBars = new Set((getTiebaData().schedule?.bars || []).map(normalizeBarName).filter(Boolean));
    state.tiebaThreads.forEach((t) => { if (t.bar) allBars.add(normalizeBarName(t.bar)); });
    state.tiebaActions.forEach((a) => { if (a.bar) allBars.add(normalizeBarName(a.bar)); });
    const sortedBars = [...allBars].sort((a, b) => a.localeCompare(b, "zh-CN"));
    const selBar = $("selTiebaBar");
    selBar.innerHTML = `<option value="">全部贴吧</option>` + sortedBars.map((b) => `<option value="${esc(b)}">${esc(b)}</option>`).join("");
    selBar.value = barVal;

    const flatPool = mode === "threads"
      ? state.tiebaThreads.flatMap((t) => (t.entries || []).map((e) => ({ ...e, recommended_owner: e.recommended_owner || t.recommended_owner })))
      : state.tiebaActions;

    $("tiebaFilterPills").innerHTML = TIEBA_FILTERS.map(([id, label]) => `
      <button class="filter-pill ${state.tiebaFilter === id ? "is-active" : ""}" type="button" data-tb-filter="${id}">
        <span>${label}</span>
        <span class="tnum st-filter-cnt">${flatPool.filter((e) => matchTiebaEntryFilter(e, id)).length}</span>
      </button>
    `).join("");
    markZeroCounts($("tiebaFilterPills"), ".st-filter-cnt");

    const container = $("listTiebaThreads");
    const pager = $("tiebaThreadsPager");

    if (mode === "threads") {
      const filteredThreads = state.tiebaThreads.filter((th) => {
        if (barVal && normalizeBarName(th.bar) !== barVal) return false;
        const day = th.latest_day || (th.latest_ts ? localDayKey(new Date(toEpochMs(th.latest_ts))) : "");
        if (days && day && (day < earliestDay || day > today)) return false;
        const entries = (th.entries || []).map((e) => ({ ...e, recommended_owner: e.recommended_owner || th.recommended_owner }));
        if (state.tiebaFilter !== "all" && !entries.some((e) => matchTiebaEntryFilter(e, state.tiebaFilter))) return false;
        if (query) {
          const hay = [
            th.tid,
            normalizeBarName(th.bar),
            th.title,
            th.digest_text,
            ...entries.flatMap((e) => [e.content, e.reply_to_text, e.peer_name, e.error_detail]),
          ]
            .join(" ")
            .toLowerCase();
          if (!hay.includes(query)) return false;
        }
        return true;
      });

      if (!filteredThreads.length) {
        container.innerHTML = `
          <div class="surface-card empty-state">
            <h3 class="empty-title">${state.tiebaThreads.length ? "当前筛选条件下没有匹配帖子" : "暂无贴吧发帖与盖楼记录"}</h3>
            <p>${state.tiebaThreads.length ? "试着放宽贴吧、日期或关键词筛选。" : "点击右上角「立即逛一轮」或「发新帖」留下第一条足迹。"}</p>
          </div>
        `;
      } else {
        container.innerHTML = filteredThreads
          .map((th) => {
            const tid = safeTid(th.tid);
            const threadKey = th.thread_key || th.tid || `row-${th.entries?.[0]?.row_id ?? 0}`;
            const entries = (th.entries || []).filter(
              (e) => state.tiebaFilter === "all" || matchTiebaEntryFilter({ ...e, recommended_owner: e.recommended_owner || th.recommended_owner }, state.tiebaFilter)
            );
            const expanded = state.tiebaExpandedThreads.has(threadKey) || entries.length <= 3;
            const visibleEntries = expanded ? entries : entries.slice(-3);
            const hiddenCount = entries.length - visibleEntries.length;
            const hl = state.tiebaHighlightTid && state.tiebaHighlightTid === threadKey;
            const barClean = stripBarSuffix(th.bar || "贴");
            const barChar = Array.from(barClean)[0] || "贴";

            return `
              <article class="surface-card thread-card ${hl ? "is-highlight" : ""}" data-thread-tid="${esc(threadKey)}">
                <div class="thread-card-head st-row-tieba">
                  <div class="st-monogram st-monogram-tieba" aria-hidden="true"><span>${esc(barChar)}</span></div>
                  <div class="watch-main-col">
                    <div class="watch-title-line">
                      ${tid
                        ? `<a class="thread-title-link" href="https://tieba.baidu.com/p/${tid}" target="_blank" rel="noopener noreferrer">${esc(th.title || "贴吧原帖")} ↗</a>${copyLinkButton(`https://tieba.baidu.com/p/${tid}`)}`
                        : `<span class="thread-title-link">${esc(th.title || "贴吧原帖")}</span>`}
                    </div>
                    <div class="watch-meta-line tnum">
                      <span class="bar-chip">${esc(normalizeBarName(th.bar || "贴吧"))}</span>
                      ${th.is_own_thread ? `<span class="pill pill-xs pill-ocean">我发的帖</span>` : ""}
                      ${th.recommended_owner ? `<span class="pill pill-xs pill-bili">已推主人</span>` : ""}
                      <span class="section-meta">${esc(formatTs(th.latest_ts || th.latest_day))}</span>
                    </div>
                  </div>
                  <div class="floor-badges st-row-aside tnum">
                    <span class="pill pill-xs pill-muted">共 ${entries.length} 条互动</span>
                    ${num(th.abnormal_count) > 0 ? `<span class="pill pill-xs pill-danger">异常 ${num(th.abnormal_count)}</span>` : ""}
                    ${savedActions("tieba", th, true)}
                  </div>
                </div>
                ${th.digest_text ? `<div class="thread-digest-quote ui-inset"><div class="note-label">摘要</div><div class="note-text">${renderTiebaText(th.digest_text)}</div></div>` : ""}
                ${hiddenCount > 0
                  ? `<button class="floor-collapse-btn" type="button" data-expand-thread="${esc(threadKey)}">展开更早 ${hiddenCount} 条盖楼对话</button>`
                  : entries.length > 3
                    ? `<button class="floor-collapse-btn" type="button" data-expand-thread="${esc(threadKey)}">收起更早对话</button>`
                    : ""}
                <div class="floor-rail">
                  ${visibleEntries.map((e) => renderTiebaFloorEntry(e)).join("")}
                </div>
              </article>
            `;
          })
          .join("");
      }

      alignCopyLinks(container, ".thread-card-head");
      pager.hidden = !state.tiebaThreads.length;
      $("tiebaThreadsPagerMeta").textContent = `已加载 ${state.tiebaThreads.length} 个帖子（当前匹配 ${filteredThreads.length} 帖）`;
      $("btnMoreTiebaThreads").hidden = !state.hasMoreTiebaThreads;
      $("btnMoreTiebaThreads").disabled = state.tiebaThreadsLoading;
      $("btnMoreTiebaThreads").textContent = state.tiebaThreadsLoading ? "加载中…" : "加载更多帖子";
      return;
    }

    // Mode 2: 时间线（按日期分组折叠）
    const filteredActions = state.tiebaActions.filter((item) => {
      if (!matchTiebaEntryFilter(item, state.tiebaFilter)) return false;
      if (barVal && normalizeBarName(item.bar) !== barVal) return false;
      const day = item.day || (item.ts ? localDayKey(new Date(toEpochMs(item.ts))) : "");
      if (days && day && (day < earliestDay || day > today)) return false;
      if (query) {
        const hay = [normalizeBarName(item.bar), item.title, item.content, item.reply_to_text, item.peer_name, item.error_detail]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(query)) return false;
      }
      return true;
    });

    if (!filteredActions.length) {
      container.innerHTML = `<div class="surface-card empty-state is-compact"><h3 class="empty-title">暂无匹配的贴吧时间线</h3></div>`;
    } else {
      const groups = new Map();
      filteredActions.forEach((it) => {
        const day = it.day || (it.ts ? localDayKey(new Date(toEpochMs(it.ts))) : "未知日期");
        if (!groups.has(day)) groups.set(day, []);
        groups.get(day).push(it);
      });
      const yest = new Date();
      yest.setDate(yest.getDate() - 1);
      const yestKey = localDayKey(yest);
      let idx = 0;
      container.innerHTML = [...groups.entries()]
        .map(([day, items]) => {
          const open = state.tiebaDayFolds[day] ?? (idx === 0 || Boolean(query));
          idx += 1;
          const label = day === today ? `今天 (${day.slice(5)})` : day === yestKey ? `昨天 (${day.slice(5)})` : day;
          const abnormal = items.filter(isAbnormalTieba).length;
          return `
            <section class="day-group">
              <button class="day-group-head" type="button" data-tb-day="${esc(day)}" aria-expanded="${open ? "true" : "false"}">
                <span class="day-group-arrow" aria-hidden="true"></span>
                <strong>${esc(label)}</strong>
                <span class="section-meta tnum">共 ${items.length} 条</span>
                <span class="day-group-stats tnum">${abnormal ? `<span class="st-danger-text">异常 ${abnormal}</span>` : ""}</span>
              </button>
              <div class="day-group-body floor-rail" ${open ? "" : "hidden"}>
                ${items.map((it) => renderTiebaFloorEntry(it, { showBar: true, showThreadLink: true })).join("")}
              </div>
            </section>
          `;
        })
        .join("");
    }

    alignCopyLinks(container, ".floor-head");
    pager.hidden = !state.tiebaActions.length;
    $("tiebaThreadsPagerMeta").textContent = `已加载 ${state.tiebaActions.length} 条记录（当前匹配 ${filteredActions.length} 条）`;
    $("btnMoreTiebaThreads").hidden = !state.tiebaActionsHasMore;
    $("btnMoreTiebaThreads").disabled = state.tiebaActionsLoading;
    $("btnMoreTiebaThreads").textContent = state.tiebaActionsLoading ? "加载更早记录…" : "加载更早记录";
  }

  function renderTiebaDigestsPane() {
    const barSel = $("selDigestBar");
    const bars = [...new Set(state.tiebaDigests.map((d) => normalizeBarName(d.bar)).filter(Boolean))].sort((a, b) => a.localeCompare(b, "zh-CN"));
    barSel.innerHTML = `<option value="">全部贴吧</option>` + bars.map((b) => `<option value="${esc(b)}">${esc(b)}</option>`).join("");
    barSel.value = state.digestBarFilter;

    const query = state.digestSearch.toLowerCase();
    const days = Number(state.digestDayFilter || 0);
    const today = localDayKey(new Date());
    const sinceDate = new Date();
    sinceDate.setDate(sinceDate.getDate() - Math.max(0, days - 1));
    const earliestDay = localDayKey(sinceDate);

    const rows = state.tiebaDigests.filter((d) => {
      if (state.digestBarFilter && normalizeBarName(d.bar) !== state.digestBarFilter) return false;
      const day = d.ts ? localDayKey(new Date(toEpochMs(d.ts))) : "";
      if (days && day && (day < earliestDay || day > today)) return false;
      if (query && !`${normalizeBarName(d.bar)} ${d.title || ""} ${d.text || ""}`.toLowerCase().includes(query)) return false;
      return true;
    });

    const box = $("listTiebaDigests");
    if (!rows.length) {
      box.innerHTML = `<div class="surface-card empty-state"><h3 class="empty-title">没有匹配的帖子摘录</h3><p>浏览帖子后，保存的摘要会显示在这里。</p></div>`;
    } else {
      box.innerHTML = rows
        .map((item) => {
          const tid = safeTid(item.tid);
          const barClean = stripBarSuffix(item.bar || "贴");
          const barChar = Array.from(barClean)[0] || "贴";
          return `
            <article class="surface-card digest-card">
              <div class="digest-head st-row-tieba">
                <div class="st-monogram st-monogram-tieba" aria-hidden="true"><span>${esc(barChar)}</span></div>
                <div class="watch-main-col">
                  <div class="watch-title-line">
                    ${tid
                      ? `<a class="thread-title-link st-title-sm" href="https://tieba.baidu.com/p/${tid}" target="_blank" rel="noopener noreferrer">${esc(item.title || "贴吧原帖")} ↗</a>${copyLinkButton(`https://tieba.baidu.com/p/${tid}`)}`
                      : item.title ? `<span class="st-title-sm">${esc(item.title)}</span>` : `<span class="st-title-sm">贴吧见闻</span>`}
                  </div>
                  <div class="watch-meta-line tnum">
                    ${item.bar ? `<span class="bar-chip">${esc(normalizeBarName(item.bar))}</span>` : ""}
                    <span class="section-meta">${esc(formatTs(item.ts))}</span>
                  </div>
                </div>
                <div class="st-row-aside">${savedActions("tieba", item, true)}</div>
              </div>
              <div class="note-box ui-inset">
                <div class="note-label">摘要</div>
                <div class="note-text">${renderTiebaText(item.text || "")}</div>
              </div>
            </article>
          `;
        })
        .join("");
    }

    alignCopyLinks(box, ".digest-head");
    const pager = $("tiebaDigestsPager");
    pager.hidden = !state.tiebaDigests.length;
    $("tiebaDigestsPagerMeta").textContent = `已加载 ${state.tiebaDigests.length} 条见闻`;
    $("btnMoreTiebaDigests").hidden = !state.tiebaDigestsHasMore;
    $("btnMoreTiebaDigests").disabled = state.tiebaDigestsLoading;
  }

  function renderTiebaGalleryAndPeers() {
    if (state.tiebaGalleryStatus === "error") {
      $("galleryQuotaMeta").textContent = "画册与常见吧友加载失败，请刷新重试";
      $("gridGallery").textContent = "";
      $("gridPeers").textContent = "";
      return;
    }
    const quota = state.tiebaGalleryQuota || {};
    $("galleryQuotaMeta").textContent =
      quota.draw_limit !== undefined
        ? `今日画图 ${num(quota.draw_today)}/${num(quota.draw_limit)} · 表情包 ${num(quota.meme_today)}/${num(quota.meme_limit)}`
        : `共 ${state.tiebaGallery.length} 张作品`;

    document.querySelectorAll("[data-gk]").forEach((b) => {
      b.classList.toggle("is-active", b.dataset.gk === state.tiebaGalleryKind);
    });

    const filteredGallery = state.tiebaGallery.filter(
      (item) => !state.tiebaGalleryKind || item.kind === state.tiebaGalleryKind
    );

    const gBox = $("gridGallery");
    if (!filteredGallery.length) {
      gBox.innerHTML = `<div class="empty-state is-compact st-span-full">画册暂时为空。发帖配图和生成的表情包会保存在这里。</div>`;
    } else {
      gBox.innerHTML = filteredGallery
        .map((item, idx) => {
          const src = rasterImage(item.thumb_data_url) || galleryImage(item) || state.tiebaImageCache.get(item.id) || "";
          if (!src && item.id) ensureLazyGalleryImage(item.id);
          const isMeme = item.kind === "meme";
          const armed = state.tiebaDeleteArm === item.id;
          return `
            <article class="gallery-card ui-inset">
              <button class="gallery-thumb-btn" type="button" data-lb-idx="${idx}" aria-label="放大查看 ${esc(item.prompt || item.id)}">
                ${src ? `<img src="${esc(src)}" data-drawn-id="${esc(item.id)}" alt="" loading="lazy" referrerpolicy="no-referrer" />` : `<img data-drawn-id="${esc(item.id)}" alt="" loading="lazy" referrerpolicy="no-referrer" />`}
                <span class="gallery-badge-float pill pill-xs ${isMeme ? "pill-bili" : "pill-tieba"}">${isMeme ? "表情包" : "插画"}</span>
              </button>
              <div class="gallery-info">
                ${item.meme_text ? `<span class="pill pill-xs pill-muted st-self-start">「${esc(item.meme_text)}」</span>` : ""}
                <div class="gallery-prompt" title="${esc(item.prompt || "")}">${esc(item.prompt || "自绘作品")}</div>
                <div class="gallery-foot tnum">
                  <span>${esc(item.time_str || formatTs(item.created_at))}</span>
                  <button class="btn btn-sm ${armed ? "btn-danger-solid" : "btn-danger-ghost"}" type="button" data-del-gallery="${esc(item.id)}">
                    ${armed ? "确认删除" : "删除"}
                  </button>
                </div>
              </div>
            </article>
          `;
        })
        .join("");
    }

    const pq = state.tiebaPeerQuery.toLowerCase();
    const filteredPeers = state.tiebaPeers.filter((p) => {
      if (!pq) return true;
      return `${p.name || ""} ${p.prev_name || ""} ${p.bar || ""} ${p.impression || ""}`.toLowerCase().includes(pq);
    });

    const pBox = $("gridPeers");
    if (!filteredPeers.length) {
      pBox.innerHTML = `<div class="empty-state is-compact st-span-full">${state.tiebaPeers.length ? "没有匹配的熟脸吧友" : "还没在吧里混出熟脸，逛久了会自动记住常搭话的吧友。"}</div>`;
    } else {
      pBox.innerHTML = filteredPeers
        .map((p) => {
          const initial = Array.from(String(p.name || "友"))[0] || "友";
          const recent = Array.isArray(p.recent) ? p.recent.slice(0, 3) : [];
          const tid = safeTid(p.last_tid);
          return `
            <article class="peer-card ui-inset">
              <div class="peer-head">
                <div class="peer-avatar" aria-hidden="true">${esc(initial)}</div>
                <div class="peer-ident">
                  <div class="peer-name">
                    <span>${esc(p.name || "匿名吧友")}</span>
                    ${p.prev_name ? `<span class="pill pill-xs pill-muted">曾用名：${esc(p.prev_name)}</span>` : ""}
                  </div>
                  <div class="peer-sub tnum">
                    ${p.bar ? `${esc(normalizeBarName(p.bar))} · ` : ""}搭话 ${num(p.meet_count, 1)} 次${p.updated_str || p.updated_at ? ` · ${esc(p.updated_str || formatTs(p.updated_at))}` : ""}
                  </div>
                </div>
              </div>
              ${p.impression ? `<div class="peer-impression">${esc(p.impression)}</div>` : ""}
              ${recent.length
                ? `<div class="peer-encounters">
                     ${recent
                       .map(
                         (e) => `<div class="peer-enc-row"><span class="tnum st-enc-day">${esc(e.day || "")}</span> ${esc(e.title || "")}${e.my_reply ? ` — ${esc(e.my_reply)}` : ""}</div>`
                       )
                       .join("")}
                   </div>`
                : ""}
              ${tid ? `<a class="section-meta st-self-end" href="https://tieba.baidu.com/p/${tid}" target="_blank" rel="noopener noreferrer">最近交集原帖 ↗</a>${copyLinkButton(`https://tieba.baidu.com/p/${tid}`)}` : ""}
            </article>
          `;
        })
        .join("");
    }
  }

  function getMergedTiebaBarRules() {
    const list = Array.isArray(state.tiebaBarRules) ? [...state.tiebaBarRules] : [];
    const seen = new Set(list.map((r) => stripBarSuffix(r.bar)));
    const bars = state.tiebaQuickBarsDraft.length ? state.tiebaQuickBarsDraft : (getTiebaData().schedule?.bars || []);
    bars.forEach((b) => {
      const clean = stripBarSuffix(b);
      if (clean && !seen.has(clean)) {
        seen.add(clean);
        list.push({ bar: clean, rules_text: "", custom_rules: "", updated_at: 0, source_tid: "" });
      }
    });
    return list;
  }

  function renderTiebaBarsAndRules() {
    const baselineBars = state.tiebaBarRules.map((row) => row.bar);
    const dirtyBars = JSON.stringify(state.tiebaQuickBarsDraft) !== JSON.stringify(baselineBars);
    const saveBarsBtn = $("btnSaveBarsQuick");
    saveBarsBtn.hidden = !dirtyBars;
    saveBarsBtn.disabled = state.tiebaQuickBarsSaving;
    saveBarsBtn.textContent = state.tiebaQuickBarsSaving ? "保存中…" : "保存吧单变更";

    $("quickBarsEditor").innerHTML = `
      <div class="chip-editor">
        <div class="chip-list">
          ${state.tiebaQuickBarsDraft.length
            ? state.tiebaQuickBarsDraft
                .map(
                  (b, idx) => `<span class="tag-chip" title="${esc(normalizeBarName(b))}"><span>${esc(normalizeBarName(b))}</span><button type="button" data-quick-bar-del="${idx}" aria-label="移除 ${esc(b)}">×</button></span>`
                )
                .join("")
            : `<span class="s-hint">暂未配置常驻贴吧</span>`}
        </div>
        <div class="chip-input-row">
          <input id="inpQuickBarAdd" class="field-input" type="text" placeholder="输入吧名，回车添加" />
          <button id="btnQuickBarAdd" class="btn btn-sm" type="button">添加贴吧</button>
        </div>
      </div>
    `;

    const rules = getMergedTiebaBarRules();
    const grid = $("gridBarRules");
    if (!rules.length) {
      grid.innerHTML = `<div class="surface-card empty-state is-compact st-span-full">添加「只逛不发」吧名即可匿名逛一轮；如需常驻签到或互动，请先扫码登录并配置常驻贴吧。</div>`;
      return;
    }
    grid.innerHTML = rules
      .map((item) => {
        const bar = item.bar;
        const barDisplay = normalizeBarName(bar);
        const tid = safeTid(item.source_tid);
        const hasRules = Boolean(String(item.rules_text || "").trim());
        const baseCustom = String(item.custom_rules ?? "");
        const draftCustom = Object.prototype.hasOwnProperty.call(state.tiebaBarRuleDrafts, bar)
          ? state.tiebaBarRuleDrafts[bar]
          : baseCustom;
        const isDirty = draftCustom !== baseCustom;
        const refreshing = Boolean(state.tiebaBarRuleRefreshing[bar]);
        const saving = Boolean(state.tiebaBarRuleSaving[bar]);

        return `
          <article class="surface-card rule-card" data-rule-bar="${esc(bar)}">
            <div class="rule-card-head">
              <div class="floor-badges">
                <span class="bar-chip">${esc(barDisplay)}</span>
                ${item.updated_at
                  ? `<span class="pill pill-xs pill-ok tnum">更新于 ${esc(formatTs(item.updated_at))}</span>`
                  : `<span class="pill pill-xs pill-muted">待提取</span>`}
              </div>
              <button class="btn btn-sm" type="button" data-rule-refresh="${esc(bar)}" ${refreshing ? "disabled" : ""}>
                ${refreshing ? "提取中…" : "重新提取置顶吧规"}
              </button>
            </div>
            <div class="rule-block">
              <div class="rule-block-head">
                <span>置顶吧规提炼红线</span>
                ${tid ? `<a class="mono" href="https://tieba.baidu.com/p/${tid}" target="_blank" rel="noopener noreferrer">原帖 p/${tid} ↗</a>${copyLinkButton(`https://tieba.baidu.com/p/${tid}`)}` : `<span class="s-hint">暂无原帖链接</span>`}
              </div>
              <div class="rule-auto-box ui-inset ${hasRules ? "" : "is-empty"}">${hasRules ? esc(item.rules_text) : "首次逛该吧时会自动提取置顶吧规，也可点击右上角手动提取"}</div>
            </div>
            <div class="rule-block">
              <div class="rule-block-head">
                <span>主人补充规矩</span>
                <span class="pill pill-xs pill-warn" data-rule-dirty="${esc(bar)}" ${isDirty ? "" : "hidden"}>未保存</span>
              </div>
              <textarea class="field-textarea st-rule-textarea" data-rule-custom="${esc(bar)}" placeholder="补充本吧发言偏好">${esc(draftCustom)}</textarea>
            </div>
            <div class="rule-card-foot">
              <span class="s-hint">发帖与回帖前自动注入自检</span>
              <button class="btn btn-sm ${isDirty ? "btn-primary" : ""}" type="button" data-rule-save="${esc(bar)}" ${saving ? "disabled" : ""}>
                ${saving ? "保存中…" : "保存补充规矩"}
              </button>
            </div>
          </article>
        `;
      })
      .join("");
  }

  /* ───────────────────── Stage 4: Media Base Diagnostics ───────────────────── */

  function renderMediaStage() {
    const ovMedia = state.overview?.media || {};
    const diag = state.mediaDiag || {
      gateway: ovMedia.codex_gateway_up == null ? null : { up: ovMedia.codex_gateway_up },
      visual: {
        provider_id: ovMedia.visual_provider_id || "自动选择",
        ready: ovMedia.visual_provider_ready,
        enabled: true,
        timeout_sec: ovMedia.storyboard_timeout_sec ?? 60,
      },
      asr: {
        stt_provider_id: ovMedia.stt_provider_id || "",
        stt_ready: ovMedia.stt_ready,
        enable_bcut: ovMedia.enable_bcut,
        threshold_sec: ovMedia.short_video_threshold_sec ?? 60,
        allow_asr: true,
      },
      platforms: ovMedia.platforms || [],
      today_counts: ovMedia.today_counts || {},
      rewatch: {
        enabled: true,
        cached_count: ovMedia.rewatch_cached_count ?? 0,
        capacity: ovMedia.rewatch_capacity ?? 8,
        ttl_minutes: ovMedia.rewatch_ttl_minutes ?? 360,
        total_mb: null,
        items: [],
      },
    };

    const rw = diag.rewatch || {};
    const rwCap = Math.max(1, num(rw.capacity, 8));
    const rwCnt = num(rw.cached_count);
    const rwPct = rw.capacity ? Math.min(100, Math.round((rwCnt / rwCap) * 100)) : 0;
    const tc = diag.today_counts || {};
    const platforms = visiblePlatforms(diag.platforms);
    const enabledCount = platforms.filter((p) => p && p.enabled).length;

    const domesticKeys = new Set([
      "enable_bilibili_read", "bilibili",
      "enable_douyin_read", "douyin",
      "enable_xiaohongshu_read", "xiaohongshu",
      "enable_channels_read", "channels",
      "enable_wechat_article_read", "wechat_article",
      "enable_zhihu_read", "zhihu",
      "tieba", "weibo", "kuaishou",
    ]);
    const overseasKeys = new Set(["youtube", "x", "tiktok", "reddit"]);
    const platGroups = [
      { title: "国内平台", items: [] },
      { title: "海外站点（按需代理）", items: [] },
      { title: "通用媒体与扩展能力", items: [] },
    ];
    platforms.forEach((p) => {
      if (!p) return;
      const key = String(p.key || "");
      if (domesticKeys.has(key)) platGroups[0].items.push(p);
      else if (overseasKeys.has(key)) platGroups[1].items.push(p);
      else platGroups[2].items.push(p);
    });

    const renderPlatTile = (p) => {
      const stateText = p.enabled ? (p.detail || "已启用") : (p.detail ? `未启用 · ${p.detail}` : "未启用");
      const tip = `${p.label || ""}：${stateText}`;
      return `
        <div class="md-plat-tile ${p.enabled ? "is-on" : "is-off"}" title="${esc(tip)}">
          <i class="md-plat-dot" aria-hidden="true"></i>
          <div class="md-plat-copy">
            <span class="md-plat-name">${esc(p.label || p.key || "未知平台")}</span>
            <span class="md-plat-detail">${esc(stateText)}</span>
          </div>
        </div>
      `;
    };

    const matrixBody = platforms.length
      ? `<div class="md-plat-groups">
          ${platGroups
            .filter((g) => g.items.length > 0)
            .map((g) => {
              const on = g.items.filter((i) => i.enabled).length;
              return `
                <div class="md-plat-group">
                  <div class="md-plat-group-head">
                    <span>${esc(g.title)}</span>
                    <span class="tnum">${on} / ${g.items.length}</span>
                  </div>
                  <div class="plat-matrix">
                    ${g.items.map(renderPlatTile).join("")}
                  </div>
                </div>
              `;
            })
            .join("")}
        </div>`
      : `<div class="empty-state is-compact">暂未读取到平台与能力状态</div>`;

    const visualProvider = diag.visual?.provider_id || "自动选择";
    const sttProvider = diag.asr?.stt_provider_id || (diag.asr?.stt_ready ? "自动探测就绪" : "未配置");

    $("mediaDiagGrid").innerHTML = `
      <!-- 2. 平台与能力矩阵（通栏主卡） -->
      <article class="surface-card md-matrix-card">
        <div class="card-head">
          <div>
            <div class="md-title-inline">
              <h2 class="card-title">平台与能力矩阵</h2>
              <span class="pill pill-xs pill-media tnum">已启用 ${enabledCount} / ${platforms.length}</span>
            </div>
            <p class="card-sub">按当前配置与已挂载能力展示，受会话权限约束；海外站点按需优先经代理调用，连通性不预检。</p>
          </div>
          <div class="st-head-actions">
            <button class="btn btn-sm" type="button" data-ui-feed-jump aria-controls="listMediaFeeds">解析流水 ↓</button>
            <button class="btn btn-ghost btn-sm" type="button" data-open-settings="platforms">去调整开关 →</button>
          </div>
        </div>
        ${matrixBody}
        <div class="md-today-strip tnum">
          <span class="md-today-item">今日视频 <strong>${num(tc.video)}</strong> 次</span>
          <span class="md-today-item">图文 <strong>${num(tc.media)}</strong> 次</span>
          <span class="md-today-item">分享卡片 <strong>${num(tc.card)}</strong> 次</span>
          <span class="md-today-item">长图文档 <strong>${num(tc.image_doc)}</strong> 次</span>
          <span class="md-today-item">命中重看缓存 <strong>${num(tc.cache_hit)}</strong> 次</span>
        </div>
      </article>

      <!-- 3A. 画面理解管线 -->
      <article class="surface-card diag-card">
        <div class="diag-card-head">
          <div class="diag-card-title"><span class="dot ${diag.visual?.ready ? "is-ok" : "is-warn"}"></span>画面理解</div>
          ${diag.gateway ? `<span class="pill pill-xs ${diag.gateway.up ? "pill-media" : "pill-warn"} tnum">本机网关 ${diag.gateway.up ? "在线" : "离线"}${diag.gateway.latency_ms != null ? ` · ${num(diag.gateway.latency_ms)} ms` : ""}</span>` : ""}
        </div>
        <div class="diag-kv-grid tnum">
          <div class="diag-kv"><span class="diag-k">视觉模型</span><span class="diag-v mono" title="${esc(visualProvider)}">${esc(visualProvider)}</span></div>
          <div class="diag-kv"><span class="diag-k">推理超时上限</span><span class="diag-v">${num(diag.visual?.timeout_sec, 60)} 秒</span></div>
          <div class="diag-kv"><span class="diag-k">关键帧分析</span><span class="diag-v">${diag.visual?.enabled === false ? "已关闭" : "已开启"}</span></div>
          <div class="diag-kv"><span class="diag-k">今日视频解析</span><span class="diag-v">${num(tc.video)} 次</span></div>
        </div>
      </article>

      <!-- 3B. 语音转写与字幕管线 -->
      <article class="surface-card diag-card">
        <div class="diag-card-head">
          <div class="diag-card-title"><span class="dot ${diag.asr?.stt_ready || diag.asr?.enable_bcut ? "is-ok" : "is-warn"}"></span>语音转写与字幕管线</div>
          <span class="pill pill-xs ${diag.asr?.enable_bcut ? "pill-media" : "pill-muted"}">必剪云转写 ${diag.asr?.enable_bcut ? "开启" : "关闭"}</span>
        </div>
        <div class="diag-kv-grid tnum">
          <div class="diag-kv"><span class="diag-k">语音转写</span><span class="diag-v mono" title="${esc(sttProvider)}">${esc(sttProvider)}</span></div>
          <div class="diag-kv"><span class="diag-k">短片时长上限</span><span class="diag-v">≤ ${num(diag.asr?.threshold_sec, 60)} 秒优先宿主转写</span></div>
          <div class="diag-kv"><span class="diag-k">无字幕自动转写</span><span class="diag-v">${diag.asr?.allow_asr === false ? "已关闭" : "已开启"}</span></div>
          <div class="diag-kv"><span class="diag-k">今日长图文档</span><span class="diag-v">${num(tc.image_doc)} 次</span></div>
        </div>
      </article>
    `;

    // 更新统一存储区中的重看缓存容量条与确认态
    const cacheCard = $("mediaCacheCard");
    const cacheItems = Array.isArray(rw.items) ? rw.items : [];
    if (cacheCard) {
      const summaryEl = cacheCard.querySelector("[data-ui-rewatch-summary]");
      if (summaryEl) {
        summaryEl.innerHTML = `
          <div class="stg-pool-stats tnum">
            <span>已缓存 <strong>${rwCnt} / ${num(rw.capacity, 8)}</strong> 条${rw.enabled === false ? ` · <span class="pill pill-xs pill-muted">已关闭</span>` : ""}</span>
            <span>保留 <strong>${num(rw.ttl_minutes, 360)}</strong> 分钟 · 占用 <strong>${rw.total_mb != null ? `${num(rw.total_mb)} MB` : "自动回收"}</strong></span>
          </div>
          <div class="meter-track" role="progressbar" aria-label="重看缓存池占用比例" aria-valuenow="${rwPct}" aria-valuemin="0" aria-valuemax="100">
            <div class="meter-fill ${rwPct >= 85 ? "is-warn" : ""}" style="width:${rwPct}%"></div>
          </div>
        `;
      }
      const armBtn = cacheCard.querySelector("[data-ui-cache-arm]");
      const confirmBox = cacheCard.querySelector("[data-ui-cache-confirm]");
      if (confirmBox) confirmBox.hidden = true;
      if (armBtn) {
        armBtn.disabled = rwCnt <= 0 && cacheItems.length === 0;
        armBtn.dataset.uiCacheCount = String(Math.max(rwCnt, cacheItems.length));
      }
    }

    // 重看缓存单条明细
    const cacheBox = $("listRewatchCache");
    if (!cacheItems.length) {
      cacheBox.innerHTML = `<div class="empty-state is-compact">当前没有活跃的重看缓存条目</div>`;
    } else {
      cacheBox.innerHTML = cacheItems
        .map((c) => {
          const ttlMin = c.ttl_left_sec != null ? `剩余 ${Math.max(1, Math.ceil(c.ttl_left_sec / 60))} 分` : "";
          const deleting = state.cacheDeletingRef === c.ref;
          return `
            <div class="flat-row">
              <div class="flat-main">
                <span class="pill pill-xs pill-media">${esc(c.platform || "视频")}</span>
                <div class="flat-copy">
                  <div class="flat-title">${esc(c.label || c.ref)}</div>
                  <div class="flat-sub mono">${esc(c.ref)}${c.size_mb != null ? ` · ${num(c.size_mb)} MB` : ""}${ttlMin ? ` · ${ttlMin}` : ""}</div>
                </div>
              </div>
              <div class="flat-meta tnum">
                <span>${esc(c.created_str || "")}</span>
                <button class="btn btn-danger-ghost btn-sm" type="button" data-del-cache="${esc(c.ref)}" ${deleting ? "disabled" : ""}>
                  ${deleting ? "移除中…" : "单条移除"}
                </button>
              </div>
            </div>
          `;
        })
        .join("");
    }

    const site = $("mediaSite");
    const selected = site.value;
    const sites = new Set(state.mediaFeeds.map((r) => r.platform).filter(Boolean));
    if (selected) sites.add(selected);
    site.replaceChildren(new Option("全部平台", ""), ...Array.from(sites, (name) => new Option(name, name)));
    site.value = selected;
    renderFeeds();
  }

  function feedLink(raw) {
    if (typeof raw !== "string" || !/^https?:\/\/[a-z0-9.-]+\/$/i.test(raw)) return "";
    try {
      const url = new URL(raw);
      return `<a href="${esc(url.href)}" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">平台首页</a>${copyLinkButton(url.href)}`;
    } catch {
      return "";
    }
  }

  function renderFeeds() {
    const site = $("mediaSite").value;
    const query = $("mediaSearch").value.trim().toLowerCase();
    const rows = (state.mediaFeeds || []).filter((item) => {
      if (site && site !== item.platform) return false;
      if (query && ![item.platform, item.title, item.route, item.source, item.status].join(" ").toLowerCase().includes(query)) return false;
      if (state.mediaFilter === "video") return ["video", "evidence"].includes(item.cat);
      if (state.mediaFilter === "all") return true;
      if (state.mediaFilter === "rewatch") return Boolean(item.rewatch);
      return item.cat === state.mediaFilter;
    });

    const feedBox = $("listMediaFeeds");
    if (state.feedError) {
      feedBox.innerHTML = `<div class="empty-state is-compact">解析记录加载失败，请刷新重试</div>`;
      return;
    }
    if (!rows.length) {
      feedBox.innerHTML = `<div class="empty-state is-compact">暂无匹配的媒体解析记录</div>`;
      return;
    }

    const now = new Date();
    const pad2 = (v) => String(v).padStart(2, "0");
    const todayMd = `${pad2(now.getMonth() + 1)}-${pad2(now.getDate())}`;
    const yest = new Date(now);
    yest.setDate(now.getDate() - 1);
    const yestMd = `${pad2(yest.getMonth() + 1)}-${pad2(yest.getDate())}`;

    const splitTs = (raw) => {
      const s = String(raw || "").trim();
      const m = /^(\d{4}-\d{2}-\d{2}|\d{2}-\d{2})\s+(\d{2}:\d{2}(?::\d{2})?)$/.exec(s);
      if (m) return { day: m[1], clock: m[2] };
      return { day: "", clock: s === "--" ? "" : s };
    };

    const formatDayHeading = (day) => {
      if (!day) return "近期记录";
      const md = day.length === 10 ? day.slice(5) : day;
      if (md === todayMd) return `今天 · ${day}`;
      if (md === yestMd) return `昨天 · ${day}`;
      return day;
    };

    const statusTone = (st) => {
      if (st === "完成" || st === "命中" || st === "已返回") return "is-ok";
      if (st === "受限") return "is-warn";
      if (st === "失败") return "is-danger";
      return "";
    };

    const platformPill = (plat) => {
      const p = String(plat || "");
      if (p === "B 站" || p === "B站") return "pill-bili";
      if (p === "贴吧") return "pill-tieba";
      if (p === "抖音") return "pill-douyin";
      if (p === "网页 / RSS") return "pill-brief";
      return "pill-media";
    };

    const groups = [];
    rows.forEach((r) => {
      const { day, clock } = splitTs(r.ts);
      const last = groups[groups.length - 1];
      if (!last || last.day !== day) {
        groups.push({ day, items: [{ r, clock }] });
      } else {
        last.items.push({ r, clock });
      }
    });

    feedBox.innerHTML = groups
      .map((group) => {
        const dayHeader = `
          <div class="md-tl-day">
            <span>${esc(formatDayHeading(group.day))}</span>
            <span class="md-tl-day-count tnum">${group.items.length} 条</span>
          </div>
        `;
        const dayRows = group.items
          .map(({ r, clock }) => {
            const dotCls = statusTone(r.status);
            const platCls = platformPill(r.platform);
            const duration = Number.isFinite(r.ms) ? `${(r.ms / 1000).toFixed(1)}s` : "";
            return `
              <div class="md-tl-row">
                <span class="md-tl-time mono tnum">${esc(clock)}</span>
                <span class="md-tl-rail" aria-hidden="true"><i class="md-tl-node ${dotCls}"></i></span>
                <div class="md-tl-main">
                  <div class="md-tl-head">
                    <span class="pill pill-xs ${platCls}">${esc(r.platform || "媒体")}</span>
                    <span class="md-tl-title">${esc(r.title)}</span>
                    ${r.rewatch ? `<span class="pill pill-xs pill-ok">可重看</span>` : ""}
                  </div>
                  <div class="md-tl-sub">
                    <span title="${esc(r.route)}">${esc(r.source || r.route || "")}</span>
                    ${feedLink(r.url)}
                    ${FEED_SITE.has(r.platform) ? savedActions(FEED_SITE.get(r.platform), { ...r, url: "" }, true) : ""}
                  </div>
                </div>
                <div class="md-tl-status tnum">
                  ${duration ? `<span class="md-tl-ms mono">${esc(duration)}</span>` : ""}
                  ${r.status && r.status !== "--" ? `<span class="md-tl-state"><i class="dot ${dotCls}" aria-hidden="true"></i><span>${esc(r.status)}</span></span>` : ""}
                </div>
              </div>
            `;
          })
          .join("");
        return dayHeader + dayRows;
      })
      .join("");
    alignCopyLinks(feedBox, ".md-tl-sub");
  }

  /* ───────────────────── 热榜简报 ───────────────────── */

  function renderHealth(data) {
    const rows = Array.isArray(data?.health) ? data.health : [];
    const rankOf = (status) => (status === "error" ? 0 : status === "ok" ? 2 : 1);
    const sorted = [...rows].sort((a, b) => rankOf(a?.status) - rankOf(b?.status));
    const normal = sorted.filter((row) => row.status === "ok").length;
    const errors = sorted.filter((row) => row.status === "error").length;

    const summaryEl = $("briefHealthSummary");
    summaryEl.textContent = sorted.length
      ? `${normal} / ${sorted.length} 正常${errors ? ` · ${errors} 异常` : ""}`
      : "暂无采集记录";
    summaryEl.classList.toggle("has-error", errors > 0);

    $("briefHealth").innerHTML = sorted.map((row) => {
      const [tone, cls, label] = row.status === "ok"
        ? ["ok", "is-ok", "正常"]
        : row.status === "error"
          ? ["danger", "is-error", "异常"]
          : ["warn", "is-warn", "待检查"];
      const latency = row.latency_ms == null ? "—" : `${num(row.latency_ms)} ms`;
      const countTxt = `${num(row.count)} 条`;
      const diagnosis = [row.http_status ? "HTTP " + num(row.http_status) : "", row.error].filter(Boolean).join(" · ");
      const tip = `${row.name || "未知源"} · ${label}${diagnosis ? " · " + diagnosis : ""} · ${latency} · ${countTxt}${row.not_modified ? " · 304 省流" : ""}`;
      return `<div class="health-chip ${cls}" title="${esc(tip)}">
        <i class="dot is-${tone}" aria-hidden="true"></i>
        <strong class="bf-health-name">${esc(row.name)}</strong>
        ${row.status !== "ok" ? `<span class="health-state">${label}</span>` : ""}
        <span class="health-data">
          <span class="bf-health-latency mono tnum">${metric(latency)}</span>
          <span class="bf-health-sep" aria-hidden="true">·</span>
          <span class="bf-health-count tnum">${esc(countTxt)}</span>
        </span>
        ${row.not_modified ? '<span class="pill pill-xs pill-ok cache-badge">304 省流</span>' : ""}
      </div>`;
    }).join("") || `<span class="section-meta">${data?.enabled ? "等待下一轮采集" : "可在采集设置中开启定时整理"}</span>`;
  }

  function renderDyHot(rows, dy) {
    const hot = (Array.isArray(rows) ? rows : []).map(row => ({
      ...row, url: publicLink("https://www.douyin.com/search/" + encodeURIComponent(row.title || "").replace(/'/g, "%27")),
    }));
    const noLogin = ["missing", "incomplete"].includes(dy?.profile_status) && !dy.login_saved && dy.login !== "已登录";
    const hint = noLogin ? "完成抖音登录后，这里会同步展示热门榜单。" : "暂无热榜缓存，等待下一轮热榜采集自动同步。";
    const emptyHtml = typeof emptyState === "function"
      ? emptyState("暂未采集到热榜", hint, true)
      : `<div class="empty-state is-compact">${hint}</div>`;
    $("dyHot").innerHTML = `<div class="card-head">
        <div>
          <div class="bf-dy-title-row">
            <span class="bf-dy-dot" aria-hidden="true"></span>
            <h2 class="card-title">抖音热榜</h2>
          </div>
          <p class="card-sub tnum">${hot.length ? `最近采集 · ${esc(hot[0].at || "时间未知")}` : "联动抖音冲浪热榜"}</p>
        </div>
        <button class="btn btn-ghost btn-sm bf-dy-jump" type="button" data-jump-stage="douyin">去冲浪 →</button>
      </div>
      ${hot.length ? `<ol class="bf-dy-list">${hot.map((row, index) => `<li class="bf-dy-item">
        <span class="brief-rank bf-dy-rank tnum${index < 3 ? " is-top" : ""}">${String(index + 1).padStart(2, "0")}</span>
        <span class="bf-dy-title">${row.url ? `<a href="${esc(row.url)}" target="_blank" rel="noopener noreferrer">${esc(row.title)} ↗</a>${copyLinkButton(row.url)}` : esc(row.title)}</span>
        ${savedActions("brief", { ...row, source: "抖音热榜" }, true)}
      </li>`).join("")}</ol>` : emptyHtml}`;
    alignCopyLinks($("dyHot"), ".bf-dy-item");
  }

  function renderBriefItems(data) {
    const rows = Array.isArray(data?.items) ? data.items : [];
    const date = state.briefDate;
    const unavailable = !data || data.available === false;
    const listEl = $("briefList");
    listEl.removeAttribute("aria-busy");
    $("briefDayMeta").textContent = unavailable
      ? "归档暂不可用"
      : `${date} · ${rows.length} 条精选 · 近 30 天归档`;

    if (!rows.length) {
      const msg = unavailable ? "暂时无法读取简报" : "这一天还没有收录内容";
      const hint = unavailable ? "可点击右上角刷新重试。" : "换个日期看看，或在上方管理 RSS 订阅源。";
      listEl.innerHTML = typeof emptyState === "function"
        ? emptyState(msg, hint)
        : `<div class="empty-state">${esc(msg)}，${esc(hint)}</div>`;
      return;
    }

    listEl.innerHTML = rows.map((item, i) => {
      const url = publicLink(item.url);
      const rank = String(i + 1).padStart(2, "0");
      return `<details class="watch-entry brief-entry" name="brief-story">
        <summary>
          <span class="brief-rank tnum${i < 3 ? " is-top" : ""}">${rank}</span>
          <span class="watch-main-col bf-story-main">
            <strong class="brief-title" title="${esc(item.title)}">${esc(item.title)}</strong>
            <span class="watch-meta-line bf-story-meta">
              <span class="bf-story-source">${esc(item.source || "热榜简报")}</span>
              ${item.category ? `<span class="bf-meta-dot" aria-hidden="true">·</span><span class="pill pill-xs pill-brief">${esc(item.category)}</span>` : ""}
            </span>
          </span>
          <span class="chevron" aria-hidden="true"></span>
        </summary>
        <div class="watch-detail">
          <div class="note-box">
            <span class="note-label">快读摘要</span>
            <div class="note-text">${esc(item.summary || "这条内容暂无摘要")}</div>
          </div>
          <div class="bf-story-foot">
            ${url
              ? `<a class="btn btn-sm bf-read-link" href="${esc(url)}" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">阅读原文 ↗</a>${copyLinkButton(url)}`
              : '<span class="section-meta">暂无可展示的原链</span>'}
            ${savedActions("brief", item)}
          </div>
        </div>
      </details>`;
    }).join("");
    alignCopyLinks(listEl, ".bf-story-foot");
  }

  async function loadBriefDay(date) {
    const days = state.brief?.days || [];
    const index = days.findIndex((day) => day.date === date);
    if (index < 0) return;
    const ticket = ++state.dayRequest;
    state.briefDate = date;
    $("briefDate").value = date;
    $("btnBriefOlder").disabled = index === days.length - 1;
    $("btnBriefToday").disabled = $("btnBriefNewer").disabled = index === 0;
    $("briefDayMeta").textContent = `${date} · 正在读取…`;

    const listEl = $("briefList");
    listEl.setAttribute("aria-busy", "true");
    listEl.innerHTML = typeof skeletonRows === "function"
      ? skeletonRows(5)
      : '<div class="sk-row"></div><div class="sk-row"></div><div class="sk-row"></div><div class="sk-row"></div><div class="sk-row"></div>';

    const data = await apiGet("brief/day", { date }).catch(() => null);
    if (ticket === state.dayRequest && (!data?.date || data.date === date)) {
      if (Array.isArray(data?.health)) renderHealth({ ...state.brief, health: data.health });
      renderBriefItems(data);
    }
  }

  async function loadBrief() {
    const ticket = ++state.briefRequest;
    ++state.dayRequest;
    const listEl = $("briefList");
    if (!state.brief && listEl && !listEl.children.length) {
      listEl.setAttribute("aria-busy", "true");
      listEl.innerHTML = typeof skeletonRows === "function"
        ? skeletonRows(5)
        : '<div class="sk-row"></div><div class="sk-row"></div><div class="sk-row"></div><div class="sk-row"></div><div class="sk-row"></div>';
    }
    const [data, dy] = await Promise.all([
      apiGet("brief/overview").catch(() => null),
      apiGet("douyin/overview", { hot_only: 1 }).catch(() => state.douyin),
    ]);
    if (ticket !== state.briefRequest) return;
    renderHealth(data);
    renderDyHot(dy?.hot, dy);
    state.brief = data;
    if (!state.rssDirty && !state.rssSaving) state.rssDraft = clone(data?.sources || []);
    renderRssEditor();
    const days = data?.days || [];
    $("briefDate").replaceChildren(...days.map((day, i) => new Option(
      `${i === 0 ? "今天" : day.date} · ${num(day.count)} 条`, day.date
    )));
    $("briefDate").disabled = !days.length;
    if (!days.length) {
      $("btnBriefOlder").disabled = $("btnBriefNewer").disabled = $("btnBriefToday").disabled = true;
      renderBriefItems(null);
      return;
    }
    await loadBriefDay(days.some((day) => day.date === state.briefDate) ? state.briefDate : days[0].date);
  }

  function updateRssState() {
    const count = state.rssDraft.length;
    const hidden = num(state.brief?.hidden_sources);
    const locked = state.rssSaving || !state.brief;

    $("rssCount").innerHTML =
      `<span>${count} / 48 个订阅${hidden ? ` · 含 ${hidden} 个隐藏源` : ""}</span>` +
      (state.rssDirty ? '<span class="pill pill-xs pill-warn">未保存</span>' : "");

    $("btnRssSave").disabled = locked || !state.rssDirty;
    $("btnRssSave").textContent = state.rssSaving ? "保存中…" : "保存订阅";
    $("btnRssDiscard").disabled = locked || !state.rssDirty;
    $("btnRssAdd").disabled = locked || count >= 48;
    $("rssRows").inert = $("rssPresets").inert = locked;

    const editor = $("rssEditor");
    const foot = editor?.querySelector(".bf-rss-foot");
    if (foot) foot.classList.toggle("is-dirty", Boolean(state.rssDirty || state.rssSaving));
    const dirtyHint = editor?.querySelector(".bf-rss-dirty-hint");
    if (dirtyHint) dirtyHint.hidden = !state.rssDirty;
    const cap = editor?.querySelector(".bf-rss-cap");
    if (cap) {
      if (count >= 48) {
        cap.hidden = false;
        cap.innerHTML = '<span class="pill pill-xs pill-danger tnum">已达 48 条上限</span>';
      } else if (count >= 40) {
        cap.hidden = false;
        cap.innerHTML = `<span class="pill pill-xs pill-warn tnum">接近上限 · 还可添加 ${48 - count} 条</span>`;
      } else {
        cap.hidden = true;
        cap.textContent = "";
      }
    }
  }

  function renderRssEditor(message = "") {
    const packs = state.brief?.presets || [];
    $("rssPresets").innerHTML = packs.map((pack) => `<button type="button" class="bf-preset-card" data-rss-pack="${esc(pack.id)}">
        <span class="bf-preset-main">
          <span class="bf-preset-name" title="${esc(pack.name)}">${esc(pack.name)}</span>
          <span class="bf-preset-meta tnum">${num(pack.count)} 个订阅源</span>
        </span>
        <span class="bf-preset-cta">＋ 导入</span>
      </button>`).join("") || '<span class="section-meta">暂无开箱预设包</span>';

    const colsHead = $("rssEditor")?.querySelector(".bf-rss-cols");
    if (colsHead) colsHead.hidden = !state.rssDraft.length;

    const emptyRssHtml = typeof emptyState === "function"
      ? emptyState("暂无公开订阅", "可点击上方预设包一键导入，或点下方按钮自行添加。", true)
      : '<div class="empty-state is-compact">暂无公开订阅，可以导入预设包或自行添加。</div>';

    $("rssRows").innerHTML = state.rssDraft.map((source, i) => `
      <div class="rss-row" data-rss-index="${i}">
        <input type="text" class="input-inline bf-rss-name" maxlength="64" data-rss-field="name" aria-label="订阅 ${i + 1} 名称"
               placeholder="订阅名称" value="${esc(source.name)}" autocomplete="off" />
        <input type="url" class="input-inline mono bf-rss-url" maxlength="2048" data-rss-field="url" aria-label="订阅 ${i + 1} 地址"
               placeholder="RSS/Atom 地址" value="${esc(source.url)}" autocomplete="off" spellcheck="false" />
        <div class="bf-rss-row-actions">
          <button type="button" class="btn btn-ghost btn-sm" data-rss-test>试抓前 3 条</button>
          <button type="button" class="btn btn-sm btn-danger-ghost" data-rss-remove aria-label="移除第 ${i + 1} 个订阅">移除</button>
        </div>
        <div class="rss-preview ui-inset" role="status" hidden></div>
      </div>`).join("") || emptyRssHtml;

    $("rssNotice").textContent = state.brief ? message : "订阅列表读取失败，请先刷新简报。";
    updateRssState();
  }

  async function previewRss(row, button) {
    const preview = row.querySelector(".rss-preview");
    const input = row.querySelector('[data-rss-field="url"]');
    const url = publicLink(input.value.trim());
    preview.hidden = false;
    preview.classList.remove("is-error");
    if (!url) {
      preview.classList.add("is-error");
      preview.textContent = "请填写无需凭据的公开订阅网址。";
      return;
    }
    button.disabled = true;
    preview.innerHTML = '<div class="bf-preview-head"><span class="bf-preview-status"><i class="dot" aria-hidden="true"></i><span>正在试抓前 3 条…</span></span></div>';
    try {
      const data = await apiPost("brief/rss/test", { url });
      if (url !== publicLink(input.value.trim())) return;
      const rows = (data.items || []).slice(0, 3);
      if (!rows.length) {
        preview.textContent = "没有可预览的条目，请检查订阅格式。";
        return;
      }
      preview.innerHTML = `<div class="bf-preview-head">
          <span class="bf-preview-status"><i class="dot is-ok" aria-hidden="true"></i><span>试抓成功 · 预览前 ${rows.length} 条</span></span>
        </div>
        <ol class="bf-preview-list">${rows.map((item, idx) => {
          const link = publicLink(item.url);
          const title = esc(item.title).replace(/\s+·\s+/g, "\u00a0·\u00a0");
          const titleHtml = link
            ? `<a class="bf-preview-title" href="${esc(link)}" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">${title} ↗</a>${copyLinkButton(link)}`
            : `<span class="bf-preview-title">${title}</span>`;
          const snippetHtml = item.summary
            ? `<span class="bf-preview-snippet">${esc(item.summary)}</span>`
            : "";
          return `<li class="bf-preview-item">
            <span class="bf-preview-idx mono tnum">${String(idx + 1).padStart(2, "0")}</span>
            <span class="bf-preview-body">${titleHtml}${snippetHtml}</span>
          </li>`;
        }).join("")}</ol>`;
    } catch {
      preview.classList.add("is-error");
      preview.textContent = "试抓失败，请检查订阅地址或稍后再试。";
    } finally {
      button.disabled = false;
    }
  }

  async function importRss(button) {
    button.disabled = true;
    try {
      const data = await apiPost("brief/rss/preset", { id: button.dataset.rssPack });
      if (!button.isConnected || state.rssSaving) return;
      let added = 0;
      for (const source of data.sources || []) {
        if (state.rssDraft.length >= 48) break;
        if (state.rssDraft.some((row) => row.name.trim() === source.name || publicLink(row.url.trim()) === publicLink(source.url))) continue;
        state.rssDraft.push({ name: source.name, url: source.url });
        added++;
      }
      if (added) state.rssDirty = true;
      renderRssEditor(added ? `已添加 ${added} 个订阅，点击「保存订阅」后生效。` : "没有可添加的新订阅，请检查重复项或数量上限。");
    } catch {
      $("rssNotice").textContent = "无法导入预设，请刷新后重试。";
    } finally {
      button.disabled = false;
    }
  }

  async function saveRss() {
    if (!state.brief || state.rssSaving || !state.rssDirty) return;
    const sources = state.rssDraft.map((row) => ({ name: row.name.trim(), url: publicLink(row.url.trim()) }));
    if (sources.some((row) => !row.name || !row.url) || new Set(sources.map((row) => row.name)).size !== sources.length ||
        new Set(sources.map((row) => row.url)).size !== sources.length) {
      $("rssNotice").textContent = "请补全名称和公开地址，并移除重复项。";
      return;
    }
    state.rssSaving = true;
    updateRssState();
    try {
      const result = await apiPost("brief/rss/save", { sources });
      if (!result.saved) throw new Error();
      state.rssDraft = clone(result.sources || sources);
      if (state.brief) state.brief.sources = clone(state.rssDraft);
      state.rssDirty = false;
      renderRssEditor("已保存，下次采集将使用新订阅。");
    } catch {
      $("rssNotice").textContent = "保存未确认，已保留修改。请检查公开地址和订阅名称。";
    } finally {
      state.rssSaving = false;
      updateRssState();
    }
  }

  /* ───────────────────── Unified 5-in-1 Slide-Over Settings Drawer ───────────────────── */

  function inferTiebaScheduleMode(tb) {
    if (tb.schedule_mode && ["companion", "auto", "fixed"].includes(tb.schedule_mode)) {
      return tb.schedule_mode;
    }
    if (Array.isArray(tb.FIXED_ROUND_TIMES) && tb.FIXED_ROUND_TIMES.length > 0 && tb.AUTO_SCHEDULE === false) {
      return "fixed";
    }
    if (tb.AUTO_SCHEDULE === false) return "fixed";
    return "companion";
  }

  function hydrateTiebaConfig(raw) {
    const src = raw?.values || raw || {};
    const merged = { ...clone(DEFAULT_TIEBA), ...src };
    merged.BARS = Array.isArray(merged.BARS) ? merged.BARS.filter(Boolean) : [];
    merged.FIXED_ROUND_TIMES = Array.isArray(merged.FIXED_ROUND_TIMES)
      ? merged.FIXED_ROUND_TIMES.map((t) => String(t || "").trim()).filter((t) => /^\d{2}:\d{2}$/.test(t)).sort()
      : [];

    merged.schedule_mode = inferTiebaScheduleMode(merged);
    return merged;
  }

  function computeDirty() {
    const changedMedia = Object.keys(diffDict(state.configBaseline.media, state.configDraft.media)).length;
    const changedSurf = Object.keys(diffDict(state.configBaseline.surf, state.configDraft.surf)).length;
    const changedTieba =
      Object.keys(diffDict(state.configBaseline.tieba, state.configDraft.tieba)).length +
      (state.tiebaBdussDraft.trim() ? 1 : 0);
    const changedMore = Object.keys(EXTRA_SETTINGS).reduce((count, scope) =>
      count + Object.keys(diffDict(state.configBaseline[scope], state.configDraft[scope])).length, 0);
    const total = changedMedia + changedSurf + changedTieba + changedMore;
    state.dirty = total > 0;
    $("settingsDirtyDot").hidden = !state.dirty;
    $("saveDock").hidden = !(state.settingsOpen && state.dirty);
    $("saveDockText").textContent = `有 ${total} 项配置更改尚未保存`;
  }

  function renderProviderCombo(scope, field, value, list, emptyLabel, placeholder) {
    value = value || "";
    const known = list.some((i) => i.id === value);
    const selVal = value === "" ? "" : known ? value : "__custom__";
    const opts = [
      `<option value="" ${selVal === "" ? "selected" : ""}>${esc(emptyLabel)}</option>`,
      ...list.map((i) => `<option value="${esc(i.id)}" ${selVal === i.id ? "selected" : ""}>${esc(i.label)}</option>`),
      `<option value="__custom__" ${selVal === "__custom__" ? "selected" : ""}>手动填写自定义 ID…</option>`,
    ].join("");
    return `
      <div class="provider-combo">
        <select class="field-select w-md" data-prov-select="${scope}.${field}" aria-label="${esc(emptyLabel)}">
          <button type="button"><selectedcontent></selectedcontent></button>${opts}
        </select>
        <input class="field-input w-md mono" type="text" aria-label="自定义模型 ID" ${selVal === "__custom__" ? "" : "hidden"} data-bind="${scope}.${field}" value="${esc(value || "")}" placeholder="${esc(placeholder)}" />
      </div>
    `;
  }

  function renderToggle(scope, field, checked) {
    return `
      <label class="switch">
        <input type="checkbox" data-bind-bool="${scope}.${field}" ${checked ? "checked" : ""} />
        <span class="switch-track"></span>
      </label>
    `;
  }

  function renderChipEditor(scope, field, items, placeholder, numericOnly) {
    const chips = (items || [])
      .map(
        (item, idx) =>
          `<span class="tag-chip" title="${esc(item)}"><span>${esc(item)}</span><button type="button" data-chip-del="${scope}.${field}" data-idx="${idx}" aria-label="删除 ${esc(item)}">×</button></span>`
      )
      .join("");
    return `
      <div class="chip-editor">
        <div class="chip-list">${chips || `<span class="s-hint">暂未添加</span>`}</div>
        <div class="chip-input-row">
          <input class="field-input ${numericOnly ? "mono" : ""}" type="text" data-chip-input="${scope}.${field}" data-numeric="${numericOnly ? "1" : "0"}" placeholder="${esc(placeholder)}" />
          <button class="btn btn-sm" type="button" data-chip-add="${scope}.${field}" data-numeric="${numericOnly ? "1" : "0"}">添加</button>
        </div>
      </div>
    `;
  }

  function renderSettingsPane() {
    if (!state.configLoaded) {
      $("settingsPane").innerHTML = `<div class="empty-state is-compact">正在读取设置…</div>`;
      return;
    }
    document.querySelectorAll("[data-sg]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.sg === state.settingsGroup);
    });

    const pp = state.configDraft.public_persona;
    const m = state.configDraft.media;
    const s = state.configDraft.surf;
    const t = state.configDraft.tieba;
    const pane = $("settingsPane");

    if (state.settingsGroup === "schedule") {
      const comp = state.overview?.surf?.companion_state || {};
      const biliLinked = s.schedule_mode === "companion" && comp.available;
      const tiebaLinked = t.schedule_mode === "companion" && getTiebaData().schedule?.companion_state?.available;
      const compStatusTxt = comp.available
        ? comp.silent ? "休息中，已暂停定时浏览" : comp.busy ? "日程忙碌，暂缓主动分享" : comp.idle_ready ? "当前空闲，可以安排浏览" : "刚刚聊过天，稍后再浏览"
        : "当前按独立作息运行，可在下方设置静默时段。";

      pane.innerHTML = `
        <div class="sg-head">
          <h3 class="sg-title">01 · 浏览时间与静默时段</h3>
          <p class="sg-desc">B 站和贴吧可以分别设置浏览时间。接入陪伴插件后，也可以跟随它的作息。</p>
        </div>

        <div class="s-callout">${esc(compStatusTxt)}</div>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title"><i class="set-group-dot is-bili" aria-hidden="true"></i>B 站冲浪作息</h4>
            <p class="set-group-desc">控制后台定时看片的开关、排期节奏与静默休眠时段。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">开启后台自主 B 站冲浪</div>
                <div class="s-hint">关闭后仍可在聊天中解析链接和回看视频。</div>
              </div>
              <div class="s-ctrl">${renderToggle("surf", "enabled", s.enabled)}</div>
            </div>

            <div class="s-row is-stack">
              <div class="set-row-top">
                <div class="s-meta">
                  <div class="s-label">B 站看片排期模式</div>
                  <div class="s-hint">保存后会重新安排今天剩下的浏览时间。</div>
                </div>
                <select class="field-select" data-bind="surf.schedule_mode" aria-label="B站排期模式">
                  <option value="companion" ${s.schedule_mode === "companion" ? "selected" : ""}>自动安排（可跟随陪伴作息）</option>
                  <option value="floating" ${s.schedule_mode === "floating" ? "selected" : ""}>按空闲时段分配</option>
                  <option value="manual" ${s.schedule_mode === "manual" ? "selected" : ""}>按固定时间浏览</option>
                </select>
              </div>
              <div class="inline-params">
                ${s.schedule_mode !== "manual"
                  ? `<label class="param-pair">每日轮数（轮）<input class="field-input" type="number" min="1" max="8" data-bind-int="surf.rounds_per_day" value="${esc(s.rounds_per_day)}" /></label>
                     <label class="param-pair">最小间隔（分）<input class="field-input" type="number" min="1" max="720" data-bind-int="surf.min_gap_minutes" value="${esc(s.min_gap_minutes)}" /></label>`
                  : `<label class="param-pair set-param-wide">固定时间点<input class="field-input w-wide-left mono" type="text" data-bind="surf.manual_times" value="${esc(s.manual_times)}" placeholder="如 09:30" /></label>`}
                <label class="param-pair">单轮上限（部）<input class="field-input" type="number" min="1" max="15" data-bind-int="surf.per_round_limit" value="${esc(s.per_round_limit)}" /></label>
                <label class="param-pair">热门入池（部）<input class="field-input" type="number" min="4" max="6" data-bind-int="surf.popular_max_candidates" value="${esc(s.popular_max_candidates)}" /></label>
                <label class="param-pair">全天上限（部）<input class="field-input" type="number" min="1" max="120" data-bind-int="surf.daily_watch_limit" value="${esc(s.daily_watch_limit)}" /></label>
              </div>
            </div>

            <div class="s-row ${biliLinked ? "is-disabled" : ""}">
              <div class="s-meta">
                <div class="s-label">B 站静默时段</div>
                <div class="s-hint">${biliLinked ? "当前跟随陪伴作息。切换到自定义时间后可编辑。" : "允许跨过午夜。静默时段内暂停定时浏览与主动分享。"}</div>
              </div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">开始时间<input class="field-input w-time" type="time" data-bind="surf.sleep_start" value="${esc(s.sleep_start)}" ${biliLinked ? "disabled" : ""} /></label>
                <label class="param-pair">结束时间<input class="field-input w-time" type="time" data-bind="surf.sleep_end" value="${esc(s.sleep_end)}" ${biliLinked ? "disabled" : ""} /></label>
              </div>
            </div>

            <div class="s-row" ${!comp.available || biliLinked ? "hidden" : ""}>
              <div class="s-meta">
                <div class="s-label">日程忙碌时暂停浏览</div>
                <div class="s-hint">使用自定义时间时，仍会避开陪伴插件的休息和忙碌时段。</div>
              </div>
              <div class="s-ctrl">${renderToggle("surf", "companion_quiet", s.companion_quiet)}</div>
            </div>
          </div>
        </section>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title"><i class="set-group-dot is-tieba" aria-hidden="true"></i>贴吧冲浪作息</h4>
            <p class="set-group-desc">安排贴吧每日逛吧轮次、消息轮询间隔与互动暂停时长。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row is-stack">
              <div class="set-row-top">
                <div class="s-meta">
                  <div class="s-label">贴吧浏览时间</div>
                  <div class="s-hint">按每天的浏览轮数和最小间隔安排，也可以自己指定时间。</div>
                </div>
                <select class="field-select" data-bind="tieba.schedule_mode" aria-label="贴吧排期模式">
                  <option value="companion" ${t.schedule_mode === "companion" ? "selected" : ""}>自动安排（可跟随陪伴作息）</option>
                  <option value="auto" ${t.schedule_mode === "auto" ? "selected" : ""}>按空闲时段分配</option>
                  <option value="fixed" ${t.schedule_mode === "fixed" ? "selected" : ""}>按固定时间浏览</option>
                </select>
              </div>
              <div class="inline-params">
                ${t.schedule_mode !== "fixed"
                  ? `<label class="param-pair">最少轮数（轮）<input class="field-input" type="number" min="1" max="24" data-bind-int="tieba.DAILY_ROUNDS_MIN" value="${esc(t.DAILY_ROUNDS_MIN)}" /></label>
                     <label class="param-pair">最多轮数（轮）<input class="field-input" type="number" min="1" max="24" data-bind-int="tieba.DAILY_ROUNDS_MAX" value="${esc(t.DAILY_ROUNDS_MAX)}" /></label>
                     <label class="param-pair">最小间隔（分）<input class="field-input" type="number" min="1" max="720" data-bind-int="tieba.MIN_ROUND_GAP_MINUTES" value="${esc(t.MIN_ROUND_GAP_MINUTES)}" /></label>`
                  : ""}
                <label class="param-pair">检查新消息间隔（分）<input class="field-input" type="number" min="1" max="1440" data-bind-int="tieba.NOTICE_POLL_MINUTES" value="${esc(t.NOTICE_POLL_MINUTES)}" /></label>
                <label class="param-pair">互动暂停（分）<input class="field-input" type="number" min="1" max="719" data-bind-int="tieba.BREAKER_MINUTES" value="${esc(t.BREAKER_MINUTES)}" /></label>
              </div>
              ${t.schedule_mode === "fixed"
                ? `<div class="set-subblock">
                     <div class="s-hint">固定浏览时间（24 小时制）</div>
                     <div class="chip-editor">
                       <div class="chip-list">
                         ${(t.FIXED_ROUND_TIMES || []).length
                           ? t.FIXED_ROUND_TIMES.map((tm, idx) => `<span class="tag-chip mono tnum">${esc(tm)}<button type="button" data-chip-del="tieba.FIXED_ROUND_TIMES" data-idx="${idx}" aria-label="删除 ${esc(tm)}">×</button></span>`).join("")
                           : `<span class="s-hint">暂未添加固定时间点</span>`}
                       </div>
                       <div class="chip-input-row">
                         <input id="inpTiebaFixedTime" class="field-input w-time" type="time" value="14:00" />
                         <button class="btn btn-sm" type="button" data-action="add-tieba-time">添加时间点</button>
                       </div>
                     </div>
                   </div>`
                : ""}
            </div>

            <div class="s-row ${tiebaLinked ? "is-disabled" : ""}">
              <div class="s-meta">
                <div class="s-label">贴吧自定义休眠静默时段</div>
                <div class="s-hint">${tiebaLinked ? "当前跟随陪伴作息。切换到自定义时间后可编辑。" : "休眠时段内暂停定时逛吧与主动推荐。"}</div>
              </div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">开始时间<input class="field-input w-time" type="time" data-bind="tieba.SLEEP_START" value="${esc(t.SLEEP_START)}" ${tiebaLinked ? "disabled" : ""} /></label>
                <label class="param-pair">结束时间<input class="field-input w-time" type="time" data-bind="tieba.SLEEP_END" value="${esc(t.SLEEP_END)}" ${tiebaLinked ? "disabled" : ""} /></label>
              </div>
            </div>
          </div>
        </section>
      `;
    } else if (state.settingsGroup === "routing") {
      pane.innerHTML = `
        <div class="sg-head">
          <h3 class="sg-title">02 · 模型与音画</h3>
          <p class="sg-desc">从 AstrBot 已配置的模型中选择，也可以在右侧直接填写模型 ID。</p>
        </div>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title"><i class="set-group-dot" aria-hidden="true"></i>公开发言人设</h4>
            <p class="set-group-desc">B 站评论 / 私信 / 动态与贴吧回帖发帖共用；私聊推荐仍跟随会话人设。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row">
              <div class="s-label">人设模式</div>
              <select class="field-select w-md" data-bind="public_persona.mode" aria-label="人设模式">
                <option value="name" ${pp.mode === "name" ? "selected" : ""}>仅角色名</option>
                <option value="host" ${pp.mode === "host" ? "selected" : ""}>AstrBot 人设</option>
                <option value="custom" ${pp.mode === "custom" ? "selected" : ""}>自定义</option>
              </select>
            </div>
            ${pp.mode === "host" ? `
              <div class="s-row">
                <div class="s-label">AstrBot 人设</div>
                <select class="field-select w-md" data-bind="public_persona.persona_id" aria-label="AstrBot 人设">
                  <option value="">跟随 AstrBot 默认人设</option>
                  ${[...new Set([...state.personas, pp.persona_id])].filter(Boolean).map(id =>
                    `<option value="${esc(id)}" ${id === pp.persona_id ? "selected" : ""}>${esc(id)}</option>`).join("")}
                </select>
              </div>` : ""}
            ${pp.mode === "custom" ? `
              <div class="s-row is-stack">
                <div class="set-row-top">
                  <div class="s-label">自定义人设</div>
                  <span id="personaPromptCount" class="section-meta tnum">${num(pp.custom_prompt.length)} / 2000</span>
                </div>
                <textarea class="field-textarea" maxlength="2000" data-bind="public_persona.custom_prompt" placeholder="公开发言语气和性格">${esc(pp.custom_prompt)}</textarea>
              </div>` : ""}
          </div>
        </section>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title"><i class="set-group-dot is-media" aria-hidden="true"></i>媒体识图与语音转写</h4>
            <p class="set-group-desc">负责视频故事板抽帧理解、网页识图及音轨转写策略。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">视频画面与故事板模型</div>
                <div class="s-hint">留空时先使用宿主的图片描述模型，再尝试当前会话或默认模型。纯文本模型使用字幕或正文。</div>
              </div>
              <div class="s-ctrl">
                ${renderProviderCombo("media", "video_visual_provider_id", m.video_visual_provider_id, state.providers.chat, "自动选择", "自定义模型 ID")}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">网页识图 / 封面识图服务 ID</div>
              </div>
              <div class="s-ctrl">
                ${renderProviderCombo("media", "vision_provider_id", m.vision_provider_id, state.providers.chat, "自动选择", "模型 ID")}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">语音转写服务</div>
                <div class="s-hint">开启必剪后，部分视频的音频会发送到必剪云端转写。</div>
              </div>
              <div class="s-ctrl">
                ${renderProviderCombo("media", "video_stt_provider_id", m.video_stt_provider_id, state.providers.stt, "自动选择转写服务", "留空自动探测")}
                <span class="param-pair">必剪云转写 ${renderToggle("media", "enable_bcut", m.enable_bcut)}</span>
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">短片时长与画面分析超时</div>
                <div class="s-hint">短片优先用 AstrBot 的转写服务；启用必剪后，长片优先用必剪。</div>
              </div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">短片时长上限（秒）<input class="field-input" type="number" min="10" max="300" data-bind-int="media.short_video_threshold_sec" value="${esc(m.short_video_threshold_sec)}" /></label>
                <label class="param-pair">画面分析超时（秒）<input class="field-input" type="number" min="10" max="150" data-bind-int="media.storyboard_timeout_sec" value="${esc(m.storyboard_timeout_sec)}" /></label>
              </div>
            </div>
          </div>
        </section>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title"><i class="set-group-dot is-bili" aria-hidden="true"></i>B 站模型路由</h4>
            <p class="set-group-desc">按场景分流看片、候选筛选与互动发言所用模型。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">B 站通用模型</div>
              </div>
              <div class="s-ctrl">
                ${renderProviderCombo("surf", "provider_id", s.provider_id, state.providers.chat, "跟随宿主默认", "自动选择")}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta"><div class="s-label">B 站和抖音决策预筛</div><div class="s-hint">关闭或不可用时使用文本模型</div></div>
              <div class="s-ctrl">${renderToggle("surf", "enable_decision_model", s.enable_decision_model)}
                <input aria-label="决策模型名称" class="field-input" data-bind="surf.decision_model" placeholder="留空回退文本模型" value="${esc(s.decision_model)}" />
              </div>
            </div>
            ${[["decision_provider_id", "预筛回退"], ["watch_provider_id", "B 站冲浪"], ["comment_provider_id", "B 站短评 / 推片 / 动态"]].map(([field, label]) => `
              <div class="s-row">
                <div class="s-meta">
                  <div class="s-label">${label}模型</div>
                </div>
                <div class="s-ctrl">
                  ${renderProviderCombo("surf", field, s[field], state.providers.chat, "留空跟随主力", "模型 ID")}
                </div>
              </div>
            `).join("")}

            <div class="s-row" ${state.overview?.media?.codex_gateway_up == null ? "hidden" : ""}>
              <div class="s-meta">
                <div class="s-label">本机模型速度与推理强度</div>
                <div class="s-hint">仅在所选模型支持时生效。</div>
              </div>
              <div class="s-ctrl inline-params">
                <span class="param-pair">速度档
                  <select class="field-select w-sm" data-bind="surf.service_tier">
                    <option value="default" ${s.service_tier === "default" ? "selected" : ""}>default（普通）</option>
                    <option value="priority" ${s.service_tier === "priority" ? "selected" : ""}>priority（加速）</option>
                    <option value="ultrafast" ${s.service_tier === "ultrafast" ? "selected" : ""}>ultrafast（极速）</option>
                  </select>
                </span>
                <span class="param-pair">推理强度
                  <select class="field-select w-sm" data-bind="surf.reasoning_effort">
                    <option value="low" ${s.reasoning_effort === "low" ? "selected" : ""}>low</option>
                    <option value="medium" ${s.reasoning_effort === "medium" ? "selected" : ""}>medium</option>
                    <option value="high" ${s.reasoning_effort === "high" ? "selected" : ""}>high</option>
                  </select>
                </span>
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">B 站候选视频筛选模型</div>
                <div class="s-hint">留空使用 B 站通用模型，也可以指定更快的轻量模型。</div>
              </div>
              <div class="s-ctrl">
                ${renderProviderCombo("surf", "search_provider_id", s.search_provider_id, state.providers.chat, "跟随 B 站主力模型", "留空跟随主力")}
              </div>
            </div>
          </div>
        </section>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title"><i class="set-group-dot is-tieba" aria-hidden="true"></i>贴吧模型与绘图</h4>
            <p class="set-group-desc">配置贴吧阅读、公开发言、自绘插画与见闻去重向量模型。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">贴吧通用模型</div>
                <div class="s-hint">用于阅读、整理吧规、制定计划和提取见闻。</div>
              </div>
              <div class="s-ctrl">
                ${renderProviderCombo("tieba", "PROVIDER_ID", t.PROVIDER_ID, state.providers.chat, "自动选择", "输入模型 ID")}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">贴吧回复与发帖模型</div>
                <div class="s-hint">也用于撰写帖子推荐。留空或请求失败时尝试通用模型。</div>
              </div>
              <div class="s-ctrl">
                ${renderProviderCombo("tieba", "PUBLIC_PROVIDER_ID", t.PUBLIC_PROVIDER_ID, state.providers.chat, "跟随贴吧通用模型", "模型 ID")}
              </div>
            </div>

            <div class="s-row is-stack">
              <div class="s-meta">
                <div class="s-label">贴吧插画、表情模型与每日上限</div>
                <div class="s-hint">设置发帖插画和表情包使用的绘图模型，以及每天可生成的数量。</div>
              </div>
              <div class="inline-params">
                <input class="field-input w-model mono" type="text" data-bind="tieba.IMAGE_GEN_PROVIDER_ID" value="${esc(t.IMAGE_GEN_PROVIDER_ID)}" placeholder="绘图模型 ID" />
                <label class="param-pair">日插画上限（张）<input class="field-input" type="number" min="0" max="100" data-bind-int="tieba.DAILY_DRAW_LIMIT" value="${esc(t.DAILY_DRAW_LIMIT)}" /></label>
                <label class="param-pair">日表情包上限（张）<input class="field-input" type="number" min="0" max="100" data-bind-int="tieba.DAILY_MEME_LIMIT" value="${esc(t.DAILY_MEME_LIMIT)}" /></label>
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">贴吧见闻向量模型</div>
                <div class="s-hint">用于查找相似的帖子摘要，减少重复记录。</div>
              </div>
              <div class="s-ctrl">
                <input class="field-input w-model mono" type="text" data-bind="tieba.EMBEDDING_PROVIDER_ID" value="${esc(t.EMBEDDING_PROVIDER_ID)}" placeholder="向量模型 ID" />
              </div>
            </div>
          </div>
        </section>
      `;
    } else if (state.settingsGroup === "bili") {
      const acct = state.overview?.account || {};
      pane.innerHTML = `
        <div class="sg-head">
          <h3 class="sg-title">03 · B 站策略、互动上限与内容偏好</h3>
          <p class="sg-desc">管理登录状态、观看方式和内容偏好。点赞、收藏、评论等互动需单独开启。</p>
        </div>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title"><i class="set-group-dot is-bili" aria-hidden="true"></i>账号与看片策略</h4>
            <p class="set-group-desc">维护本机登录凭据、视频抽帧深度与候选内容来源。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">B 站登录与续期</div>
                <div class="s-hint">${acct.logged_in ? `当前已登录（${esc(acct.uname_masked || "已就绪")}）· 登录续期信息 ${acct.has_refresh_token ? "已保存" : "缺失"}` : "扫码登录后，登录信息将保存在本机。"}${state.refreshCheckMsg ? ` · ${esc(state.refreshCheckMsg)}` : ""}</div>
              </div>
              <div class="s-ctrl">
                <button class="btn btn-sm" type="button" data-action="bili-qr">扫码登录 / 换绑</button>
                <button class="btn btn-sm" type="button" data-action="bili-refresh-check">检查登录续期</button>
              </div>
            </div>

            <div class="s-row is-stack">
              <div class="s-meta">
                <div class="s-label">看片深度与抽帧策略</div>
                <div class="s-hint">观看记录会标明参考了字幕、语音还是画面。</div>
              </div>
              <div class="radio-list">
                ${STRATEGY_OPTIONS.map(
                  (opt) => `
                    <label class="radio-opt ${s.strategy === opt.value ? "is-active" : ""}">
                      <input type="radio" name="surf_strategy" value="${opt.value}" data-bind="surf.strategy" ${s.strategy === opt.value ? "checked" : ""} />
                      <div><div class="s-label">${esc(opt.title)}</div><div class="s-hint">${esc(opt.desc)}</div></div>
                    </label>
                  `
                ).join("")}
              </div>
              <div class="inline-params">
                <label class="param-pair">最大抽帧（格）<input class="field-input" type="number" min="4" max="12" data-bind-int="surf.frame_limit" value="${esc(s.frame_limit)}" /></label>
                <label class="param-pair">单部最长（分）<input class="field-input" type="number" min="1" max="240" data-bind-int="surf.max_duration_minutes" value="${esc(s.max_duration_minutes)}" /></label>
              </div>
            </div>

            <div class="s-row is-stack">
              <div class="s-meta"><div class="s-label">视频来源</div></div>
              <div class="toggle-grid">
                ${SOURCE_SWITCHES.map((sw) => `<div class="toggle-cell"><span>${esc(sw.label)}</span>${renderToggle("surf", sw.key, s[sw.key])}</div>`).join("")}
              </div>
            </div>

            ${s.chat_topics
              ? `<div class="s-row is-stack">
                   <div class="s-meta"><div class="s-label">授权提取话头的群聊（脱敏回显）</div><div class="s-hint">仅从主人私聊与下列群近 24h 提取脱敏通用兴趣词，绝不跨群串原话。</div></div>
                   ${renderChipEditor("surf", "chat_groups", s.chat_groups, "群号或群聊 ID", false)}
                 </div>`
              : ""}
          </div>
        </section>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title">互动权限与每日上限</h4>
            <p class="set-group-desc">关闭对应开关时，关联的分数门槛与上限控件会自动置灰停用。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row">
              <div class="s-meta"><div class="s-label">点赞</div><div class="s-hint">评分达到门槛时自动点赞（永久不投币）。</div></div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">最低分<input class="field-input" type="number" step="0.5" min="0" max="10" data-bind-float="surf.like_min_score" value="${esc(s.like_min_score)}" /></label>
                <label class="param-pair">日上限<input class="field-input" type="number" min="0" max="200" data-bind-int="surf.like_daily_limit" value="${esc(s.like_daily_limit)}" /></label>
                ${renderToggle("surf", "like_enabled", s.like_enabled)}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta"><div class="s-label">收藏与指定收藏夹 ID</div><div class="s-hint">留空走默认收藏夹。</div></div>
              <div class="s-ctrl inline-params">
                <input class="field-input w-id mono" type="text" data-bind="surf.favorite_folder_id" value="${esc(s.favorite_folder_id)}" placeholder="收藏夹ID" />
                <label class="param-pair">最低分<input class="field-input" type="number" step="0.5" min="0" max="10" data-bind-float="surf.favorite_min_score" value="${esc(s.favorite_min_score)}" /></label>
                <label class="param-pair">日上限<input class="field-input" type="number" min="0" max="200" data-bind-int="surf.favorite_daily_limit" value="${esc(s.favorite_daily_limit)}" /></label>
                ${renderToggle("surf", "favorite_enabled", s.favorite_enabled)}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta"><div class="s-label">关注 UP 主</div><div class="s-hint">仅对极高分作品触发关注。</div></div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">最低分<input class="field-input" type="number" step="0.5" min="0" max="10" data-bind-float="surf.follow_min_score" value="${esc(s.follow_min_score)}" /></label>
                <label class="param-pair">日上限<input class="field-input" type="number" min="0" max="200" data-bind-int="surf.follow_daily_limit" value="${esc(s.follow_daily_limit)}" /></label>
                ${renderToggle("surf", "follow_enabled", s.follow_enabled)}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta"><div class="s-label">主动短评与公开可见性检查</div><div class="s-hint">评论发出 90 秒和 10 分钟后，分别检查其他人是否能看到。</div></div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">最低分<input class="field-input" type="number" step="0.5" min="0" max="10" data-bind-float="surf.comment_min_score" value="${esc(s.comment_min_score)}" /></label>
                <label class="param-pair">日上限<input class="field-input" type="number" min="0" max="200" data-bind-int="surf.comment_daily_limit" value="${esc(s.comment_daily_limit)}" /></label>
                <span class="param-pair">检查可见性 ${renderToggle("surf", "verify_enabled", s.verify_enabled)}</span>
                ${renderToggle("surf", "comment_enabled", s.comment_enabled)}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta"><div class="s-label">评论回复通知</div><div class="s-hint">定时检查网友追评，过滤广告与杠精。</div></div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">检查间隔（分）<input class="field-input" type="number" min="1" max="1440" data-bind-int="surf.reply_interval_minutes" value="${esc(s.reply_interval_minutes)}" /></label>
                <label class="param-pair">日上限<input class="field-input" type="number" min="0" max="200" data-bind-int="surf.reply_daily_limit" value="${esc(s.reply_daily_limit)}" /></label>
                ${renderToggle("surf", "reply_enabled", s.reply_enabled)}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta"><div class="s-label">每日空间动态</div><div class="s-hint">在允许时段分享当天印象最深的看片碎碎念。</div></div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">开始时间<input class="field-input w-time" type="time" data-bind="surf.dynamic_start" value="${esc(s.dynamic_start)}" /></label>
                <label class="param-pair">结束时间<input class="field-input w-time" type="time" data-bind="surf.dynamic_end" value="${esc(s.dynamic_end)}" /></label>
                <label class="param-pair">日上限<input class="field-input" type="number" min="0" max="200" data-bind-int="surf.dynamic_daily_limit" value="${esc(s.dynamic_daily_limit)}" /></label>
                ${renderToggle("surf", "dynamic_enabled", s.dynamic_enabled)}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta"><div class="s-label">私信处理</div><div class="s-hint">避免重复回复，拦截引导访问外链的私信。</div></div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">检查间隔（分）<input class="field-input" type="number" min="1" max="1440" data-bind-int="surf.pm_interval_minutes" value="${esc(s.pm_interval_minutes)}" /></label>
                <label class="param-pair">单人/日<input class="field-input" type="number" min="0" max="200" data-bind-int="surf.pm_peer_daily_limit" value="${esc(s.pm_peer_daily_limit)}" /></label>
                <label class="param-pair">全局/日<input class="field-input" type="number" min="0" max="200" data-bind-int="surf.pm_daily_limit" value="${esc(s.pm_daily_limit)}" /></label>
                <span class="param-pair">拦外链 ${renderToggle("surf", "pm_block_links", s.pm_block_links)}</span>
                ${renderToggle("surf", "pm_enabled", s.pm_enabled)}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta"><div class="s-label">主动推片给主人 &amp; 72h 补看回聊</div></div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">推片分<input class="field-input" type="number" step="0.5" min="0" max="10" data-bind-float="surf.share_min_score" value="${esc(s.share_min_score)}" /></label>
                <label class="param-pair">日上限<input class="field-input" type="number" min="0" max="200" data-bind-int="surf.share_daily_limit" value="${esc(s.share_daily_limit)}" /></label>
                <span class="param-pair">补看回聊 ${renderToggle("surf", "watchlist_callback_enabled", s.watchlist_callback_enabled)}</span>
                ${renderToggle("surf", "share_enabled", s.share_enabled)}
              </div>
            </div>
          </div>
          <p class="set-foot-note">全部主动分享都使用 AstrBot 插件配置中「使用范围与主人会话」的主人私聊会话。</p>
        </section>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title">内容偏好与屏蔽</h4>
            <p class="set-group-desc">定制选片口味、屏蔽雷区关键词与特别关注的 UP 主。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row is-stack"><div class="s-label">偏爱标签</div>${renderChipEditor("surf", "prefer_tags", s.prefer_tags, "如单机游戏、猫狗日常", false)}</div>
            <div class="s-row is-stack"><div class="s-label">雷点屏蔽</div>${renderChipEditor("surf", "avoid_tags", s.avoid_tags, "如：标题党、引战挂人", false)}</div>
            <div class="s-row is-stack"><div class="s-label">新鲜探索种子</div>${renderChipEditor("surf", "explore_seeds", s.explore_seeds, "想探索的新领域", false)}</div>
            <div class="s-row is-stack"><div class="s-label">标题屏蔽词</div>${renderChipEditor("surf", "blocked_words", s.blocked_words, "命中即跳过", false)}</div>
            <div class="s-row is-stack">
              <div class="s-label">特关 UP 主 UID / 屏蔽 UP 主 UID</div>
              <div class="s-hint">特关优先留意新投稿：</div>
              ${renderChipEditor("surf", "special_follow_uids", s.special_follow_uids, "纯数字特关 UID", true)}
              <div class="s-hint set-hint-gap">屏蔽指定 UP 主投稿：</div>
              ${renderChipEditor("surf", "blocked_uids", s.blocked_uids, "纯数字屏蔽 UID", true)}
            </div>

            <div class="s-row is-stack">
              <div class="set-row-top">
                <div class="s-label">补充冲浪叮嘱</div>
                <span id="extraPromptCount" class="section-meta tnum">${num(s.extra_prompt?.length)} / 2000</span>
              </div>
              <textarea class="field-textarea" maxlength="2000" data-bind="surf.extra_prompt" placeholder="追加冲浪叮嘱（可选）">${esc(s.extra_prompt || "")}</textarea>
            </div>
          </div>
        </section>
      `;
    } else if (state.settingsGroup === "tieba") {
      const tb = getTiebaData();
      pane.innerHTML = `
        <div class="sg-head">
          <h3 class="sg-title">04 · 贴吧浏览与互动</h3>
          <p class="sg-desc">只有名单中的贴吧可参与互动。按需开启每种操作，首次使用建议只浏览。</p>
        </div>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title"><i class="set-group-dot is-tieba" aria-hidden="true"></i>账号与互动开关</h4>
            <p class="set-group-desc">管理贴吧登录状态、常驻名单与各项互动权限。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">贴吧账号登录态</div>
                <div class="s-hint">${tb.auth_status === "ok" ? `当前已登录：${esc(tb.account?.name || "贴吧账号")} ${esc(tb.account?.uid_masked || "")}` : "尚未登录或凭据已失效，推荐点击右侧直接扫码换绑。"}</div>
              </div>
              <div class="s-ctrl">
                <button class="btn btn-sm" type="button" data-action="tieba-qr">贴吧扫码登录 / 换号</button>
              </div>
            </div>
            ${[["enabled", "定时逛贴吧"], ["ENABLE_ROAM", "跨吧漫游"], ["ENABLE_SIGN", "自动签到"], ["ENABLE_LIKE", "自动点赞"],
              ["ENABLE_REPLY", "自动回复"], ["share_enabled", "私聊推荐帖子"]].map(([key, label]) =>
              `<div class="s-row"><div class="s-meta"><div class="s-label">${esc(label)}</div></div><div class="s-ctrl">${renderToggle("tieba", key, t[key])}</div></div>`).join("")}
            <div class="s-row is-stack">
              <div class="s-meta"><div class="s-label">常驻贴吧名单</div><div class="s-hint">每日签到与定时逛吧的目标范围。</div></div>
              ${renderChipEditor("tieba", "BARS", t.BARS, "输入吧名，回车添加", false)}
            </div>
            <div class="s-row is-stack">
              <div class="s-meta"><div class="s-label">只逛不发名单</div><div class="s-hint">优先于常驻与漫游。仅匿名读帖、记见闻，不签到、不点赞、不回帖、不发帖，可按开关私聊推荐。</div></div>
              ${renderChipEditor("tieba", "READ_ONLY_BARS", t.READ_ONLY_BARS, "输入只读吧名，回车添加", false)}
            </div>
            <div class="s-row is-stack">
              <div class="s-meta"><div class="s-label">跨吧漫游上限</div><div class="s-hint">点赞和回复还需开启对应总开关。每吧每天最多回帖三次。</div></div>
              <div class="inline-params">
                <label class="param-pair">活跃吧<input class="field-input" type="number" min="0" data-bind-int="tieba.ROAM_MAX_ACTIVE_BARS" value="${esc(t.ROAM_MAX_ACTIVE_BARS)}" /></label>
                <label class="param-pair">日回帖<input class="field-input" type="number" min="0" max="12" data-bind-int="tieba.ROAM_DAILY_REPLY_LIMIT" value="${esc(t.ROAM_DAILY_REPLY_LIMIT)}" /></label>
                <label class="param-pair">日点赞<input class="field-input" type="number" min="0" max="15" data-bind-int="tieba.ROAM_DAILY_LIKE_LIMIT" value="${esc(t.ROAM_DAILY_LIKE_LIMIT)}" /></label>
              </div>
              <div class="s-label">禁入贴吧</div>
              ${renderChipEditor("tieba", "ROAM_BLOCKED_BARS", t.ROAM_BLOCKED_BARS, "输入禁入吧名后回车", false)}
            </div>

          </div>
        </section>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title">频率限制与安全保护</h4>
            <p class="set-group-desc">限制单轮与单日互动频次，防止挖坟或触发平台风控。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row is-stack">
              <div class="s-meta"><div class="s-label">浏览与回帖上限</div></div>
              <div class="inline-params">
                <label class="param-pair">日回帖上限<input class="field-input" type="number" min="0" max="500" data-bind-int="tieba.DAILY_REPLY_LIMIT" value="${esc(t.DAILY_REPLY_LIMIT)}" /></label>
                <label class="param-pair">单轮回帖<input class="field-input" type="number" min="0" max="100" data-bind-int="tieba.ROUND_REPLY_LIMIT" value="${esc(t.ROUND_REPLY_LIMIT)}" /></label>
                <label class="param-pair">每轮读帖<input class="field-input" type="number" min="1" max="100" data-bind-int="tieba.THREADS_PER_ROUND" value="${esc(t.THREADS_PER_ROUND)}" /></label>
                <label class="param-pair">单帖日上限<input class="field-input" type="number" min="0" max="50" data-bind-int="tieba.PER_THREAD_DAILY_LIMIT" value="${esc(t.PER_THREAD_DAILY_LIMIT)}" /></label>
                <label class="param-pair">单人日上限<input class="field-input" type="number" min="0" max="50" data-bind-int="tieba.PER_USER_DAILY_LIMIT" value="${esc(t.PER_USER_DAILY_LIMIT)}" /></label>
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">防挖坟硬锁天数 &amp; 公开检查可见性延迟</div>
                <div class="s-hint">最后回复超过 N 天的老帖只看不回；发帖后隔指定秒数无痕检查可见性。</div>
              </div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">老帖硬锁（天）<input class="field-input" type="number" min="0" max="3650" data-bind-int="tieba.MAX_THREAD_IDLE_DAYS" value="${esc(t.MAX_THREAD_IDLE_DAYS)}" /></label>
                <label class="param-pair">检查可见性延迟（秒）<input class="field-input" type="number" min="30" max="3600" data-bind-int="tieba.VERIFY_DELAY_SECONDS" value="${esc(t.VERIFY_DELAY_SECONDS)}" /></label>
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">允许主动发新主题帖</div>
                <div class="s-hint">关闭后仅回帖不主动开新帖（日新帖上限自动置灰）。</div>
              </div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">日新帖上限<input class="field-input" type="number" min="0" max="50" data-bind-int="tieba.DAILY_NEW_THREAD_LIMIT" value="${esc(t.DAILY_NEW_THREAD_LIMIT)}" /></label>
                ${renderToggle("tieba", "ENABLE_NEW_THREAD", t.ENABLE_NEW_THREAD)}
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">逛到神帖主动推给主人每日上限</div>
                <div class="s-hint">设为 0 关闭贴吧私聊推帖。</div>
              </div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">日上限（帖）<input class="field-input" type="number" min="0" max="20" data-bind-int="tieba.RECOMMEND_OWNER_DAILY_LIMIT" value="${esc(t.RECOMMEND_OWNER_DAILY_LIMIT)}" /></label>
              </div>
            </div>

            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">主人贴吧账号</div>
                <div class="s-hint">用于识别主人在楼中楼的回复，保存后隐藏账号。</div>
              </div>
              <div class="s-ctrl inline-params">
                <input class="field-input w-id mono" type="text" data-bind="tieba.OWNER_TIEBA_UID" value="${esc(t.OWNER_TIEBA_UID)}" placeholder="贴吧 UID" />
              </div>
            </div>
          </div>
          <p class="set-foot-note">工作台不会显示配置文件中的隐私词。</p>
        </section>

        <section class="set-group">
          <div class="s-row is-stack set-row-last">
            <details class="secret-fold" ${state.tiebaBdussDraft ? "open" : ""}>
              <summary>
                <span>其他登录方式（手动填写凭据）</span>
                <span class="pill pill-xs pill-muted">${t.has_bduss ? "已保存登录信息" : "未配置"}</span>
              </summary>
              <div class="secret-fold-body">
                <div class="chip-input-row">
                  <input id="inpTiebaBduss" class="field-input w-lg mono" type="password" autocomplete="new-password" placeholder="新凭据，留空不修改" />
                </div>
                <span class="s-hint">此处不显示已保存的登录凭据。日常使用建议选择上方「贴吧扫码登录」。</span>
              </div>
            </details>
          </div>
        </section>
      `;
    } else if (state.settingsGroup === "sharing") {
      const { douyin_surf: d, xhs_surf: x, hot_topics: h, share_gate: g } = state.configDraft;
      const toggle = (group, key, label, value) => `
        <div class="s-row">
          <div class="s-meta"><div class="s-label">${esc(label)}</div></div>
          <div class="s-ctrl">${renderToggle(group, key, value)}</div>
        </div>
      `;
      pane.innerHTML = `
        <div class="sg-head">
          <h3 class="sg-title">06 · 抖音、小红书、热榜与私聊分享</h3>
          <p class="sg-desc">投递前请在 AstrBot 插件设置中填写主人私聊会话。</p>
        </div>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title"><i class="set-group-dot is-douyin" aria-hidden="true"></i>抖音冲浪</h4>
            <p class="set-group-desc">独立控制抖音浏览频次与短片私聊推荐开关。</p>
          </div>
          <div class="set-group-body">
            ${toggle("douyin_surf", "enabled", "定时浏览抖音", d.enabled)}
            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">浏览频率</div>
                <div class="s-hint">需要单独完成抖音登录。每天最多 6 轮，每轮最多 8 条。实际轮数取决于清醒时段和间隔。</div>
              </div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">每天（轮）<input class="field-input" type="number" min="1" max="6" data-bind-int="douyin_surf.rounds_per_day" value="${num(d.rounds_per_day, 2)}" /></label>
                <label class="param-pair">每轮（条）<input class="field-input" type="number" min="1" max="8" data-bind-int="douyin_surf.per_round_limit" value="${num(d.per_round_limit, 3)}" /></label>
                <label class="param-pair">最小间隔（分）<input class="field-input" type="number" min="30" max="720" data-bind-int="douyin_surf.min_gap_minutes" value="${num(d.min_gap_minutes, 150)}" /></label>
              </div>
            </div>
            ${toggle("douyin_surf", "share_enabled", "私聊推荐短片", d.share_enabled)}
          </div>
        </section>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title">小红书冲浪</h4>
            <p class="set-group-desc">默认关闭。登录后只读首页和可选搜索。每天最多私聊分享 1 篇，同样受全局配额、55 分钟间隔和免打扰限制。</p>
          </div>
          <div class="set-group-body">
            ${toggle("xhs_surf", "xhs_surf_enabled", "定时读笔记并私聊分享精选", x.xhs_surf_enabled)}
            <div class="s-row">
              <div class="s-meta"><div class="s-label">频率与分享门槛</div></div>
              <div class="s-ctrl inline-params">
                <label class="param-pair">每天（轮）<input class="field-input" type="number" min="1" max="6" data-bind-int="xhs_surf.xhs_surf_daily_rounds" value="${num(x.xhs_surf_daily_rounds, 3)}" /></label>
                <label class="param-pair">间隔（分）<input class="field-input" type="number" min="30" max="720" data-bind-int="xhs_surf.xhs_surf_min_gap_minutes" value="${num(x.xhs_surf_min_gap_minutes, 240)}" /></label>
                <label class="param-pair">每轮（篇）<input class="field-input" type="number" min="1" max="2" data-bind-int="xhs_surf.xhs_surf_max_notes_per_round" value="${num(x.xhs_surf_max_notes_per_round, 2)}" /></label>
                <label class="param-pair">分享最低分<input class="field-input" type="number" min="0" max="10" step="0.1" data-bind-float="xhs_surf.xhs_surf_share_min_score" value="${num(x.xhs_surf_share_min_score, 7.8)}" /></label>
              </div>
            </div>
            <div class="s-row">
              <div class="s-meta"><div class="s-label">可选关键词</div><div class="s-hint">用逗号或换行分隔，每轮顺序取一个。留空只看首页推荐。</div></div>
              <textarea class="field-input w-lg" aria-label="小红书可选关键词" rows="2" maxlength="1000" data-bind="xhs_surf.xhs_surf_keywords">${esc(x.xhs_surf_keywords)}</textarea>
            </div>
          </div>
        </section>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title"><i class="set-group-dot is-brief" aria-hidden="true"></i>热榜与简报</h4>
            <p class="set-group-desc">定时整理多源热榜与 RSS 订阅，并按需主动推送精选。</p>
          </div>
          <div class="set-group-body">
            ${toggle("hot_topics", "enabled", "定时整理热榜和订阅", h.enabled)}
            ${toggle("hot_topics", "share_enabled", "私聊分享精选话题", h.share_enabled)}
          </div>
        </section>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title">全局分享闸门</h4>
            <p class="set-group-desc">对全部来源的主动私聊分享进行统一配额与投递方式约束。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row">
              <div class="s-meta">
                <div class="s-label">每日分享总上限</div>
                <div class="s-hint">填 0 暂停所有主动分享，仍可手动查看简报和历史记录。</div>
              </div>
              <div class="s-ctrl">
                <input class="field-input w-sm" type="number" min="0" max="100" data-bind-int="share_gate.daily_limit" value="${num(g.daily_limit, 4)}" />
              </div>
            </div>
            <label class="s-row">
              <span class="s-meta"><span class="s-label">投递会话</span></span>
              <span class="s-ctrl">
                <select class="field-select w-md" data-bind="share_gate.route_mode">
                  <option value="active_recent" ${g.route_mode !== "qq_only" ? "selected" : ""}>最近活跃的私聊</option>
                  <option value="qq_only" ${g.route_mode === "qq_only" ? "selected" : ""}>仅 QQ 私聊</option>
                </select>
              </span>
            </label>
            ${toggle("share_gate", "qq_video_card", "QQ 视频优先发卡片，不支持时发链接", g.qq_video_card)}
          </div>
        </section>
      `;
    } else {
      const disabled = new Set(m.disabled_platforms || []);
      pane.innerHTML = `
        <div class="sg-head">
          <h3 class="sg-title">05 · 链接解析与群聊范围</h3>
          <p class="sg-desc">默认自动解析所有已支持平台。只有在其他插件重复回复时，才需要勾选要避让的平台。</p>
        </div>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title"><i class="set-group-dot is-media" aria-hidden="true"></i>平台自动解析避让</h4>
            <p class="set-group-desc">勾选后的平台不再触发自动解析，避免与其他同类插件重复响应。</p>
          </div>
          <div class="set-group-body">
            <div class="s-row is-stack">
              <div class="s-label">不自动解析以下平台</div>
              <div class="toggle-grid">
                ${Object.entries(PLATFORM_ITEMS).map(([key, label]) => `<label class="toggle-cell">
                  <span>${esc(label)}</span><input type="checkbox" data-platform="${esc(key)}" ${disabled.has(key) ? "checked" : ""} /></label>`).join("")}
              </div>
            </div>
          </div>
        </section>

        <section class="set-group">
          <div class="set-group-head">
            <h4 class="set-group-title">群聊访问范围</h4>
            <p class="set-group-desc">按黑名单或白名单限制自动解析的生效群聊，私聊不受此项影响。</p>
          </div>
          <div class="set-group-body">
            <label class="s-row">
              <span class="s-meta"><span class="s-label">群聊模式</span></span>
              <span class="s-ctrl">
                <select class="field-select w-md" data-bind="media.access_mode">
                  <option value="blacklist" ${m.access_mode === "blacklist" ? "selected" : ""}>排除列表中的群</option>
                  <option value="whitelist" ${m.access_mode === "whitelist" ? "selected" : ""}>只允许列表中的群</option>
                </select>
              </span>
            </label>
            <div class="s-row is-stack">
              <div class="s-meta"><div class="s-label">群聊列表</div><div class="s-hint">留空时不限制群聊。已保存的群号会隐藏，私聊不受此项影响。</div></div>
              ${renderChipEditor("media", "group_list", m.group_list, "群号或群聊会话", false)}
            </div>
          </div>
        </section>
      `;
    }

    if ($("inpTiebaBduss")) $("inpTiebaBduss").value = state.tiebaBdussDraft;
    $("settingsPane").querySelectorAll("select").forEach(updateSelectTitle);
    syncSettingsControls();
  }

  function updateSelectTitle(select) {
    select.title = select.selectedOptions[0]?.textContent || "";
  }

  function syncSettingsControls() {
    const pane = $("settingsPane");
    if (!pane) return;
    const { media, surf, tieba } = state.configDraft;
    const disabled = {
      "surf.frame_limit": surf.strategy === "subtitle_only",
      "surf.companion_quiet": surf.schedule_mode === "companion",
      "surf.like_min_score": !surf.like_enabled,
      "surf.like_daily_limit": !surf.like_enabled,
      "surf.favorite_min_score": !surf.favorite_enabled,
      "surf.favorite_daily_limit": !surf.favorite_enabled,
      "surf.favorite_folder_id": !surf.favorite_enabled,
      "surf.follow_min_score": !surf.follow_enabled,
      "surf.follow_daily_limit": !surf.follow_enabled,
      "surf.comment_min_score": !surf.comment_enabled,
      "surf.comment_daily_limit": !surf.comment_enabled,
      "surf.verify_enabled": !surf.comment_enabled,
      "surf.reply_interval_minutes": !surf.reply_enabled,
      "surf.reply_daily_limit": !surf.reply_enabled,
      "surf.dynamic_start": !surf.dynamic_enabled,
      "surf.dynamic_end": !surf.dynamic_enabled,
      "surf.dynamic_daily_limit": !surf.dynamic_enabled,
      "surf.pm_interval_minutes": !surf.pm_enabled,
      "surf.pm_peer_daily_limit": !surf.pm_enabled,
      "surf.pm_daily_limit": !surf.pm_enabled,
      "surf.pm_block_links": !surf.pm_enabled,
      "surf.share_min_score": !surf.share_enabled,
      "surf.share_daily_limit": !surf.share_enabled,
      "tieba.DAILY_NEW_THREAD_LIMIT": !tieba.ENABLE_NEW_THREAD,

    };

    pane.querySelectorAll("[data-bind], [data-bind-int], [data-bind-float], [data-bind-bool]").forEach((el) => {
      const key = el.dataset.bind || el.dataset.bindInt || el.dataset.bindFloat || el.dataset.bindBool;
      if (Object.prototype.hasOwnProperty.call(disabled, key)) {
        el.disabled = Boolean(disabled[key]);
      }
    });
  }

  function openSettingsDrawer(group) {
    if (group) state.settingsGroup = group;
    state.settingsOpen = true;
    $("settingsBackdrop").hidden = false;
    renderTopbar();
    computeDirty();
    if (state.configLoaded) {
      renderSettingsPane();
    } else if (!state.configLoading) {
      renderSettingsPane();
      state.configLoading = loadAllConfigs()
        .catch(showLoadError)
        .finally(() => {
          state.configLoading = null;
        });
    }
  }

  function closeSettingsDrawer() {
    state.settingsOpen = false;
    $("settingsBackdrop").hidden = true;
    renderTopbar();
  }

  /* ───────────────────── Data Loading & 4s Running-State Polling ───────────────────── */

  let polling = false;
  function refreshRunningPoll() {
    if (polling) return;
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
    const biliBusy = Boolean(state.overview?.surf?.running || state.overview?.surf?.queued);
    const tiebaBusy = Boolean(getTiebaData().round_running);
    if (!biliBusy && !tiebaBusy) return;

    state.pollTimer = setTimeout(async () => {
      if (document.hidden) return refreshRunningPoll();
      polling = true;
      try {
        await loadOverview();
        if (state.stage === "bili" && !state.overview?.surf?.running && !state.overview?.surf?.queued) {
          await loadBiliTab();
        }
        if (state.stage === "tieba") {
          await loadTiebaOverview();
          if (!getTiebaData().round_running) await loadTiebaTab();
        }
      } catch (err) {
        showLoadError(err);
      } finally {
        polling = false;
        refreshRunningPoll();
      }
    }, 4000);
  }

  function showLoadError(err) {
    showToast("加载数据失败：" + (err?.message || "请稍后重试"));
  }

  async function loadOverview() {
    const ov = await apiGet("overview");
    state.overview = ov;
    if (ov?.providers) state.providers = ov.providers;
    if (ov?.tieba && typeof ov.tieba === "object") {
      state.tiebaAvailable = ov.tieba.available !== false;
      if (ov.tieba.auth_status) state.tiebaOverview = { ...state.tiebaOverview, ...ov.tieba,
        followed_bars: ov.tieba.followed_bars || state.tiebaOverview?.followed_bars || [] };
    }
    renderTopbar();
    if (state.stage === "overview") renderOverviewStage();
    if (state.stage === "bili") {
      renderBiliBreaker();
      renderBiliDiagnostics();
    }
    if (state.stage === "media") renderMediaStage();
    refreshRunningPoll();
  }

  function currentWatchFilterKey() {
    return JSON.stringify([state.watchQuery, state.watchEvidence, state.watchMinScore, state.watchAction]);
  }

  async function loadWatches(more = false) {
    const filterKey = currentWatchFilterKey();
    if (more && (!state.watchHasMore || state.watchLoading || state.watchFilterKey !== filterKey)) return;
    const ticket = ++state.watchRequest;
    state.watchLoading = true;
    renderWatchPager();
    try {
      const offset = more ? state.watchOffset : 0;
      const data = await apiGet("surf/watches", {
        q: state.watchQuery,
        evidence: state.watchEvidence,
        min_score: state.watchMinScore,
        action: state.watchAction,
        limit: 40,
        offset,
      });
      if (ticket !== state.watchRequest || filterKey !== currentWatchFilterKey()) return;
      const rows = data.items || [];
      state.watchOffset = offset + rows.length;
      state.watchHasMore = Boolean(data.has_more);
      state.watchFilterKey = filterKey;
      const known = new Set(more ? state.watches.map(watchKey) : []);
      const fresh = rows.filter((r) => !known.has(watchKey(r)));
      state.watches = more ? [...state.watches, ...fresh] : fresh;
      renderBiliSubnav();
      renderWatches(fresh, more);
      if (state.stage === "overview") renderOverviewRecent();
    } finally {
      if (ticket === state.watchRequest) {
        state.watchLoading = false;
        renderWatchPager();
      }
    }
  }

  async function loadWatchlist() {
    const data = await apiGet("surf/watchlist");
    state.watchlist = data.items || [];
    renderBiliSubnav();
    renderWatchlist();
  }

  async function loadDynamics() {
    try {
      const data = await apiGet("surf/dynamics", { limit: 40, offset: 0 });
      state.dynamics = data || { items: [], summary: {} };
    } catch {
      state.dynamics = { items: [], summary: {} };
    }
    renderBiliSubnav();
    renderDynamics();
  }

  async function loadVerifyPm() {
    const data = await apiGet("surf/verify_pm");
    state.verifyPm = data || { verifications: [], pms: [], summary: {} };
    renderBiliSubnav();
    renderVerifyAndPm();
  }

  function loadBiliTab() {
    if (state.biliTab === "watchlist") return loadWatchlist();
    if (state.biliTab === "dynamics") return loadDynamics();
    if (state.biliTab === "verify") return loadVerifyPm();
    return loadWatches(false);
  }

  // Tieba loaders
  async function loadTiebaOverview() {
    try {
      const data = await apiGet("tieba/overview");
      state.tiebaOverview = data;
      state.tiebaAvailable = true;
      state.tiebaUnavailableReason = "";
    } catch (err) {
      state.tiebaAvailable = false;
      state.tiebaUnavailableReason = err?.message || "贴吧冲浪接口暂不可用";
    }
    renderTopbar();
    if (state.stage === "tieba") renderTiebaHeader();
    if (state.stage === "overview") renderOverviewStage();
    refreshRunningPoll();
  }

  function groupActionsIntoThreads(actions) {
    const map = new Map();
    actions.forEach((a) => {
      const tid = String(a.tid || `row-${a.row_id}`);
      if (!map.has(tid)) {
        map.set(tid, {
          tid: a.tid || "",
          thread_key: tid,
          bar: a.bar || "",
          title: a.title || "",
          is_own_thread: a.kind === "new_thread",
          recommended_owner: Boolean(a.recommended_owner),
          latest_ts: num(a.ts),
          latest_day: a.day || "",
          digest_text: "",
          floor_count: 0,
          abnormal_count: 0,
          has_drawn: false,
          entries: [],
        });
      }
      const group = map.get(tid);
      group.entries.push(a);
      group.floor_count += 1;
      if (a.kind === "new_thread") group.is_own_thread = true;
      if (a.recommended_owner) group.recommended_owner = true;
      if (isAbnormalTieba(a)) group.abnormal_count += 1;
      if (a.drawn_id || a.drawn_url) group.has_drawn = true;
      if (num(a.ts) > group.latest_ts) {
        group.latest_ts = num(a.ts);
        group.latest_day = a.day || group.latest_day;
      }
    });
    const list = [...map.values()];
    list.forEach((g) => g.entries.sort((x, y) => num(x.ts) - num(y.ts)));
    return list.sort((a, b) => b.latest_ts - a.latest_ts);
  }

  async function loadTiebaThreads(more = false) {
    if (more && (!state.hasMoreTiebaThreads || state.tiebaThreadsLoading)) return;
    const ticket = ++state.tiebaThreadsRequest;
    state.tiebaThreadsLoading = true;
    const offset = more ? state.tiebaThreadsOffset : 0;
    const since = new Date();
    const days = Number(state.tiebaDayFilter || 0);
    since.setDate(since.getDate() - Math.max(0, days - 1));
    try {
      let data;
      try {
        data = await apiGet("tieba/threads", {
          limit: 30, offset, q: state.tiebaSearch, bar: state.tiebaBarFilter,
          status: state.tiebaFilter, day: days ? localDayKey(since) : "",
        });
      } catch {
        // Graceful fallback to flat actions grouped client-side
        const fallback = await apiGet("tieba/feeds", { which: "actions", limit: 80, offset });
        const grouped = groupActionsIntoThreads(fallback.actions || []);
        data = { items: grouped, has_more: (fallback.actions || []).length === 80 };
      }
      if (ticket !== state.tiebaThreadsRequest) return;
      const rows = data.items || [];
      state.tiebaThreadsOffset = offset + rows.length;
      state.hasMoreTiebaThreads = Boolean(data.has_more);
      const known = new Set(more ? state.tiebaThreads.map((t) => t.thread_key || t.tid) : []);
      const fresh = rows.filter((t) => !known.has(t.thread_key || t.tid));
      state.tiebaThreads = more ? [...state.tiebaThreads, ...fresh] : fresh;
    } finally {
      if (ticket === state.tiebaThreadsRequest) {
        state.tiebaThreadsLoading = false;
        renderTiebaSubnav();
        if (state.stage === "tieba" && state.tiebaTab === "threads") renderTiebaThreadsPane();
        if (state.stage === "overview") renderOverviewRecent();
      }
    }
  }

  async function loadTiebaActions(more = false) {
    if (more && (!state.tiebaActionsHasMore || state.tiebaActionsLoading)) return;
    state.tiebaActionsLoading = true;
    const offset = more ? state.tiebaActionsOffset : 0;
    try {
      let data;
      try {
        data = await apiGet("tieba/actions", { limit: 50, offset });
      } catch {
        const fb = await apiGet("tieba/feeds", { which: "actions", limit: 50, offset });
        data = { items: fb.actions || [], has_more: (fb.actions || []).length === 50 };
      }
      const rows = data.items || data.actions || [];
      state.tiebaActionsOffset = offset + rows.length;
      state.tiebaActionsHasMore = Boolean(data.has_more ?? rows.length === 50);
      const known = new Set(more ? state.tiebaActions.map((r) => r.row_id) : []);
      const fresh = rows.filter((r) => !known.has(r.row_id));
      state.tiebaActions = more ? [...state.tiebaActions, ...fresh] : fresh;
    } finally {
      state.tiebaActionsLoading = false;
      renderTiebaSubnav();
      if (state.stage === "tieba" && state.tiebaTab === "threads") renderTiebaThreadsPane();
    }
  }

  async function loadTiebaDigests(more = false) {
    if (more && (!state.tiebaDigestsHasMore || state.tiebaDigestsLoading)) return;
    state.tiebaDigestsLoading = true;
    const offset = more ? state.tiebaDigestsOffset : 0;
    try {
      const data = await apiGet("tieba/feeds", { which: "digests", limit: 50, offset });
      const rows = data.digests || [];
      state.tiebaDigestsOffset = offset + rows.length;
      state.tiebaDigestsHasMore = rows.length === 50;
      const known = new Set(more ? state.tiebaDigests.map((r) => r.row_id) : []);
      const fresh = rows.filter((r) => !known.has(r.row_id));
      state.tiebaDigests = more ? [...state.tiebaDigests, ...fresh] : fresh;
    } finally {
      state.tiebaDigestsLoading = false;
      renderTiebaSubnav();
      if (state.stage === "tieba" && state.tiebaTab === "digests") renderTiebaDigestsPane();
    }
  }

  async function loadTiebaGalleryAndPeers() {
    try {
      const [gRes, pRes] = await Promise.all([
        apiGet("tieba/gallery", { limit: 60 }),
        apiGet("tieba/peers", { limit: 200 }),
      ]);
      if (!Array.isArray(gRes?.items) || !Array.isArray(pRes?.items)) throw new Error("加载失败");
      state.tiebaGallery = gRes.items;
      state.tiebaGalleryQuota = gRes.quota || {};
      state.tiebaPeers = pRes.items;
      state.tiebaGalleryStatus = "ready";
    } catch {
      state.tiebaGalleryStatus = "error";
    }
    renderTiebaSubnav();
    if (state.stage === "tieba" && state.tiebaTab === "gallery") renderTiebaGalleryAndPeers();
  }

  function roamRow(row) {
    const status = { candidate: "候选", lurk: "潜水", mingle: "可回帖", cooldown: "冷却", blocked: "已拉黑" };
    const sources = { park: "分类", mention: "读帖", hot: "热议", seed: "兴趣保底" };
    const blocked = row.state === "blocked";
    const fname = String(row.bar_name || "").trim();
    const barUrl = fname ? "https://tieba.baidu.com/f?kw=" + encodeURIComponent(fname).replace(/'/g, "%27") : "";
    const label = esc(normalizeBarName(fname));
    // Dashboard frames do not allow popups. Keep the standalone link usable.
    const barLink = !barUrl ? label : typeof window !== "undefined" && window.parent !== window
      ? `${label}${copyLinkButton(barUrl)}<span class="s-hint">复制后在浏览器打开</span>`
      : `<a href="${esc(barUrl)}" target="_blank" rel="noopener noreferrer">${label} ↗</a>${copyLinkButton(barUrl)}`;
    const until = num(row.next_allowed_at) > 0 ? " · 至 " + new Date(row.next_allowed_at * 1000).toLocaleString() : "";
    const button = (action, label) => `<button type="button" class="btn btn-ghost btn-sm" data-roam="${action}" data-bar="${esc(row.bar_name)}">${label}</button>`;
    return `<div class="s-row">
      <div class="s-meta">
        <div class="s-label">${barLink} · ${esc(status[row.state] || "未知")} · ${esc(sources[row.source] || "其他")}</div>
        <div class="s-hint">观察 ${num(row.seen_count)} · 点赞 ${num(row.like_count)} · 回帖 ${num(row.reply_count)} · 删帖 ${num(row.delete_count)} ${esc(row.reason)}${esc(until)}</div>
      </div>
      <div class="s-ctrl inline-params">
        ${!blocked && row.state !== "cooldown" ? button("promote", "升为常驻") : ""}
        ${row.configured ? "由配置禁入" : blocked ? button("unblock", "取消拉黑") : button("block", "拉黑")}
      </div></div>`;
  }

  async function loadRoamBars() {
    const panel = $("roamBars");
    try {
      const { bars } = await apiGet("tieba/roam");
      panel.innerHTML = bars.map(roamRow).join("") || '<p class="card-sub">暂无漫游记录</p>';
    } catch {
      panel.textContent = "漫游记录暂不可用";
    }
  }

  async function loadTiebaBarRules() {
    void loadRoamBars();
    const res = await apiGet("tieba/bar_rules");
    const list = Array.isArray(res?.bars) ? res.bars : [];
    state.tiebaBarRules = list;
    list.forEach((r) => {
      if (!Object.prototype.hasOwnProperty.call(state.tiebaBarRuleDrafts, r.bar)) {
        state.tiebaBarRuleDrafts[r.bar] = String(r.custom_rules ?? "");
      }
    });
    state.tiebaQuickBarsDraft = list.map((row) => row.bar);
    renderTiebaSubnav();
    if (state.stage === "tieba" && state.tiebaTab === "bars") renderTiebaBarsAndRules();
  }

  function loadTiebaTab() {
    if (state.tiebaTab === "digests") return loadTiebaDigests(false);
    if (state.tiebaTab === "gallery") return loadTiebaGalleryAndPeers();
    if (state.tiebaTab === "bars") return loadTiebaBarRules();
    return state.tiebaViewMode === "threads" ? loadTiebaThreads(false) : loadTiebaActions(false);
  }

  function storageSize(value) {
    let n = Math.max(0, num(value)), i = 0;
    const units = ["B", "KB", "MB", "GB", "TB"];
    while (n >= 1024 && i < units.length - 1) {
      n /= 1024;
      i++;
    }
    return `${Number(n.toFixed(1))} ${units[i]}`;
  }

  function renderDoctor(data) {
    const rows = Array.isArray(data?.checks) ? data.checks : [];
    const card = $("mediaDoctor");
    const summaryEl = $("doctorSummary");
    const checksEl = $("doctorChecks");

    const rankOf = (st) => (st === "error" ? 0 : st === "warn" ? 1 : st === "ok" ? 3 : 2);
    const sorted = rows
      .map((item, idx) => ({ item, idx }))
      .sort((a, b) => rankOf(a.item?.status) - rankOf(b.item?.status) || a.idx - b.idx)
      .map((entry) => entry.item);

    const errorCount = sorted.filter((i) => i?.status === "error").length;
    const warnCount = sorted.filter((i) => i?.status === "warn").length;
    const okCount = sorted.filter((i) => i?.status === "ok").length;
    const infoCount = sorted.length - errorCount - warnCount - okCount;
    const alertCount = errorCount + warnCount;

    if (card) {
      card.classList.toggle("doc-has-error", errorCount > 0);
      card.classList.toggle("doc-has-warn", errorCount === 0 && warnCount > 0);
    }

    if (!sorted.length) {
      summaryEl.innerHTML = `<span class="doc-sum-muted">自检暂不可用</span>`;
      checksEl.innerHTML = `<div class="empty-state is-compact">未能读取自检结果，请刷新诊断。</div>`;
      return;
    }

    const alertCls = errorCount > 0 ? "doc-sum-danger" : alertCount > 0 ? "doc-sum-warn" : "doc-sum-muted";
    summaryEl.innerHTML = `
      <span class="doc-sum-ok">${okCount} 项正常</span>
      <span>·</span>
      <span class="${alertCls}">${alertCount} 项需留意</span>
      ${infoCount > 0 ? `<span>·</span><span class="doc-sum-info">${infoCount} 项说明</span>` : ""}
    `;

    const statusIcon = (st) => {
      if (st === "error") {
        return `<svg class="doc-item-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><line x1="15" y1="9" x2="9" y2="15"></line><line x1="9" y1="9" x2="15" y2="15"></line></svg>`;
      }
      if (st === "warn") {
        return `<svg class="doc-item-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>`;
      }
      if (st === "ok") {
        return `<svg class="doc-item-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><path d="m9 12 2 2 4-4"></path></svg>`;
      }
      return `<svg class="doc-item-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="16" x2="12" y2="12"></line><line x1="12" y1="8" x2="12.01" y2="8"></line></svg>`;
    };

    const renderItem = (item) => {
      const st = item?.status === "error" || item?.status === "warn" || item?.status === "ok" ? item.status : "info";
      const badge = st === "error"
        ? `<span class="pill pill-xs pill-danger">异常</span>`
        : st === "warn"
          ? `<span class="pill pill-xs pill-warn">需留意</span>`
          : "";
      return `
        <div class="doc-item is-${st}">
          ${statusIcon(st)}
          <div class="doc-item-body">
            <div class="doc-item-head">
              <span class="doc-item-name">${esc(item?.name || "检查项")}</span>
              ${badge}
            </div>
            <span class="doc-item-detail">${esc(item?.detail || "")}</span>
          </div>
        </div>
      `;
    };

    const alertRows = sorted.filter((i) => i?.status === "error" || i?.status === "warn");
    const normalRows = sorted.filter((i) => i?.status !== "error" && i?.status !== "warn");

    const parts = [];
    if (alertRows.length) {
      parts.push(`
        <div>
          <div class="doc-group-label">需留意项（已按严重度置顶）</div>
          <div class="doc-alerts">${alertRows.map(renderItem).join("")}</div>
        </div>
      `);
    }
    if (normalRows.length) {
      parts.push(`
        <div>
          ${alertRows.length ? `<div class="doc-group-label">正常与说明项（${normalRows.length}）</div>` : ""}
          <div class="doc-healthy-grid">${normalRows.map(renderItem).join("")}</div>
        </div>
      `);
    }
    checksEl.innerHTML = parts.join("");
  }

  function renderStorage(data) {
    state.storage = data;
    const available = Boolean(data && data.available !== false && data.total_bytes != null);
    const canClean = available && data.can_clean !== false;
    const totalBytes = available ? Math.max(0, num(data.total_bytes)) : 0;

    const totalEl = $("storageTotal");
    totalEl.className = "pill pill-xs tnum " + (
      !available || !canClean ? "pill-muted" : totalBytes > 0 ? "pill-warn" : "pill-ok"
    );
    totalEl.textContent = !available
      ? "统计暂不可用"
      : !canClean
        ? "当前宿主仅统计 · " + storageSize(totalBytes)
        : totalBytes > 0
          ? "可释放 " + storageSize(totalBytes)
          : "已清空 · 0 B";

    const buckets = Array.isArray(data?.buckets) ? data.buckets : [];
    const bucketsEl = $("storageBuckets");
    if (!buckets.length) {
      bucketsEl.innerHTML = "";
      bucketsEl.hidden = true;
    } else {
      const bucketSum = buckets.reduce((sum, row) => sum + Math.max(0, num(row?.bytes)), 0);
      const denom = bucketSum > 0 ? bucketSum : totalBytes;
      const barSegs = denom > 0
        ? buckets
            .map((row, idx) => {
              const bytes = Math.max(0, num(row?.bytes));
              if (bytes <= 0) return "";
              const pct = (bytes / denom) * 100;
              const pctText = pct < 1 ? "<1%" : `${Math.round(pct)}%`;
              return `<div class="stg-bar-seg stg-seg-${idx % 5}" role="progressbar" aria-label="${esc(row?.name || "临时分桶")}占比" aria-valuenow="${Math.round(pct)}" aria-valuemin="0" aria-valuemax="100" style="width:${pct.toFixed(2)}%" title="${esc(row?.name || "其他")} · ${esc(storageSize(bytes))} (${pctText})"></div>`;
            })
            .join("")
        : "";

      const legendHtml = buckets
        .map((row, idx) => {
          const bytes = Math.max(0, num(row?.bytes));
          const pct = denom > 0 && bytes > 0 ? (bytes / denom) * 100 : 0;
          const pctLabel = pct > 0 ? (pct < 1 ? " (<1%)" : ` (${Math.round(pct)}%)`) : "";
          const countLabel = row?.count == null ? "" : ` · ${num(row.count)} 个`;
          return `
            <div class="stg-legend-item ${bytes <= 0 ? "is-zero" : ""}">
              <span class="stg-legend-left">
                <i class="stg-dot stg-seg-${idx % 5}" aria-hidden="true"></i>
                <span class="stg-b-name" title="${esc(row?.name || "")}">${esc(row?.name || "其他临时文件")}</span>
              </span>
              <span class="stg-b-val tnum">${esc(storageSize(bytes))}${pctLabel}${countLabel}</span>
            </div>
          `;
        })
        .join("");

      bucketsEl.innerHTML = `
        <div class="stg-bar" ${denom <= 0 ? `role="progressbar" aria-label="临时文件占用 0 B" aria-valuenow="0" aria-valuemin="0" aria-valuemax="100"` : `aria-label="临时文件分桶体积占比"`}>
          ${barSegs}
        </div>
        <div class="stg-legend">${legendHtml}</div>
      `;
      bucketsEl.hidden = false;
    }

    $("cleanConfirm").hidden = true;
    $("btnCleanTemp").disabled = !canClean || totalBytes <= 0 || state.cleaning;
  }

  async function cleanStorage() {
    if (state.cleaning || $("cleanConfirm").hidden || !state.storage?.total_bytes || state.storage.can_clean === false) return;
    state.cleaning = true;
    $("btnConfirmClean").disabled = $("btnCancelClean").disabled = true;
    $("btnConfirmClean").textContent = "清理中…";
    ++state.mediaRequest;
    try {
      const result = await apiPost("media/storage/clean", { confirm: true });
      showToast(result.freed_bytes == null ? "已处理临时文件" : "已释放 " + storageSize(result.freed_bytes) + " 临时文件", "ok");
    } catch {
      showToast("清理结果未确认，正在重新统计", "warn");
    } finally {
      const after = await apiGet("media/storage").catch(() => null);
      state.cleaning = false;
      $("btnConfirmClean").disabled = $("btnCancelClean").disabled = false;
      $("btnConfirmClean").textContent = "确认清理";
      renderStorage(after);
    }
  }

  function renderXhsLogin(status) {
    $("btnXhsWindow").hidden = !status?.desktop_available;
    const surf = status?.surf;
    const expired = Boolean(status?.logged_in && surf?.paused);
    const verified = Boolean(status?.logged_in && !expired && surf?.verified === true);
    $("xhsLoginDot").classList.toggle("is-ok", verified);
    $("xhsLoginDot").classList.toggle("is-warn", expired);
    $("xhsLoginState").textContent = !status ? "状态未知" : !status.logged_in ? "未登录" :
      expired ? "登录失效 · 请重新扫码" : verified ? "已核验 · 登录有效" : "本机有凭据 · 未联网核验";
    const list = $("xhsSurfNotes");
    list.replaceChildren();
    const mode = !surf?.enabled ? "已关闭" : !surf.active ? "平台已禁用" : surf.paused ? "暂停 · 人工处理后重新扫码" :
      surf.cooldown_until > Date.now() / 1000 ? "冷却至 " + formatTs(surf.cooldown_until) :
      !status.logged_in ? "待扫码" : !status.playwright_ready ? "浏览器不可用" : "已开启";
    $("xhsSurfStatus").textContent = !surf ? "状态未知" : [
      mode, surf.keywords ? "首页 + 关键词" : "首页推荐", `今日 ${surf.today}/${surf.daily_rounds} 轮`,
      surf.last_at && formatTs(surf.last_at), surf.reason
    ].filter(Boolean).join(" · ");
    for (const note of surf?.recent || []) {
      const row = document.createElement("div");
      const title = document.createElement("strong");
      const summary = document.createElement("p");
      row.className = "s-row";
      title.className = "s-label";
      title.textContent = [formatTs(note.at), note.title, note.author].filter(Boolean).join(" · ");
      summary.className = "card-sub";
      summary.textContent = note.summary || "仅有标题";
      row.append(title, summary);
      list.append(row);
    }
    if (!list.childElementCount) list.textContent = surf ? "还没有读过的笔记" : "暂时无法读取见闻";
  }

  async function loadMediaStage() {
    const ticket = ++state.mediaRequest;
    const [diag, feeds, doctor, storage] = await Promise.all([
      apiGet("media/diagnostics").catch(() => null),
      apiGet("feeds").catch(() => null),
      apiGet("media/doctor").catch(() => null),
      apiGet("media/storage").catch(() => null),
    ]);
    if (ticket !== state.mediaRequest) return;
    renderDoctor(doctor);
    renderXhsLogin(doctor?.xhs);
    if (!state.cleaning) renderStorage(storage);
    state.mediaDiag = diag;
    state.feedError = !Array.isArray(feeds?.items);
    state.mediaFeeds = state.feedError ? [] : feeds.items;
    renderMediaStage();
  }

  async function loadAllConfigs() {
    const [mainCfg, tbCfg] = await Promise.all([
      apiGet("config"),
      apiGet("tieba/config").catch(() => clone(DEFAULT_TIEBA)),
    ]);
    state.personas = mainCfg.personas || [];
    if (mainCfg?.providers) state.providers = mainCfg.providers;

    state.configBaseline = {
      ...Object.fromEntries(Object.entries(EXTRA_SETTINGS).map(([key, defaults]) =>
        [key, {...defaults, ...(mainCfg?.[key] || {})}])),
      media: { ...clone(DEFAULT_MEDIA), ...(mainCfg?.media || {}) },
      surf: { ...clone(DEFAULT_SURF), ...(mainCfg?.surf || {}) },
      tieba: hydrateTiebaConfig(tbCfg),
    };
    state.configDraft = clone(state.configBaseline);
    state.tiebaBdussDraft = "";
    state.configLoaded = true;
    computeDirty();
    if (state.settingsOpen) renderSettingsPane();
  }

  async function loadActiveStage() {
    if (state.stage === "overview") {
      await Promise.all([
        loadToday(), loadRuntimePulse(), loadFavorites(),
        loadOverview().then(() => {
          if (state.overview?.tieba?.available && !state.overview.tieba.auth_status) return loadTiebaOverview();
        }),
        state.watches.length ? Promise.resolve() : loadWatches(false).catch(() => {}),
        state.tiebaThreads.length ? Promise.resolve() : loadTiebaThreads(false).catch(() => {}),
      ]);
    } else if (state.stage === "bili") {
      await Promise.all([loadOverview(), loadBiliTab()]);
    } else if (state.stage === "tieba") {
      await loadTiebaOverview();
      if (state.tiebaAvailable) await loadTiebaTab();
    } else if (state.stage === "douyin") {
      await loadDouyin();
    } else if (state.stage === "brief") {
      await loadBrief();
    } else if (state.stage === "novel") {
      await loadNovelStage();
    } else {
      await Promise.all([loadOverview(), loadMediaStage()]);
    }
  }

  /* ───────────────────── Unified Config Save ───────────────────── */

  function diffDict(base, draft) {
    const patch = {};
    Object.keys(draft).forEach((key) => {
      if (JSON.stringify(base[key]) !== JSON.stringify(draft[key])) {
        patch[key] = draft[key];
      }
    });
    return patch;
  }

  async function saveAllSettings() {
    if (state.saving || !state.dirty) return;
    const mediaPatch = diffDict(state.configBaseline.media, state.configDraft.media);
    const surfPatch = diffDict(state.configBaseline.surf, state.configDraft.surf);
    delete surfPatch.owner_umo_configured;
    delete surfPatch.owner_user_id_configured;

    const tiebaPatch = diffDict(state.configBaseline.tieba, state.configDraft.tieba);
    delete tiebaPatch.has_bduss;
    if (
      state.configDraft.tieba.schedule_mode === "fixed" &&
      !(state.configDraft.tieba.FIXED_ROUND_TIMES || []).length &&
      (Object.prototype.hasOwnProperty.call(tiebaPatch, "schedule_mode") ||
        Object.prototype.hasOwnProperty.call(tiebaPatch, "FIXED_ROUND_TIMES"))
    ) {
      showToast("贴吧固定时间点模式下请至少添加一个 HH:MM 时间点");
      return;
    }

    const newBduss = state.tiebaBdussDraft.trim();
    if (newBduss) tiebaPatch.BDUSS = newBduss;

    const mainPatch = {media: mediaPatch, surf: surfPatch};
    for (const key of Object.keys(EXTRA_SETTINGS)) {
      const patch = diffDict(state.configBaseline[key], state.configDraft[key]);
      if (Object.keys(patch).length) mainPatch[key] = patch;
    }
    const needMain = Object.values(mainPatch).some((group) => Object.keys(group).length > 0);
    const needTieba = Object.keys(tiebaPatch).length > 0;
    if (!needMain && !needTieba) {
      computeDirty();
      return;
    }

    state.saving = true;
    const btn = $("btnSaveConfig");
    btn.disabled = true;
    btn.textContent = "保存中…";
    try {
      if (needMain) await apiPost("config", mainPatch);
      if (needTieba) await apiPost("tieba/config", tiebaPatch);
      await loadAllConfigs();
      await Promise.all([loadOverview(), loadRuntimePulse().catch(() => {}), loadTiebaOverview().catch(() => {})]);
      if (state.stage === "media") await loadMediaStage();
      if (state.stage === "douyin") await loadDouyin();
      if (state.stage === "brief") await loadBrief();
      if (state.stage === "overview") await loadToday();
      if (state.stage === "novel") await loadNovelStage();
      if (state.stage === "tieba" && state.tiebaAvailable) await loadTiebaTab();
      showToast("设置已保存");
    } catch (err) {
      showToast("保存失败：" + (err?.message || "请检查参数格式"));
    } finally {
      state.saving = false;
      btn.disabled = false;
      btn.textContent = "保存设置";
    }
  }

  /* ───────────────────── Unified QR Login Modal (Bili & Tieba) ───────────────────── */

  function stopQrTimers() {
    clearTimeout(state.qr.pollTimer);
    clearInterval(state.qr.countdownTimer);
    state.qr.pollTimer = null;
    state.qr.countdownTimer = null;
  }

  function setQrStep(step) {
    [$("qrStep1"), $("qrStep2"), $("qrStep3")].forEach((el, idx) => {
      if (!el) return;
      el.className = "qr-step";
      el.removeAttribute("aria-current");
      if (idx + 1 < step || step === 3) {
        el.classList.add("is-done");
      } else if (idx + 1 === step) {
        el.classList.add("is-current");
        el.setAttribute("aria-current", "step");
      }
    });
  }

  const qrSites = {
    bili: ["B 站手机客户端扫码登录", "哔哩哔哩", "bili/qr_"],
    tieba: ["百度贴吧扫码登录 / 换号", "手机百度或贴吧", "tieba/auth/qr_"],
    douyin: ["扫码登录抖音", "抖音", "douyin/qr/"],
    xhs: ["扫码登录小红书", "小红书", "xhs/qr/"],
  };

  function cancelBrowserQr(qr) {
    if (qr.attempt) apiPost(qr.path + "cancel", { attempt: qr.attempt }).catch(() => {});
  }

  function closeQrModal() {
    stopQrTimers();
    if (state.qr.open) cancelBrowserQr(state.qr);
    state.qr.open = false;
    $("qrModal").hidden = true;
    $("qrFrame").textContent = "";
  }

  async function openQrModal(mode, headed = false) {
    if (state.qr.open) closeQrModal();
    const [title, app, path] = qrSites[mode];
    const browser = mode === "douyin" || mode === "xhs";
    const attempt = browser ? String(Date.now()) + "-" + Math.floor(Math.random() * 1e9) : "";
    const qr = state.qr = { open: true, mode, path, attempt, headed, phase: "loading" };
    $("qrModal").hidden = false;
    $("qrModalTitle").textContent = headed ? app + "独立窗口登录" : title;
    $("qrModal").querySelector(".modal-qr").classList.toggle("is-window", headed);
    $("qrFrame").hidden = headed;
    $("btnQrWindow").hidden = true;
    $("btnRefreshQr").hidden = headed;
    $("btnCloseQr").textContent = headed ? "取消并关闭窗口" : "关闭";
    setQrStep(1);
    $("qrFrame").textContent = "生成二维码中…";
    $("qrMsg").textContent = headed ? "正在本机打开独立登录窗口…" : "正在申请登录二维码…";
    $("qrSub").textContent = headed ? "请在 5 分钟内完成登录" : "请使用" + app + " App 扫一扫";
    try {
      const res = await apiPost(path + "start", attempt ? { attempt, mode: headed ? "window" : "qr" } : {});
      if (!qr.open) return cancelBrowserQr(qr);
      updateQr(qr, res);
    } catch (err) {
      if (!qr.open) return;
      cancelBrowserQr(qr);
      stopQrTimers();
      $("qrFrame").innerHTML = '<span class="st-qr-err">' + esc(err?.message || "获取失败") + '</span>';
      if (headed) {
        $("qrMsg").textContent = err?.message || "无法打开独立登录窗口";
        $("qrSub").textContent = "";
        $("btnCloseQr").textContent = "关闭";
        return;
      }
      if (mode === "xhs") {
        $("btnQrWindow").hidden = $("btnXhsWindow").hidden;
        $("qrMsg").textContent = "无法获取小红书二维码";
        $("qrSub").textContent = "请重试或在本机点击「打开独立登录窗口」";
        return;
      }
      $("qrMsg").textContent = "无法获取二维码";
      $("qrSub").textContent = "请点击「重新生成」重试";
    }
  }

  function updateQr(qr, res) {
    const phase = String(res?.phase || "waiting").toLowerCase();
    if (["success", "confirmed", "ok"].includes(phase)) {
      qr.phase = "success";
      stopQrTimers();
      $("btnCloseQr").textContent = "关闭";
      setQrStep(3);
      $("qrFrame").textContent = "登录成功";
      const message = qr.mode === "douyin" ? "抖音登录成功，已解除暂停" :
        qr.mode === "xhs" ? "小红书登录成功" : qr.mode === "tieba" ? "贴吧账号登录成功" : "B 站账号登录成功";
      $("qrMsg").textContent = res?.account_name ? "登录成功 · " + res.account_name : message;
      $("qrSub").textContent = "";
      showToast(message);
      const refresh = qr.mode === "douyin" ? loadDouyin()
        : qr.mode === "xhs" ? loadMediaStage()
        : qr.mode === "tieba" ? loadTiebaOverview()
        : loadBiliTab();
      Promise.allSettled([loadOverview(), refresh]).then(() => {
        if (state.settingsOpen && !qr.attempt) renderSettingsPane();
      });
      qr.pollTimer = setTimeout(() => { if (qr.open) closeQrModal(); }, 900);
      return;
    }
    if (!["starting", "waiting", "scanned", "confirm"].includes(phase)) {
      stopQrTimers();
      qr.phase = phase;
      $("btnCloseQr").textContent = "关闭";
      if (qr.headed) {
        $("qrMsg").textContent = res?.message || "独立窗口登录已结束";
        $("qrSub").textContent = "";
        return;
      }
      const offerWindow = (phase === "captcha_required" || phase === "qr_missing") && qr.attempt && res?.desktop_available &&
        !$(qr.mode === "douyin" ? "btnDyWindow" : "btnXhsWindow").hidden;
      $("btnQrWindow").hidden = !offerWindow;
      $("btnRefreshQr").hidden = Boolean(offerWindow);
      $("qrFrame").textContent = phase === "captcha_required" ? "请改用桌面浏览器" : "扫码已结束";
      $("qrMsg").textContent = res?.message || (phase === "expired" ? "二维码已过期" : "扫码登录失败");
      $("qrSub").textContent = phase === "captcha_required" ? "" : "请按提示处理后重新生成";
      return;
    }
    if (qr.headed) {
      $("qrMsg").textContent = phase === "starting" ? "正在本机打开独立登录窗口…" :
        "已在本机打开独立登录窗口，请在弹出的浏览器中扫码并完成验证。登录成功后将自动保存并关闭窗口。";
    } else if (phase === "waiting" && qr.phase === "loading") {
      const src = rasterImage(res?.qr_data_url);
      if (!src && qr.mode === "xhs") {
        cancelBrowserQr(qr);
        return updateQr(qr, { ...res, phase: "qr_missing", message: "二维码图片无效，请在本机打开独立登录窗口。" });
      }
      if (!src) throw new Error("未拿到有效的二维码图片");
      $("qrFrame").innerHTML = '<img src="' + esc(src) + '" alt="扫码登录二维码" />';
      qr.expiresLeft = Math.max(1, num(res?.expires_in, 150));
      qr.phase = "waiting";
      $("qrMsg").textContent = "等待手机扫码";
      qr.countdownTimer = setInterval(() => {
        if (!qr.open) return;
        qr.expiresLeft = Math.max(0, qr.expiresLeft - 1);
        $("qrSub").textContent = qr.expiresLeft > 0 ? "有效期剩余 " + qr.expiresLeft + " 秒" : "二维码可能已过期，请点击「重新生成」";
      }, 1000);
    } else if (phase === "scanned" || phase === "confirm") {
      qr.phase = "scanned";
      setQrStep(2);
      $("qrMsg").textContent = res?.message || "已扫码，请在手机端确认登录";
    }
    qr.pollTimer = setTimeout(() => pollQrStatus(qr), phase === "starting" ? 600 : 1800);
  }

  async function pollQrStatus(qr) {
    if (!qr.open) return;
    try {
      const res = await apiGet(qr.path + "poll", qr.attempt ? { attempt: qr.attempt } : {});
      if (qr.open) updateQr(qr, res);
    } catch (err) {
      if (!qr.open) return;
      $("qrMsg").textContent = "未能获取登录状态，正在重试…";
      qr.pollTimer = setTimeout(() => pollQrStatus(qr), 1800);
    }
  }

  /* ───────────────────── Tieba Manual Post Modal ───────────────────── */

  async function openTiebaPostModal() {
    const bars = (getTiebaData().schedule?.bars || state.configBaseline.tieba.BARS || [])
      .filter((bar) => bar && !isReadOnlyBar(bar));
    $("postBarSelect").innerHTML = bars.map((b) => `<option value="${esc(b)}">${esc(normalizeBarName(b))}</option>`).join("");
    $("postTitleInput").value = "";
    $("postContentInput").value = "";
    $("postTitleCount").textContent = "0 / 31";
    $("postContentCount").textContent = "0 / 2000";

    $("postEmoticonBar").innerHTML = QUICK_EMOTICONS.map((name) => {
      const id = TIEBA_EMOTICONS.get(name);
      return `<button class="emo-pick-btn" type="button" data-insert-emo="${esc(name)}" title="#(${esc(name)})">
        <img class="tieba-emoticon" src="${esc(TIEBA_EMOTICON_BASE + id + ".png")}" alt="#(${esc(name)})" referrerpolicy="no-referrer" />
      </button>`;
    }).join("");

    if (!state.tiebaGallery.length) {
      await apiGet("tieba/gallery", { limit: 20 })
        .then((res) => { state.tiebaGallery = res?.items || []; })
        .catch(() => {});
    }
    $("postDrawnSelect").innerHTML =
      `<option value="">不附带配图（纯文字发帖）</option>` +
      state.tiebaGallery
        .slice(0, 20)
        .map((g) => `<option value="${esc(g.id)}">[${g.kind === "meme" ? "表情包" : "插画"}] ${esc((g.meme_text || g.prompt || g.id).slice(0, 32))}</option>`)
        .join("");

    $("tiebaPostModal").hidden = false;
    $("postTitleInput").focus();
  }

  function closeTiebaPostModal() {
    $("tiebaPostModal").hidden = true;
  }

  /* ───────────────────── Gallery Lightbox Modal ───────────────────── */

  function openLightbox(items, index, allowDelete = false) {
    if (!items.length) return;
    state.lightbox = {
      open: true,
      items,
      index: clamp(index, 0, items.length - 1),
      allowDelete,
      deleteArmed: false,
    };
    $("lightboxModal").hidden = false;
    renderLightbox();
  }

  function closeLightbox() {
    state.lightbox.open = false;
    state.lightbox.deleteArmed = false;
    $("lightboxModal").hidden = true;
  }

  async function renderLightbox() {
    const lb = state.lightbox;
    const item = lb.items[lb.index];
    if (!item) return;

    $("btnLbPrev").hidden = lb.items.length <= 1;
    $("btnLbNext").hidden = lb.items.length <= 1;

    const imgEl = $("lbImg");
    let src = galleryImage(item) || state.tiebaImageCache.get(item.id) || "";
    if (src) imgEl.src = src;
    else imgEl.removeAttribute("src");
    if (item.id && (!src || !item.data_url)) {
      apiGet("tieba/gallery/image", { id: item.id })
        .then((res) => {
          const full = galleryImage(res);
          if (full) {
            state.tiebaImageCache.set(item.id, full);
            if (state.lightbox.open && state.lightbox.items[state.lightbox.index]?.id === item.id) {
              $("lbImg").src = full;
            }
          }
        })
        .catch(() => {});
    }

    const isMeme = item.kind === "meme";
    $("lightboxTitle").textContent = isMeme ? "自绘表情包" : "自绘插画";
    $("lbBadges").innerHTML = `
      <span class="pill pill-xs ${isMeme ? "pill-bili" : "pill-tieba"}">${isMeme ? "表情包" : "插画"}</span>
      ${item.category ? `<span class="pill pill-xs pill-muted">${esc(item.category)}</span>` : ""}
      ${item.meme_text ? `<span class="pill pill-xs pill-ocean">「${esc(item.meme_text)}」</span>` : ""}
    `;
    $("lbPrompt").textContent = item.prompt || "无创作提示词记录";
    $("lbTime").textContent = item.time_str || formatTs(item.created_at) || "";

    const delBtn = $("btnLbDelete");
    delBtn.hidden = !(lb.allowDelete && item.id);
    delBtn.className = `btn btn-sm ${lb.deleteArmed ? "btn-danger-solid" : "btn-danger-ghost"}`;
    delBtn.textContent = lb.deleteArmed ? "再次点击确认删除" : "删除此作品";
  }

  /* ───────────────────── Actions (Bili, Tieba, Media) ───────────────────── */

  async function triggerBiliRound() {
    if (state.biliSubmitting) return;
    state.biliSubmitting = true;
    renderTopbar();
    try {
      const res = await apiPost("surf/run_round", {});
      showToast(res.message || "已加入 B 站刷片队列");
      if (res.started && state.overview?.surf) state.overview.surf.queued = true;
      await loadOverview();
      if (res.started && !state.overview?.surf?.queued && !state.overview?.surf?.running && state.stage === "bili") {
        await loadBiliTab();
      }
    } catch (err) {
      showToast("触发失败：" + err.message);
    } finally {
      state.biliSubmitting = false;
      renderTopbar();
    }
  }

  async function triggerTiebaRound() {
    if (state.tiebaSubmitting) return;
    state.tiebaSubmitting = true;
    renderTopbar();
    try {
      const res = await apiPost("tieba/action/run_round", {});
      showToast(res.message || (res.started ? "已开始贴吧浏览" : "正在逛贴吧"));
      if (res.started && state.tiebaOverview) state.tiebaOverview.round_running = true;
      await loadTiebaOverview();
    } catch (err) {
      showToast("未能开始浏览：" + err.message);
    } finally {
      state.tiebaSubmitting = false;
      renderTopbar();
    }
  }

  async function resetBiliBreaker() {
    try {
      const res = await apiPost("surf/reset_breaker", {});
      showToast(res.message || "已解除 B 站互动暂停");
      await loadOverview();
    } catch (err) {
      showToast("解除失败：" + err.message);
    }
  }

  async function resetTiebaBreaker() {
    try {
      await apiPost("tieba/action/reset_breaker", {});
      showToast("已解除贴吧互动暂停");
      await Promise.all([loadTiebaOverview(), loadOverview()]);
    } catch (err) {
      showToast("解除失败：" + err.message);
    }
  }

  async function clearAllMediaCache() {
    try {
      await apiPost("cache/clear", {});
      await Promise.all([loadOverview(), loadMediaStage()]);
      showToast("已清空全部按秒重看热缓存");
    } catch (err) {
      showToast("清理失败：" + err.message);
    }
  }

  async function deleteGalleryItem(id) {
    try {
      await apiPost("tieba/gallery/delete", { id });
      state.tiebaGallery = state.tiebaGallery.filter((i) => i.id !== id);
      state.tiebaDeleteArm = "";
      renderTiebaSubnav();
      renderTiebaGalleryAndPeers();
      if (state.lightbox.open) {
        const nextItems = state.lightbox.items.filter((i) => i.id !== id);
        if (!nextItems.length) closeLightbox();
        else openLightbox(nextItems, Math.min(state.lightbox.index, nextItems.length - 1), state.lightbox.allowDelete);
      }
      showToast("已从画册移除该作品");
    } catch (err) {
      showToast("删除失败：" + err.message);
    }
  }

  /* ───────────────────── Global Event Wiring ───────────────────── */

  function setDraftValue(path, value) {
    const [scope, field] = path.split(".");
    if (!Object.hasOwn(state.configDraft, scope) || !Object.hasOwn(state.configDraft[scope], field)) return;
    state.configDraft[scope][field] = value;
    computeDirty();
  }

  function addSettingsChip(path, numericOnly) {
    const input = document.querySelector(`[data-chip-input="${path}"]`);
    if (!input) return;
    const raw = input.value.trim();
    if (!raw) return;
    const [scope, field] = path.split(".");
    const isBars = scope === "tieba" && ["BARS", "READ_ONLY_BARS", "ROAM_BLOCKED_BARS"].includes(field);
    const parts = raw.split(/[,，、\n]+/).map((s) => (isBars ? stripBarSuffix(s) : s.trim())).filter(Boolean);
    const list = Array.isArray(state.configDraft[scope]?.[field]) ? [...state.configDraft[scope][field]] : [];
    for (const part of parts) {
      if (numericOnly && !/^\d+$/.test(part)) {
        showToast("此处仅允许纯数字 UID");
        return;
      }
      if (field === "READ_ONLY_BARS" ? !isReadOnlyBar(part, list) : !list.includes(part)) list.push(part);
    }
    state.configDraft[scope][field] = list;
    input.value = "";
    computeDirty();
    renderSettingsPane();
  }

  function bindBriefAndLibrary() {
    $("btnFavorites").addEventListener("click", () => {
      $("favoritesDrawer").showModal();
      renderFavorites();
      loadFavorites().catch(showLoadError);
    });
    $("btnCloseFavorites").addEventListener("click", () => $("favoritesDrawer").close());
    $("favoritesDrawer").addEventListener("click", event => {
      if (event.target === $("favoritesDrawer") && event.clientX < $("favoritesDrawer").getBoundingClientRect().left) {
        $("favoritesDrawer").close();
      }
    });
    $("btnCloseCopy").addEventListener("click", () => $("copyDialog").close());
    function handleExternalLink(event) {
      if (event.type === "auxclick" && event.button !== 1) return;
      const link = event.target.closest("a[href]");
      if (!link || !/^https?:$/.test(link.protocol) || link.origin === location.origin) return;
      if (window.parent === window) {
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      void copyLink(link);
    }
    document.addEventListener("click", handleExternalLink, true);
    document.addEventListener("auxclick", handleExternalLink, true);
    document.addEventListener("click", event => {
      const button = event.target.closest("[data-copy-url]");
      if (!button) return;
      event.preventDefault();
      event.stopPropagation();
      void copyLink(button);
    }, true);

    document.addEventListener("click", event => {
      const action = event.target.closest("[data-lib-star], [data-lib-copy]");
      if (action && !action.disabled) libraryAction(action).catch(() => libraryNotice("操作未完成，请刷新重试"));
    });

    $("briefDate").addEventListener("change", event => loadBriefDay(event.target.value));
    const step = delta => {
      const selected = $("briefDate");
      const next = selected.options[selected.selectedIndex + delta];
      if (next) loadBriefDay(next.value);
    };
    $("btnBriefOlder").addEventListener("click", () => step(1));
    $("btnBriefNewer").addEventListener("click", () => step(-1));
    $("btnBriefToday").addEventListener("click", () => loadBriefDay(state.brief?.today));
    $("briefList").addEventListener("toggle", event => {
      if (!event.target.open) return;
      $("briefList").querySelectorAll("details[open]").forEach(card => {
        if (card !== event.target) card.open = false;
      });
    }, true);

    $("rssRows").addEventListener("input", event => {
      const field = event.target.dataset.rssField;
      if (!["name", "url"].includes(field)) return;
      const row = event.target.closest("[data-rss-index]");
      state.rssDraft[Number(row.dataset.rssIndex)][field] = event.target.value;
      if (field === "url") row.querySelector(".rss-preview").hidden = true;
      state.rssDirty = true;
      $("rssNotice").textContent = "";
      updateRssState();
    });
    $("rssRows").addEventListener("click", event => {
      const row = event.target.closest("[data-rss-index]");
      if (!row || state.rssSaving) return;
      const test = event.target.closest("[data-rss-test]");
      if (test) return previewRss(row, test);
      if (event.target.closest("[data-rss-remove]")) {
        state.rssDraft.splice(Number(row.dataset.rssIndex), 1);
        state.rssDirty = true;
        renderRssEditor("已从列表移除，保存后生效。");
      }
    });
    $("rssPresets").addEventListener("click", event => {
      const pack = event.target.closest("[data-rss-pack]");
      if (pack && !state.rssSaving) importRss(pack);
    });
    $("btnRssAdd").addEventListener("click", () => {
      state.rssDraft.push({ name: "", url: "" });
      state.rssDirty = true;
      renderRssEditor();
      $("rssRows").lastElementChild?.querySelector("input")?.focus();
    });
    $("btnRssSave").addEventListener("click", saveRss);
    $("btnRssDiscard").addEventListener("click", () => {
      state.rssDraft = clone(state.brief?.sources || []);
      state.rssDirty = false;
      renderRssEditor("已恢复上次保存的订阅。");
    });
    window.addEventListener("beforeunload", event => {
      if (!(state.dirty || state.rssDirty)) return;
      event.preventDefault();
      event.returnValue = "";
    });

    $("btnCleanTemp").addEventListener("click", () => {
      $("cleanQuestion").textContent = `确认清理 ${storageSize(state.storage?.total_bytes)} 临时文件？不影响数据库与登录态。`;
      $("cleanConfirm").hidden = false;
      $("btnCleanTemp").disabled = true;
      $("btnCancelClean").focus();
    });
    $("btnCancelClean").addEventListener("click", () => {
      $("cleanConfirm").hidden = true;
      $("btnCleanTemp").disabled = false;
      $("btnCleanTemp").focus();
    });
    $("btnConfirmClean").addEventListener("click", cleanStorage);
    $("btnDyHot").addEventListener("click", async () => {
      await switchStage("brief");
      if (state.stage === "brief") {
        $("dyHot").focus({ preventScroll: true });
        $("dyHot").scrollIntoView({ block: "center" });
      }
    });
    $("btnDyUnpause").addEventListener("click", async () => {
      $("btnDyUnpause").disabled = true;
      try {
        const data = await apiPost("douyin/unpause", {});
        showToast(data.paused ? "仍处于暂停状态，请复核登录。" : data.enabled
          ? "已解除暂停，下一轮按原计划验证登录。" : "已解除暂停，定时冲浪仍关闭。");
        await loadDouyin();
      } catch {
        showToast("恢复状态未确认，请刷新抖音页。");
      } finally {
        $("btnDyUnpause").disabled = false;
      }
    });
  }

  function bindEvents() {
    bindBriefAndLibrary();
    $("mediaDiagGrid").addEventListener("click", event => {
      if (!event.target.closest("[data-ui-feed-jump]")) return;
      $("listMediaFeeds").closest(".md-feed-card").scrollIntoView({ block: "start" });
      $("mediaSearch").focus({ preventScroll: true });
    });
    $("dySearch").addEventListener("input", renderDouyinHistory);
    $("dyFilters").addEventListener("click", event => {
      const selected = event.target.closest("[data-filter]");
      if (!selected) return;
      for (const btn of $("dyFilters").children) {
        btn.classList.toggle("is-active", btn === selected);
        btn.setAttribute("aria-pressed", String(btn === selected));
      }
      renderDouyinHistory();
    });
    // Main stage switcher
    document.querySelectorAll(".sw-tab").forEach((btn) => {
      btn.addEventListener("click", () => switchStage(btn.dataset.stage));
    });

    // Global cover / emoticon image fallback
    document.addEventListener(
      "error",
      (event) => {
        const img = event.target;
        if (!(img instanceof HTMLImageElement)) return;
        if (img.classList.contains("tieba-emoticon")) {
          img.replaceWith(document.createTextNode(img.alt || ""));
        } else if (img.dataset.coverFallback) {
          const ph = document.createElement("div");
          ph.className = "watch-cover-ph";
          ph.setAttribute("aria-hidden", "true");
          img.replaceWith(ph);
        }
      },
      true
    );

    // Topbar adaptive actions + overview/breaker shared actions
    document.addEventListener("click", async (event) => {
      const topBtn = event.target.closest("[data-top-act]");
      if (topBtn) {
        const act = topBtn.dataset.topAct;
        if (act === "brief-refresh") return loadBrief().catch(showLoadError);
        if (act === "novel-refresh") return loadNovelStage().catch(showLoadError);
        if (act === "dy-refresh") return loadDouyin().catch(showLoadError);
        if (act === "bili-qr") openQrModal("bili");
        else if (act === "tieba-qr") openQrModal("tieba");
        else if (act === "bili-run") triggerBiliRound();
        else if (act === "tieba-run") triggerTiebaRound();
        else if (act === "bili-reset-breaker") resetBiliBreaker();
        else if (act === "tieba-reset-breaker") resetTiebaBreaker();
        else if (act === "tieba-new-post") openTiebaPostModal();
        else if (act === "media-clear-cache") clearAllMediaCache();
        else if (act === "media-refresh" || act === "refresh-overview") return refreshStage(topBtn);
        return;
      }

      const jumpStage = event.target.closest("[data-jump-stage]");
      if (jumpStage) {
        if (jumpStage.dataset.jumpStage === "brief") state.briefDate = "";
        await switchStage(jumpStage.dataset.jumpStage);
        if (state.stage === "brief" && jumpStage.hasAttribute("data-brief-rank")) {
          const card = $("briefList").children[Number(jumpStage.dataset.briefRank)];
          if (card?.matches("details")) {
            card.open = true;
            card.scrollIntoView({ block: "center" });
          }
        }
        return;
      }

      const openSet = event.target.closest("[data-open-settings]");
      if (openSet) {
        openSettingsDrawer(openSet.dataset.openSettings);
        return;
      }

      const openBili = event.target.closest("[data-open-bili]");
      if (openBili) {
        const key = openBili.dataset.openBili;
        state.biliTab = "watches";
        state.expandedWatches.add(key);
        switchStage("bili");
        setTimeout(() => {
          document.querySelector(`[data-watch-key="${cssEsc(key)}"]`)?.scrollIntoView({ behavior: "smooth", block: "center" });
        }, 180);
        return;
      }

      const openTieba = event.target.closest("[data-open-tieba]");
      if (openTieba) {
        const tid = openTieba.dataset.openTieba;
        state.tiebaTab = "threads";
        state.tiebaViewMode = "threads";
        state.tiebaHighlightTid = tid;
        switchStage("tieba");
        setTimeout(() => {
          document.querySelector(`[data-thread-tid="${cssEsc(tid)}"]`)?.scrollIntoView({ behavior: "smooth", block: "center" });
        }, 180);
        return;
      }

      const clockJump = event.target.closest("[data-clock-jump]");
      if (clockJump) {
        const plat = clockJump.dataset.clockJump;
        if (plat === "douyin") {
          await switchStage("douyin");
        } else if (plat === "bili") {
          const bvid = safeBvid(clockJump.dataset.clockBvid);
          state.biliTab = "watches";
          if (bvid) {
            state.watchQuery = $("inpWatchSearch").value = bvid;
            state.watchMinScore = $("selWatchScore").value = "";
            state.watchAction = $("selWatchAction").value = "";
            state.watchEvidence = "";
            document.querySelectorAll("[data-ev]").forEach((btn) => btn.classList.toggle("is-active", !btn.dataset.ev));
            state.expandedWatches.add(`${bvid}:1`);
          }
          switchStage("bili")?.then(() => {
            if (bvid) document.querySelector(`[data-watch-key^="${cssEsc(bvid)}:"]`)?.scrollIntoView({ block: "center" });
          });
        } else {
          const ref = clockJump.dataset.clockTid || "";
          const tid = safeTid(ref) || (/^••••-[0-9a-f]{12}$/.test(ref) ? ref : "");
          state.tiebaTab = "threads";
          state.tiebaViewMode = "threads";
          if (tid) {
            state.tiebaHighlightTid = tid;
            state.tiebaSearch = $("inpTiebaSearch").value = safeTid(tid);
            state.tiebaFilter = "all";
            state.tiebaBarFilter = "";
            state.tiebaDayFilter = $("selTiebaDay").value = "";
          }
          switchStage("tieba")?.then(() => {
            if (tid) document.querySelector(`[data-thread-tid="${cssEsc(tid)}"]`)?.scrollIntoView({ block: "center" });
          });
        }
      }
    });

    // Rhythm Clock hover & click linkage
    const clockWrap = $("rhythmClockWrap");
    const selectNodeFromEvent = (event, sticky) => {
      const g = event.target.closest("[data-clock-node]");
      if (!g) {
        if (sticky && state.selectedClockNodeId) {
          state.selectedClockNodeId = "";
          renderRhythmClock();
        }
        return;
      }
      const id = g.dataset.clockNode;
      if (state.selectedClockNodeId !== id) {
        state.selectedClockNodeId = id;
        const model = buildClockModel();
        clockWrap.querySelectorAll("[data-clock-node]").forEach((el) => {
          el.classList.toggle("is-selected", el.dataset.clockNode === id);
        });
        renderClockInspector(clockWrap._clockNodes || [], model);
      }
    };
    clockWrap.addEventListener("mouseover", (e) => selectNodeFromEvent(e, false));
    clockWrap.addEventListener("click", (e) => selectNodeFromEvent(e, true));
    clockWrap.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        selectNodeFromEvent(e, true);
      }
    });

    // Theme & Settings Drawer triggers
    $("btnTheme").addEventListener("click", () => {
      const next = isDarkTheme() ? "light" : "dark";
      document.documentElement.dataset.theme = next;
      try { localStorage.setItem("media-surf-v3-theme", next); } catch {}
      updateThemeIcon();
    });

    $("btnSettings").addEventListener("click", () => {
      if (state.settingsOpen) closeSettingsDrawer();
      else openSettingsDrawer();
    });
    $("btnCloseSettings").addEventListener("click", closeSettingsDrawer);
    $("settingsBackdrop").addEventListener("click", (e) => {
      if (e.target === e.currentTarget) closeSettingsDrawer();
    });

    // Keyboard shortcuts (ESC closes top-most overlay; Lightbox arrow nav)
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (state.lightbox.open) closeLightbox();
        else if (!$("tiebaPostModal").hidden) closeTiebaPostModal();
        else if (state.qr.open) closeQrModal();
        else if (state.settingsOpen) closeSettingsDrawer();
      } else if (state.lightbox.open && state.lightbox.items.length > 1) {
        if (e.key === "ArrowLeft") {
          state.lightbox.index = (state.lightbox.index - 1 + state.lightbox.items.length) % state.lightbox.items.length;
          state.lightbox.deleteArmed = false;
          renderLightbox();
        } else if (e.key === "ArrowRight") {
          state.lightbox.index = (state.lightbox.index + 1) % state.lightbox.items.length;
          state.lightbox.deleteArmed = false;
          renderLightbox();
        }
      }
    });

    // QR Modal controls
    $("btnDyWindow").addEventListener("click", () => openQrModal("douyin", true));
    $("btnXhsWindow").addEventListener("click", () => openQrModal("xhs", true));
    $("btnQrWindow").addEventListener("click", () => openQrModal(state.qr.mode, true));
    $("btnDyQr").addEventListener("click", () => openQrModal("douyin"));
    $("btnXhsQr").addEventListener("click", () => openQrModal("xhs"));
    window.addEventListener("pagehide", () => { if (state.qr.open) closeQrModal(); });
    $("btnCloseQr").addEventListener("click", closeQrModal);
    $("btnCloseQrX").addEventListener("click", closeQrModal);
    $("btnRefreshQr").addEventListener("click", () => openQrModal(state.qr.mode));
    $("qrModal").addEventListener("click", (e) => { if (e.target === e.currentTarget) closeQrModal(); });

    // Tieba Manual Post Modal controls
    $("btnClosePostX").addEventListener("click", closeTiebaPostModal);
    $("btnCancelPost").addEventListener("click", closeTiebaPostModal);
    $("tiebaPostModal").addEventListener("click", (e) => { if (e.target === e.currentTarget) closeTiebaPostModal(); });
    $("postTitleInput").addEventListener("input", (e) => {
      $("postTitleCount").textContent = `${e.target.value.length} / 31`;
    });
    $("postContentInput").addEventListener("input", (e) => {
      $("postContentCount").textContent = `${e.target.value.length} / 2000`;
    });
    $("postEmoticonBar").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-insert-emo]");
      if (!btn) return;
      const ta = $("postContentInput");
      const token = `#(${btn.dataset.insertEmo})`;
      const start = ta.selectionStart ?? ta.value.length;
      const end = ta.selectionEnd ?? ta.value.length;
      ta.value = ta.value.slice(0, start) + token + ta.value.slice(end);
      ta.focus();
      ta.setSelectionRange(start + token.length, start + token.length);
      $("postContentCount").textContent = `${ta.value.length} / 2000`;
    });
    $("formTiebaPost").addEventListener("submit", async (e) => {
      e.preventDefault();
      const bar = $("postBarSelect").value.trim();
      const title = $("postTitleInput").value.trim();
      const content = $("postContentInput").value.trim();
      const drawnId = $("postDrawnSelect").value.trim();
      if (!bar || !title || !content) return;
      const btn = $("btnSubmitPost");
      btn.disabled = true;
      btn.textContent = "发布中…";
      try {
        const res = await apiPost("tieba/action/create_thread", {
          bar,
          title,
          content,
          ...(drawnId ? { drawn_id: drawnId } : {}),
        });
        closeTiebaPostModal();
        showToast(res.message || "新主题帖已发出并纳入公开检查可见性");
        await Promise.all([loadTiebaOverview(), loadTiebaThreads(false)]);
      } catch (err) {
        showToast("发帖失败：" + err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = "立即发布";
      }
    });

    // Lightbox controls
    $("btnCloseLb").addEventListener("click", closeLightbox);
    $("lightboxModal").addEventListener("click", (e) => { if (e.target === e.currentTarget) closeLightbox(); });
    $("btnLbPrev").addEventListener("click", () => {
      state.lightbox.index = (state.lightbox.index - 1 + state.lightbox.items.length) % state.lightbox.items.length;
      state.lightbox.deleteArmed = false;
      renderLightbox();
    });
    $("btnLbNext").addEventListener("click", () => {
      state.lightbox.index = (state.lightbox.index + 1) % state.lightbox.items.length;
      state.lightbox.deleteArmed = false;
      renderLightbox();
    });
    $("btnLbDelete").addEventListener("click", () => {
      const cur = state.lightbox.items[state.lightbox.index];
      if (!cur?.id) return;
      if (!state.lightbox.deleteArmed) {
        state.lightbox.deleteArmed = true;
        renderLightbox();
        return;
      }
      deleteGalleryItem(cur.id);
    });

    // Stage 2 (Bili) sub-tabs & filters
    document.querySelectorAll("[data-bili-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.biliTab = btn.dataset.biliTab;
        renderBiliSubnav();
        loadBiliTab().catch(showLoadError);
      });
    });

    $("inpWatchSearch").addEventListener("input", (e) => {
      state.watchQuery = e.target.value.trim();
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(() => loadWatches(false).catch(showLoadError), 220);
    });
    $("selWatchScore").addEventListener("change", (e) => {
      state.watchMinScore = e.target.value;
      loadWatches(false).catch(showLoadError);
    });
    $("selWatchAction").addEventListener("change", (e) => {
      state.watchAction = e.target.value;
      loadWatches(false).catch(showLoadError);
    });
    $("evidenceFilter").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-ev]");
      if (!btn) return;
      state.watchEvidence = btn.dataset.ev;
      document.querySelectorAll("[data-ev]").forEach((b) => b.classList.toggle("is-active", b === btn));
      loadWatches(false).catch(showLoadError);
    });
    async function refreshStage(button) {
      button.disabled = true;
      try {
        await loadActiveStage();
        if (button.id === "btnRefreshTieba" && !state.tiebaAvailable) return showToast(state.tiebaUnavailableReason, "warn");
        if ((button.id === "btnRefreshMedia" || button.dataset.topAct === "media-refresh") && state.feedError) {
          return showToast("解析记录加载失败，请稍后重试", "warn");
        }
        showToast("已刷新");
      } catch (err) {
        showLoadError(err);
      } finally {
        button.disabled = false;
      }
    }
    $("btnRefreshBili").addEventListener("click", event => refreshStage(event.currentTarget));
    $("btnMoreWatches").addEventListener("click", () => loadWatches(true).catch(showLoadError));

    $("paneWatches").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-toggle-watch]");
      if (!btn) return;
      const key = btn.dataset.toggleWatch;
      const entry = btn.closest(".watch-entry");
      const detail = entry?.querySelector(".watch-detail");
      if (!detail) return;
      const open = entry.classList.toggle("is-open");
      detail.hidden = !open;
      btn.setAttribute("aria-expanded", String(open));
      if (open) state.expandedWatches.add(key);
      else state.expandedWatches.delete(key);
    });

    $("formWatchlist").addEventListener("submit", async (e) => {
      e.preventDefault();
      const refEl = $("inpWatchRef");
      const noteEl = $("inpWatchNote");
      const videoRef = refEl.value.trim();
      if (!videoRef) return;
      try {
        await apiPost("surf/watchlist", { video_ref: videoRef, owner_note: noteEl.value.trim() });
        refEl.value = "";
        noteEl.value = "";
        await loadWatchlist();
        showToast("已加入 72h 待看单");
      } catch (err) {
        showToast("入队失败：" + err.message);
      }
    });

    $("listWatchlist").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-del-watchlist]");
      if (!btn) return;
      try {
        await apiPost("surf/watchlist/delete", { key: btn.dataset.delWatchlist });
        await loadWatchlist();
        showToast("已从待看单移除");
      } catch (err) {
        showToast("移除失败：" + err.message);
      }
    });

    // Stage 3 (Tieba) sub-tabs, mode toggle, filters & delegation
    $("btnTiebaRetry").addEventListener("click", () => loadActiveStage().catch(showLoadError));

    document.querySelectorAll("[data-tieba-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.tiebaTab = btn.dataset.tiebaTab;
        renderTiebaSubnav();
        loadTiebaTab().catch(showLoadError);
      });
    });

    document.querySelectorAll("[data-tieba-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const mode = btn.dataset.tiebaMode;
        if (mode === state.tiebaViewMode) return;
        state.tiebaViewMode = mode;
        renderTiebaSubnav();
        loadTiebaTab().catch(showLoadError);
      });
    });

    $("btnRefreshTieba").addEventListener("click", event => refreshStage(event.currentTarget));

    $("tiebaFilterPills").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-tb-filter]");
      if (!btn) return;
      state.tiebaFilter = btn.dataset.tbFilter;
      renderTiebaThreadsPane();
      if (state.tiebaViewMode === "threads") loadTiebaThreads(false).catch(showLoadError);
    });
    $("selTiebaBar").addEventListener("change", (e) => {
      state.tiebaBarFilter = e.target.value;
      renderTiebaThreadsPane();
      if (state.tiebaViewMode === "threads") loadTiebaThreads(false).catch(showLoadError);
    });
    $("selTiebaDay").addEventListener("change", (e) => {
      state.tiebaDayFilter = e.target.value;
      renderTiebaThreadsPane();
      if (state.tiebaViewMode === "threads") loadTiebaThreads(false).catch(showLoadError);
    });
    $("inpTiebaSearch").addEventListener("input", (e) => {
      state.tiebaSearch = e.target.value.trim();
      renderTiebaThreadsPane();
      clearTimeout(state.tiebaSearchTimer);
      if (state.tiebaViewMode === "threads") {
        state.tiebaSearchTimer = setTimeout(() => loadTiebaThreads(false).catch(showLoadError), 220);
      }
    });
    $("btnMoreTiebaThreads").addEventListener("click", () => {
      if (state.tiebaViewMode === "threads") loadTiebaThreads(true).catch(showLoadError);
      else loadTiebaActions(true).catch(showLoadError);
    });

    $("listTiebaThreads").addEventListener("click", (e) => {
      const exp = e.target.closest("[data-expand-thread]");
      if (exp) {
        const tid = exp.dataset.expandThread;
        if (state.tiebaExpandedThreads.has(tid)) state.tiebaExpandedThreads.delete(tid);
        else state.tiebaExpandedThreads.add(tid);
        renderTiebaThreadsPane();
        return;
      }
      const txtBtn = e.target.closest("[data-toggle-tb-text]");
      if (txtBtn) {
        const id = txtBtn.dataset.toggleTbText;
        if (state.tiebaExpandedTexts.has(id)) state.tiebaExpandedTexts.delete(id);
        else state.tiebaExpandedTexts.add(id);
        renderTiebaThreadsPane();
        return;
      }
      const dayBtn = e.target.closest("[data-tb-day]");
      if (dayBtn) {
        const day = dayBtn.dataset.tbDay;
        const cur = dayBtn.getAttribute("aria-expanded") === "true";
        state.tiebaDayFolds[day] = !cur;
        renderTiebaThreadsPane();
        return;
      }
      const drawnBtn = e.target.closest("[data-open-drawn]");
      if (drawnBtn) {
        const id = drawnBtn.dataset.openDrawn;
        const src = drawnBtn.dataset.drawnSrc || state.tiebaImageCache.get(id) || "";
        const found = state.tiebaGallery.find((g) => g.id === id);
        openLightbox(
          [found || { id, kind: drawnBtn.dataset.drawnKind || "illustration", data_url: src, prompt: "贴吧发帖附带的自绘配图" }],
          0,
          Boolean(found)
        );
      }
    });

    // Tieba Digests
    $("selDigestBar").addEventListener("change", (e) => { state.digestBarFilter = e.target.value; renderTiebaDigestsPane(); });
    $("selDigestDay").addEventListener("change", (e) => { state.digestDayFilter = e.target.value; renderTiebaDigestsPane(); });
    $("inpDigestSearch").addEventListener("input", (e) => { state.digestSearch = e.target.value.trim(); renderTiebaDigestsPane(); });
    $("btnMoreTiebaDigests").addEventListener("click", () => loadTiebaDigests(true).catch(showLoadError));

    // Tieba Gallery & Peers
    $("galleryKindFilter").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-gk]");
      if (!btn) return;
      state.tiebaGalleryKind = btn.dataset.gk;
      state.tiebaDeleteArm = "";
      renderTiebaGalleryAndPeers();
    });
    $("inpPeerSearch").addEventListener("input", (e) => {
      state.tiebaPeerQuery = e.target.value.trim();
      renderTiebaGalleryAndPeers();
    });
    $("gridGallery").addEventListener("click", (e) => {
      const del = e.target.closest("[data-del-gallery]");
      if (del) {
        const id = del.dataset.delGallery;
        if (state.tiebaDeleteArm !== id) {
          state.tiebaDeleteArm = id;
          renderTiebaGalleryAndPeers();
          return;
        }
        deleteGalleryItem(id);
        return;
      }
      const thumb = e.target.closest("[data-lb-idx]");
      if (thumb) {
        const filtered = state.tiebaGallery.filter((i) => !state.tiebaGalleryKind || i.kind === state.tiebaGalleryKind);
        openLightbox(filtered, Number(thumb.dataset.lbIdx), true);
      }
    });

    // Tieba Bars & Rules
    $("roamBars").addEventListener("click", async (event) => {
      const button = event.target.closest("button[data-roam]");
      if (!button || button.disabled) return;
      const { roam: action, bar } = button.dataset;
      button.disabled = true;
      try {
        await apiPost("tieba/roam", { action, bar });
        if (action === "promote") {
          await loadTiebaOverview();
          await loadTiebaBarRules();
          if (state.configLoaded) await loadAllConfigs();
        } else {
          await loadRoamBars();
        }
        showToast("漫游名单已更新");
      } catch (err) {
        showToast("操作失败：" + err.message);
      } finally {
        button.disabled = false;
      }
    });
    $("btnReloadBarRules").addEventListener("click", async () => {
      await loadTiebaBarRules();
      showToast("已刷新全部吧规");
    });
    $("btnSaveBarsQuick").addEventListener("click", async () => {
      state.tiebaQuickBarsSaving = true;
      renderTiebaBarsAndRules();
      try {
        const config = await apiGet("tieba/config");
        const BARS = mergeQuickBars(config, state.tiebaBarRules.map((row) => row.bar), state.tiebaQuickBarsDraft);
        await apiPost("tieba/config", { BARS });
        await Promise.all([loadTiebaOverview(), loadTiebaBarRules()]);
        if (state.configLoaded) await loadAllConfigs();
        showToast("常驻贴吧名单已保存");
      } catch (err) {
        showToast("保存吧单失败：" + err.message);
      } finally {
        state.tiebaQuickBarsSaving = false;
        renderTiebaBarsAndRules();
      }
    });
    $("quickBarsEditor").addEventListener("click", (e) => {
      const del = e.target.closest("[data-quick-bar-del]");
      if (del) {
        const idx = Number(del.dataset.quickBarDel);
        state.tiebaQuickBarsDraft = state.tiebaQuickBarsDraft.filter((_, i) => i !== idx);
        renderTiebaBarsAndRules();
        return;
      }
      if (e.target.id === "btnQuickBarAdd") {
        const inp = $("inpQuickBarAdd");
        const parts = String(inp?.value || "").split(/[,，、\n]+/).map(stripBarSuffix).filter(Boolean);
        if (parts.some((b) => isReadOnlyBar(b))) {
          showToast("该吧已在「只逛不发」名单中，请先移出后再添加为常驻");
          return;
        }
        parts.forEach((b) => {
          if (!state.tiebaQuickBarsDraft.some((name) => tiebaBarKey(name) === tiebaBarKey(b))) state.tiebaQuickBarsDraft.push(b);
        });
        renderTiebaBarsAndRules();
      }
    });
    $("quickBarsEditor").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && e.target.id === "inpQuickBarAdd") {
        e.preventDefault();
        $("btnQuickBarAdd")?.click();
      }
    });
    $("gridBarRules").addEventListener("input", (e) => {
      const ta = e.target.closest("[data-rule-custom]");
      if (!ta) return;
      const bar = ta.dataset.ruleCustom;
      state.tiebaBarRuleDrafts[bar] = ta.value;
      const item = getMergedTiebaBarRules().find((r) => r.bar === bar);
      const dirty = ta.value !== String(item?.custom_rules ?? "");
      const card = ta.closest("[data-rule-bar]");
      if (card) {
        const badge = card.querySelector("[data-rule-dirty]");
        if (badge) badge.hidden = !dirty;
        const btn = card.querySelector("[data-rule-save]");
        if (btn) btn.className = `btn btn-sm ${dirty ? "btn-primary" : ""}`;
      }
    });
    $("gridBarRules").addEventListener("click", async (e) => {
      const refBtn = e.target.closest("[data-rule-refresh]");
      if (refBtn) {
        const bar = refBtn.dataset.ruleRefresh;
        state.tiebaBarRuleRefreshing[bar] = true;
        renderTiebaBarsAndRules();
        try {
          await apiPost("tieba/bar_rules/refresh", { bar });
          await loadTiebaBarRules();
          showToast(`已更新【${normalizeBarName(bar)}】置顶吧规`);
        } catch (err) {
          showToast("提取置顶吧规失败：" + err.message);
        } finally {
          state.tiebaBarRuleRefreshing[bar] = false;
          renderTiebaBarsAndRules();
        }
        return;
      }
      const saveBtn = e.target.closest("[data-rule-save]");
      if (saveBtn) {
        const bar = saveBtn.dataset.ruleSave;
        state.tiebaBarRuleSaving[bar] = true;
        renderTiebaBarsAndRules();
        try {
          const custom = String(state.tiebaBarRuleDrafts[bar] ?? "");
          const saved = await apiPost("tieba/bar_rules", { bar, custom_rules: custom });
          state.tiebaBarRuleDrafts[bar] = String(saved?.custom_rules ?? custom);
          await loadTiebaBarRules();
          showToast(`已保存【${normalizeBarName(bar)}】补充规矩`);
        } catch (err) {
          showToast("保存补充规矩失败：" + err.message);
        } finally {
          state.tiebaBarRuleSaving[bar] = false;
          renderTiebaBarsAndRules();
        }
      }
    });

    // Stage 4 (Media) controls
    $("mediaSite").addEventListener("change", renderFeeds);
    $("mediaSearch").addEventListener("input", renderFeeds);
    $("mediaFilter").addEventListener("click", (e) => {
      const btn = e.target.closest("[data-mf]");
      if (!btn) return;
      state.mediaFilter = btn.dataset.mf;
      document.querySelectorAll("[data-mf]").forEach((b) => b.classList.toggle("is-active", b === btn));
      renderFeeds();
    });
    $("btnClearAllCache").addEventListener("click", clearAllMediaCache);
    $("btnRefreshMedia").addEventListener("click", event => refreshStage(event.currentTarget));
    $("listRewatchCache").addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-del-cache]");
      if (!btn) return;
      const ref = btn.dataset.delCache;
      state.cacheDeletingRef = ref;
      renderMediaStage();
      try {
        await apiPost("cache/delete", { ref });
        await Promise.all([loadOverview(), loadMediaStage()]);
        showToast("已清理该条重看缓存");
      } catch (err) {
        showToast("清理失败：" + err.message);
      } finally {
        state.cacheDeletingRef = "";
        renderMediaStage();
      }
    });

    // Settings Drawer navigation & live two-way binding
    document.querySelectorAll("[data-sg]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.settingsGroup = btn.dataset.sg;
        renderSettingsPane();
      });
    });

    const settingsPane = $("settingsPane");
    settingsPane.addEventListener("change", (e) => {
      const el = e.target;
      if (el instanceof HTMLSelectElement) updateSelectTitle(el);
      if (el.dataset.platform) {
        const selected = Array.from(settingsPane.querySelectorAll("[data-platform]:checked"), (box) => box.dataset.platform);
        setDraftValue("media.disabled_platforms", selected);
        return;
      }
      if (el.dataset.provSelect) {
        const path = el.dataset.provSelect;
        const input = el.closest(".provider-combo").querySelector("[data-bind]");
        input.hidden = el.value !== "__custom__";
        if (input.hidden) {
          input.value = el.value;
          setDraftValue(path, el.value);
        } else {
          input.focus();
          input.select();
        }
        return;
      }
      if (el.dataset.bindBool) {
        setDraftValue(el.dataset.bindBool, Boolean(el.checked));
        if (el.dataset.bindBool === "surf.chat_topics") renderSettingsPane();
        else syncSettingsControls();
        return;
      }
      if (el.dataset.bindInt) {
        const parsed = parseInt(el.value, 10);
        if (!Number.isNaN(parsed)) setDraftValue(el.dataset.bindInt, parsed);
        return;
      }
      if (el.dataset.bindFloat) {
        const parsed = parseFloat(el.value);
        if (!Number.isNaN(parsed)) setDraftValue(el.dataset.bindFloat, parsed);
        return;
      }
      if (el.dataset.bind) {
        setDraftValue(el.dataset.bind, el.value);
        if (["public_persona.mode", "surf.strategy", "surf.schedule_mode", "tieba.schedule_mode"].includes(el.dataset.bind)) {
          renderSettingsPane();
        }
      }
    });

    settingsPane.addEventListener("input", (e) => {
      const el = e.target;
      if (el.id === "inpTiebaBduss") {
        state.tiebaBdussDraft = el.value;
        computeDirty();
        return;
      }
      if (el.dataset.bind) {
        setDraftValue(el.dataset.bind, el.value);
        if (["surf.extra_prompt", "public_persona.custom_prompt"].includes(el.dataset.bind)) {
          const counter = $(el.dataset.bind === "surf.extra_prompt" ? "extraPromptCount" : "personaPromptCount");
          if (counter) counter.textContent = `${el.value.length} / 2000`;
        }
      } else if (el.dataset.bindInt) {
        const parsed = parseInt(el.value, 10);
        if (!Number.isNaN(parsed)) setDraftValue(el.dataset.bindInt, parsed);
      } else if (el.dataset.bindFloat) {
        const parsed = parseFloat(el.value);
        if (!Number.isNaN(parsed)) setDraftValue(el.dataset.bindFloat, parsed);
      }
    });

    settingsPane.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && e.target.dataset.chipInput) {
        e.preventDefault();
        addSettingsChip(e.target.dataset.chipInput, e.target.dataset.numeric === "1");
      }
    });

    settingsPane.addEventListener("click", async (e) => {
      const addBtn = e.target.closest("[data-chip-add]");
      if (addBtn) {
        addSettingsChip(addBtn.dataset.chipAdd, addBtn.dataset.numeric === "1");
        return;
      }
      const delBtn = e.target.closest("[data-chip-del]");
      if (delBtn) {
        const [scope, field] = delBtn.dataset.chipDel.split(".");
        const idx = parseInt(delBtn.dataset.idx, 10);
        const list = Array.isArray(state.configDraft[scope]?.[field]) ? [...state.configDraft[scope][field]] : [];
        if (idx >= 0 && idx < list.length) {
          list.splice(idx, 1);
          state.configDraft[scope][field] = list;
          computeDirty();
          renderSettingsPane();
        }
        return;
      }
      const actBtn = e.target.closest("[data-action]");
      if (actBtn) {
        const act = actBtn.dataset.action;
        if (act === "bili-qr") openQrModal("bili");
        else if (act === "tieba-qr") openQrModal("tieba");
        else if (act === "add-tieba-time") {
          const val = String($("inpTiebaFixedTime")?.value || "").trim();
          if (!/^\d{2}:\d{2}$/.test(val)) {
            showToast("请输入有效的 HH:MM 时间点");
            return;
          }
          const cur = Array.isArray(state.configDraft.tieba.FIXED_ROUND_TIMES) ? [...state.configDraft.tieba.FIXED_ROUND_TIMES] : [];
          if (!cur.includes(val)) {
            state.configDraft.tieba.FIXED_ROUND_TIMES = [...cur, val].sort();
            computeDirty();
            renderSettingsPane();
          }
        } else if (act === "bili-refresh-check") {
          actBtn.disabled = true;
          try {
            const res = await apiPost("bili/refresh_check", {});
            state.refreshCheckMsg = res.message || "已完成续期检测";
            showToast(state.refreshCheckMsg);
            await loadOverview();
            renderSettingsPane();
          } catch (err) {
            showToast("续期检测失败：" + err.message);
          } finally {
            actBtn.disabled = false;
          }
        }
      }
    });

    $("btnDiscard").addEventListener("click", () => {
      state.configDraft = clone(state.configBaseline);
      state.tiebaBdussDraft = "";
      computeDirty();
      renderSettingsPane();
      showToast("已放弃未保存的更改");
    });
    $("btnSaveConfig").addEventListener("click", saveAllSettings);

    // Sync theme changes from AstrBot host context
    const bridge = getBridge();
    if (bridge && typeof bridge.onContext === "function") {
      bridge.onContext((ctx) => {
        if (typeof ctx?.isDark === "boolean") {
          document.documentElement.dataset.theme = ctx.isDark ? "dark" : "light";
          updateThemeIcon();
        }
      });
    }

    // ── 抖音登录命令复制 / 刷片记录展开（data-ui-*）──
    document.addEventListener("click", async (event) => {
      // 1. 抖音登录命令一键复制（失败时回退为全选命令文本）
      const copyBtn = event.target.closest("[data-ui-copy-cmd]");
      if (copyBtn) {
        const bar = copyBtn.closest(".st-cmd-bar");
        const codeEl = bar?.querySelector(".login-command");
        const cmdText = codeEl?.textContent?.trim() || "";
        if (!cmdText) return;
        const labelEl = copyBtn.querySelector("span") || copyBtn;
        const origText = copyBtn.dataset.uiOrigLabel || labelEl.textContent || "复制命令";
        copyBtn.dataset.uiOrigLabel = origText;
        clearTimeout(copyBtn._copyTimer);
        try {
          if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
            throw new Error("clipboard_unavailable");
          }
          await navigator.clipboard.writeText(cmdText);
          copyBtn.classList.add("is-copied");
          labelEl.textContent = "已复制 ✓";
          showToast("已复制登录命令，请在 AstrBot 目录终端运行", "ok");
        } catch {
          if (codeEl && window.getSelection && document.createRange) {
            const range = document.createRange();
            range.selectNodeContents(codeEl);
            const sel = window.getSelection();
            sel?.removeAllRanges();
            sel?.addRange(range);
          }
          copyBtn.classList.remove("is-copied");
          labelEl.textContent = "已全选，请 Ctrl+C";
          showToast("剪贴板不可用，已全选命令请按 Ctrl+C 复制", "warn");
        }
        copyBtn._copyTimer = setTimeout(() => {
          copyBtn.classList.remove("is-copied");
          labelEl.textContent = origText;
        }, 1800);
        return;
      }

      // 2. 抖音刷片记录详情展开/收起
      const dyToggle = event.target.closest("[data-ui-toggle-dy]");
      if (dyToggle) {
        const entry = dyToggle.closest(".watch-entry");
        const detail = entry?.querySelector(".watch-detail");
        if (!detail) return;
        const open = entry.classList.toggle("is-open");
        detail.hidden = !open;
        dyToggle.setAttribute("aria-expanded", String(open));
      }
    });

    // ── 重看缓存内联二次确认（data-ui-*）──
    document.addEventListener("click", (event) => {
      const armBtn = event.target.closest("[data-ui-cache-arm]");
      if (armBtn && !armBtn.disabled) {
        const card = $("mediaCacheCard");
        const box = card?.querySelector("[data-ui-cache-confirm]");
        const q = card?.querySelector("[data-ui-cache-question]");
        const cancelBtn = card?.querySelector("[data-ui-cache-cancel]");
        const count = Number(armBtn.dataset.uiCacheCount || 0);
        if (q) {
          q.textContent = count > 0
            ? `确认清空全部 ${count} 条重看缓存？仅清空追问用的视频分段索引，不影响数据库、登录态与历史记录。`
            : "确认清空全部重看缓存？不影响数据库、登录态与历史记录。";
        }
        if (box) box.hidden = false;
        armBtn.disabled = true;
        cancelBtn?.focus();
        return;
      }

      const cancelBtn = event.target.closest("[data-ui-cache-cancel]");
      if (cancelBtn) {
        const card = $("mediaCacheCard");
        const box = card?.querySelector("[data-ui-cache-confirm]");
        const arm = card?.querySelector("[data-ui-cache-arm]");
        if (box) box.hidden = true;
        if (arm) {
          arm.disabled = Number(arm.dataset.uiCacheCount || 0) <= 0;
          arm.focus();
        }
      }
    });

    // ── 顶栏清空重看缓存 → 内联确认 ──
    document.addEventListener("click", (event) => {
      // 顶栏「清空重看缓存」：滚到媒体页重看缓存区，展开内联二次确认（真正清空仍需点「确认清空」）
      const jump = event.target.closest("[data-ui-cache-jump]");
      if (!jump) return;
      const arm = $("mediaCacheCard")?.querySelector("[data-ui-cache-arm]");
      if (!arm || arm.disabled) {
        showToast("当前没有可清空的重看缓存");
        return;
      }
      arm.click();
      $("mdCacheConfirm")?.scrollIntoView({ block: "center", behavior: "smooth" });
    });

    bindNovelEvents();
  }

  /* ───────────────────── Stage 7: Novel & Short-Essay Shelf ───────────────────── */

  const NOVEL_DISABLED_HINT = "小说阅读总开关当前已关闭，请先在 AstrBot 插件配置中开启";

  function novelStepFailText(reason, fallback = "本次未能推进阅读，请稍后再试") {
    const r = String(reason || "").trim();
    if (!r) return fallback;
    if (r === "all_seeds_read") return "内置公版短篇已全部读完";
    if (r === "buddy_sneak_cap") return "共读防剧透已达上限（最多比主人多看 1 章），请先同步主人进度再续读";
    if (r === "no_more_chapters") return "已经读到最新章节啦";
    if (r === "llm_unavailable") return "阅读模型暂不可用，请稍后再试";
    if (r === "focus_lease_lost") return "当前专注租约已释放，本次阅读未写入，请稍后重试";
    if (r === "empty_short") return "短篇正文为空，未能完成阅读";
    if (r === "status_changed") return "书籍状态已变更，本次未继续阅读";
    if (r === "status=finished") return "本书已经读完啦";
    if (r === "status=shelved") return "本书当前已搁置，请先续读后再推进";
    if (r.startsWith("source_broken")) {
      const detail = r.includes(":") ? r.slice(r.indexOf(":") + 1).trim() : "";
      const map = {
        too_short: "正文过短或空章",
        garbled: "正文乱码比例过高",
        hijacked_ad: "疑似广告或域名劫持页",
        review_page: "疑似书评页",
        truncated_toc: "目录缺失前面章节",
        empty: "未拉取到正文",
        timeout: "抓取超时",
        source_cooled_down: "当前书源冷却中",
        chapter_fetch_failed: "章节抓取失败",
      };
      const label = Object.hasOwn(map, detail) ? map[detail] : (detail || "书源异常");
      return `书源异常（${label}），未能推进阅读`;
    }
    return `${fallback}（${r}）`;
  }

  function disarmNovelDelete() {
    if (state.novelDeleteTimer) {
      clearTimeout(state.novelDeleteTimer);
      state.novelDeleteTimer = null;
    }
    state.novelDeleteArm = "";
    document.querySelectorAll('#novelShelfList [data-novel-act="delete"].btn-danger-solid').forEach((el) => {
      el.textContent = "删除";
      el.classList.remove("btn-danger-solid");
      el.classList.add("btn-danger-ghost");
    });
  }

  async function runNovelGuarded(busyKey, btn, fn) {
    if (state.novelBusyKeys.has(busyKey)) return;
    state.novelBusyKeys.add(busyKey);
    const wasDisabled = Boolean(btn?.disabled);
    if (btn) btn.disabled = true;
    try {
      return await fn();
    } finally {
      state.novelBusyKeys.delete(busyKey);
      if (btn && btn.isConnected) {
        btn.disabled = wasDisabled || (btn.id === "btnNovelReadSeed" && state.novelEnabled === false);
      }
    }
  }

  async function loadNovelStage() {
    const ticket = ++state.novelStageRequest;
    const status = $("selNovelStatus")?.value || "";
    const mode = $("selNovelMode")?.value || "";
    const params = {};
    if (status) params.status = status;
    if (mode) params.mode = mode;
    const [shelf, srcStatus] = await Promise.all([
      apiGet("novel/shelf", params),
      apiGet("novel/sources/status").catch(() => null),
    ]);
    if (ticket !== state.novelStageRequest) return;
    if (state.novelDeleteArm && !(shelf?.books || []).some((b) => b.book_id === state.novelDeleteArm)) {
      disarmNovelDelete();
    }
    renderNovelStatus(shelf, srcStatus);
    renderNovelShelf(shelf);
  }

  function renderNovelStatus(shelf, srcStatus) {
    const pills = $("novelSourcePills");
    const quota = $("novelQuotaMeta");
    const novelEnabled = shelf?.enabled !== false;
    state.novelEnabled = novelEnabled;
    const seedBtn = $("btnNovelReadSeed");
    if (seedBtn) {
      seedBtn.disabled = !novelEnabled;
      seedBtn.title = novelEnabled ? "" : NOVEL_DISABLED_HINT;
    }
    if (pills) {
      const rOk = Boolean(srcStatus?.reader?.ok);
      const staticCnt = num(srcStatus?.static_source_count);
      const allCnt = num(srcStatus?.all_clean_source_count);
      const cooling = num(srcStatus?.health?.cooling);
      const stateLabel = !novelEnabled ? "小说总开关已关" : shelf?.auto_enabled ? "后台追书已开" : "后台追书待开";
      pills.innerHTML = `
        <span class="status-pill"><span class="dot ${rOk ? "is-ok" : "is-warn"}"></span><span>Reader ${rOk ? "在线" : "离线（降级静态源）"}</span></span>
        <span class="status-pill tnum">纯静态源 ${staticCnt} · 全量干净源 ${allCnt}${cooling ? ` · 冷却 ${cooling}` : ""}</span>
        <span class="status-pill">${stateLabel}</span>
      `;
    }
    if (quota && shelf) {
      quota.textContent = `今日已读 ${num(shelf.daily_chapters_used)}/${num(shelf.daily_chapter_limit, 6)} 章 · 本周短篇 ${num(shelf.weekly_shorts_used)}/${num(shelf.weekly_short_limit, 2)} 篇`;
    }
  }

  function renderNovelShelf(shelf) {
    const list = $("novelShelfList");
    const count = $("novelShelfCount");
    const novelEnabled = shelf?.enabled !== false;
    const books = shelf?.books || [];
    if (count) count.textContent = `${books.length} 本`;
    if (!list) return;
    if (!books.length) {
      list.innerHTML = `<div class="empty-state"><p>书架还是空的，可以上传 .txt / .md / .epub、搜索在线书源，或点右上角读一篇公版短篇。</p></div>`;
      return;
    }
    const statusLabel = { reading: "在读", finished: "已读完", shelved: "已搁置" };
    list.innerHTML = books.map((b) => {
      const safeIdx = b.visible_chapter_idx !== undefined ? num(b.visible_chapter_idx) : num(b.reader_chapter_idx);
      const safeNotes = (b.recent_notes || []).filter((n) => b.mode !== "buddy" || num(n.chapter_idx) <= safeIdx);
      const notesHtml = safeNotes.map((n) => {
        const delta = num(n.favor_delta);
        return `
        <div class="novel-note-item">
          <div><strong>第${num(n.chapter_idx)}章 ${esc(n.chapter_title || "")}</strong>（好感 ${delta > 0 ? "+" + delta : delta}）：${esc(n.note_text || "")}</div>
          ${n.quote_text ? `<div class="novel-note-quote">「${esc(n.quote_text)}」</div>` : ""}
        </div>
      `;
      }).join("");
      const showImpression = Boolean(b.impression_text) && (b.mode !== "buddy" || num(b.impression_chapter_idx) <= safeIdx);
      const buddyCtrl = b.mode === "buddy" ? `
        <label class="section-meta">主人进度
          <input class="input-inline novel-progress-input tnum" type="number" min="0" max="${Math.max(1, num(b.total_chapters))}" value="${num(b.user_chapter_idx)}" data-novel-prog="${esc(b.book_id)}" />
        </label>
        <button class="btn btn-sm" type="button" data-novel-act="sync" data-book-id="${esc(b.book_id)}">同步进度</button>
      ` : "";
      const armed = state.novelDeleteArm === b.book_id;
      return `
        <article class="novel-card">
          <div class="novel-card-head">
            <div>
              <div class="novel-card-title">《${esc(b.title)}》${b.author ? ` <span class="section-meta">${esc(b.author)}</span>` : ""}</div>
              <div class="novel-badges">
                <span class="pill pill-muted">${b.kind === "short" ? "短篇/散文" : "长篇"}</span>
                <span class="pill ${b.mode === "buddy" ? "pill-ocean" : "pill-muted"}">${b.mode === "buddy" ? "共读防剧透" : "自读"}</span>
                <span class="pill ${b.status === "reading" ? "pill-ok" : b.status === "shelved" ? "pill-warn" : "pill-muted"}">${Object.hasOwn(statusLabel, b.status) ? statusLabel[b.status] : esc(b.status)}</span>
                <span class="pill pill-muted tnum">可见进度 ${safeIdx}/${num(b.total_chapters)} 章 · 好感 ${num(b.favor_score)}</span>
                ${b.sneaked_ahead ? `<span class="pill pill-warn">偷跑+1章（防剧透已隐藏）</span>` : ""}
                ${b.famous ? `<span class="pill pill-tieba">知名作</span>` : ""}
                ${b.companion_synced ? `<span class="pill pill-ok">已同步陪伴</span>` : ""}
              </div>
            </div>
            <div class="novel-card-actions">
              ${buddyCtrl}
              <button class="btn btn-sm" type="button" data-novel-act="step" data-book-id="${esc(b.book_id)}" ${(!novelEnabled || b.status !== "reading") ? "disabled" : ""} ${!novelEnabled ? `title="${esc(NOVEL_DISABLED_HINT)}"` : ""}>推进一节</button>
              <button class="btn btn-ghost btn-sm" type="button" data-novel-act="toggle-mode" data-book-id="${esc(b.book_id)}" data-cur="${esc(b.mode)}">${b.mode === "buddy" ? "转自读" : "转共读"}</button>
              <button class="btn btn-ghost btn-sm" type="button" data-novel-act="toggle-famous" data-book-id="${esc(b.book_id)}" data-cur="${b.famous ? "1" : "0"}">${b.famous ? "取消知名" : "标知名"}</button>
              <button class="btn btn-ghost btn-sm" type="button" data-novel-act="toggle-status" data-book-id="${esc(b.book_id)}" data-cur="${esc(b.status)}">${b.status === "reading" ? "搁置" : "续读"}</button>
              <button class="btn ${armed ? "btn-danger-solid" : "btn-danger-ghost"} btn-sm" type="button" data-novel-act="delete" data-book-id="${esc(b.book_id)}" data-book-title="${esc(b.title)}">${armed ? "确认删除" : "删除"}</button>
            </div>
          </div>
          ${showImpression ? `<div class="novel-impression"><strong>整体印象（至第${num(b.impression_chapter_idx)}章）：</strong>${esc(b.impression_text)}</div>` : ""}
          ${notesHtml ? `<div class="novel-notes-list">${notesHtml}</div>` : `<div class="section-meta">${b.sneaked_ahead ? "偷跑章节笔记已隐藏，同步主人进度后解锁。" : "暂无小本本笔记，点「推进一节」开始翻页。"}</div>`}
        </article>
      `;
    }).join("");
  }

  function bindNovelEvents() {
    $("btnNovelRefresh")?.addEventListener("click", () => loadNovelStage().catch(showLoadError));
    $("selNovelStatus")?.addEventListener("change", () => loadNovelStage().catch(showLoadError));
    $("selNovelMode")?.addEventListener("change", () => loadNovelStage().catch(showLoadError));

    $("btnNovelReadSeed")?.addEventListener("click", async (event) => {
      if (state.novelEnabled === false) {
        return showToast(NOVEL_DISABLED_HINT, "warn");
      }
      await runNovelGuarded("seed", event.currentTarget, async () => {
        try {
          showToast("正在翻阅公版短篇…");
          const res = await apiPost("novel/step", { seed: true });
          if (res.done) {
            showToast("读完一篇公版短篇并记入小本本");
          } else {
            const reason = res.reason || res.result?.reason || "";
            const msg = res.message || novelStepFailText(reason, "暂无未读短篇");
            showToast(msg, "warn");
          }
          await loadNovelStage();
        } catch (err) {
          showToast(err.message || "阅读失败", "warn");
        }
      });
    });

    $("btnNovelUpload")?.addEventListener("click", async (event) => {
      const file = $("inpNovelFile")?.files?.[0];
      if (!file) return showToast("请先选择 .txt / .md / .epub 文件", "warn");
      if (!/\.(txt|md|markdown|epub)$/i.test(file.name || "")) {
        return showToast("仅支持 .txt / .md / .epub 文件", "warn");
      }
      if (!file.size || file.size > 25 * 1024 * 1024) {
        return showToast("文件大小必须在 1 字节至 25 MiB 之间", "warn");
      }
      await runNovelGuarded("upload", event.currentTarget, async () => {
        try {
          const buf = await file.arrayBuffer();
          let binary = "";
          const bytes = new Uint8Array(buf);
          const chunk = 0x8000;
          for (let i = 0; i < bytes.length; i += chunk) {
            binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
          }
          const b64 = btoa(binary);
          await apiPost("novel/upload", {
            filename: file.name,
            content_b64: b64,
            title: $("inpNovelTitle")?.value?.trim() || "",
            mode: $("selNovelUploadMode")?.value || "solo",
          });
          if ($("inpNovelFile")) $("inpNovelFile").value = "";
          if ($("inpNovelTitle")) $("inpNovelTitle").value = "";
          showToast("已导入书架");
          await loadNovelStage();
        } catch (err) {
          showToast(err.message || "导入失败", "warn");
        }
      });
    });

    $("btnNovelSearch")?.addEventListener("click", async (event) => {
      const kw = $("inpNovelSearch")?.value?.trim() || "";
      if (!kw) return showToast("请输入书名或作者关键词", "warn");
      await runNovelGuarded("search", event.currentTarget, async () => {
        const box = $("novelSearchResults");
        if (box) box.innerHTML = `<div class="section-meta">搜索中…</div>`;
        try {
          const res = await apiPost("novel/search", { keyword: kw, limit: 10 });
          const items = res.items || [];
          if (!box) return;
          if (!items.length) {
            box.innerHTML = `<div class="section-meta">未在当前可用书源搜到结果（引擎：${esc(res.engine || "none")}）</div>`;
            return;
          }
          state._novelSearchCache = items;
          box.innerHTML = items.map((it, idx) => `
            <div class="novel-search-item">
              <div>
                <strong>《${esc(it.title)}》</strong> <span class="section-meta">${esc(it.author || "未知作者")} · ${esc(it.source_name || it.engine)}</span>
              </div>
              <div class="novel-card-actions">
                <button class="btn btn-sm" type="button" data-novel-add="${idx}" data-mode="solo">自读入架</button>
                <button class="btn btn-ghost btn-sm" type="button" data-novel-add="${idx}" data-mode="buddy">共读入架</button>
              </div>
            </div>
          `).join("");
        } catch (err) {
          if (box) box.innerHTML = `<div class="section-meta">${esc(err.message || "搜索失败")}</div>`;
        }
      });
    });

    $("stageNovel")?.addEventListener("click", async (event) => {
      const addBtn = event.target.closest("[data-novel-add]");
      if (addBtn) {
        if (state.novelDeleteArm) disarmNovelDelete();
        const idx = Number(addBtn.dataset.novelAdd);
        const item = (state._novelSearchCache || [])[idx];
        if (!item) return;
        await runNovelGuarded(`add:${idx}:${addBtn.dataset.mode || "solo"}`, addBtn, async () => {
          try {
            await apiPost("novel/add_online", { ...item, mode: addBtn.dataset.mode || "solo" });
            showToast(`已将《${item.title}》加入书架`);
            await loadNovelStage();
          } catch (err) {
            showToast(err.message || "加入书架失败", "warn");
          }
        });
        return;
      }
      const actBtn = event.target.closest("[data-novel-act]");
      if (!actBtn) return;
      const act = actBtn.dataset.novelAct;
      const bookId = actBtn.dataset.bookId;
      if (!bookId) return;

      if (act === "delete" && state.novelDeleteArm !== bookId) {
        disarmNovelDelete();
        state.novelDeleteArm = bookId;
        actBtn.textContent = "确认删除";
        actBtn.classList.remove("btn-danger-ghost");
        actBtn.classList.add("btn-danger-solid");
        const title = actBtn.dataset.bookTitle || "该书";
        showToast(`再次点击「确认删除」将从书架移除《${title}》`, "warn");
        state.novelDeleteTimer = setTimeout(() => {
          if (state.novelDeleteArm === bookId) {
            disarmNovelDelete();
          }
        }, 6000);
        return;
      }

      if (act === "delete") {
        disarmNovelDelete();
      } else if (state.novelDeleteArm) {
        disarmNovelDelete();
      }

      await runNovelGuarded(`${act}:${bookId}`, actBtn, async () => {
        try {
          if (act === "step") {
            if (state.novelEnabled === false) {
              return showToast(NOVEL_DISABLED_HINT, "warn");
            }
            showToast("正在翻阅下一节…");
            const res = await apiPost("novel/step", { book_id: bookId, max_chapters: 1 });
            const r = res.result || {};
            const readCount = num(r.read_chapters);
            if (readCount <= 0) {
              showToast(novelStepFailText(r.reason, "本次未能推进阅读，请稍后再试"), "warn");
            } else {
              showToast(`本次阅读 ${readCount} 章`);
            }
          } else if (act === "sync") {
            const inp = document.querySelector(`[data-novel-prog="${cssEsc(bookId)}"]`);
            await apiPost("novel/update", { book_id: bookId, user_chapter_idx: Number(inp?.value || 0), mode: "buddy" });
            showToast("已同步主人阅读进度");
          } else if (act === "toggle-mode") {
            await apiPost("novel/update", { book_id: bookId, mode: actBtn.dataset.cur === "buddy" ? "solo" : "buddy" });
          } else if (act === "toggle-famous") {
            await apiPost("novel/update", { book_id: bookId, famous: actBtn.dataset.cur !== "1" });
          } else if (act === "toggle-status") {
            await apiPost("novel/update", { book_id: bookId, status: actBtn.dataset.cur === "reading" ? "shelved" : "reading" });
          } else if (act === "delete") {
            await apiPost("novel/delete", { book_id: bookId });
            showToast("已从书架移除");
          }
          await loadNovelStage();
        } catch (err) {
          disarmNovelDelete();
          showToast(err.message || "操作失败", "warn");
        }
      });
    });
  }

  /* ───────────────────── Boot ───────────────────── */

  function initControls() {
    const hints = {
      inpWatchSearch: "搜标题、BV或感想", inpWatchRef: "BV号或B站链接", inpWatchNote: "附一句叮嘱（可选）",
      inpTiebaSearch: "搜吧名、标题或原话", inpDigestSearch: "搜吧名、标题或见闻", inpPeerSearch: "搜昵称、贴吧或印象",
      dySearch: "搜标题、作者或感想", mediaSearch: "搜标题、来源或域名",
      postTitleInput: "标题（最多31字）", postContentInput: "写点想跟吧友聊的",
    };
    for (const [id, hint] of Object.entries(hints)) {
      const field = $(id);
      field.title ||= field.placeholder;
      field.placeholder = hint;
    }
    document.querySelectorAll(".diag-arrow").forEach((el) => el.replaceChildren());
    document.querySelectorAll(".switcher, .settings-nav, .health-strip").forEach((el) => el.classList.add("scroll-fade"));
  }

  async function boot() {
    initControls();
    updateThemeIcon();
    bindEvents();
    renderTopbar();

    const bridge = getBridge();
    if (bridge && typeof bridge.ready === "function") {
      await Promise.race([bridge.ready(), new Promise((resolve) => setTimeout(resolve, 1500))]);
    }
    if (!bridge && !canUseDirectHttp()) {
      $("offlineNote").hidden = false;
      $("btnSettings").disabled = true;
      $("btnFavorites").disabled = true;
      $("topbarContext").hidden = true;
      document.querySelector(".app-shell").hidden = true;
      document.querySelector(".switcher").hidden = true;
      return;
    }
    await loadActiveStage().catch(showLoadError);

    // Keep 24h clock hand, runtime pulse & novel stage fresh every minute
    state.clockTickTimer = setInterval(() => {
      if (document.hidden) return;
      if (state.stage === "overview") {
        loadOverview().catch(() => {});
        loadToday().catch(() => {});
        loadRuntimePulse().catch(() => {});
      } else if (state.stage === "novel") {
        if (
          state.novelBusyKeys.size > 0
          || state.novelDeleteArm
          || document.activeElement?.matches?.("[data-novel-prog]")
        ) {
          return;
        }
        loadNovelStage().catch(() => {});
      }
    }, 60000);
  }

  boot();
})();

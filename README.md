<div align="center">

# Media Surf · 媒体冲浪工作台

用 AstrBot 读图文、看视频、按时间追问，也可以让它按作息浏览社区，挑选值得分享的内容。

[![AstrBot 4.30+](https://img.shields.io/badge/AstrBot-4.30%2B-5865F2)](https://github.com/AstrBotDevs/AstrBot)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB)](https://www.python.org/)
[![Release v3.5.0](https://img.shields.io/badge/Release-v3.5.0-16865B)](https://github.com/slimelu/astrbot_plugin_media_surf/tree/v3.5.0)
[![MIT](https://img.shields.io/badge/License-MIT-CA8214)](LICENSE)

[核心亮点](#核心亮点一览) · [系统架构](#系统架构) · [快速安装与配置](#快速安装与配置) · [安全边界](#安全与隐私边界) · [FAQ](#常见问题-faq)

</div>

> 新安装默认开启链接与媒体解析。主人私聊文档、定时浏览、跨吧漫游、社区互动、主动分享和付费精看均默认关闭，扫码登录不会开启这些功能。

## 核心亮点一览

### 1. 13 个平台的图文与视频理解

支持 B 站、抖音、小红书、快手、视频号、公众号、微博、知乎、贴吧、YouTube（含 Shorts）、TikTok、X（Twitter）和 Reddit。除分享链接外，还能处理卡片、聊天原生视频、合并转发中的公开视频链接，用 `/读图` 阅读网页长图，或从 RSS 获取文章摘要。

**三层视频路由**会根据模型能力、片源和大小选择可用路径。

| 层级 | 模型能看到或听到什么 |
| --- | --- |
| L1 原生直传 | 网关明确支持视频输入且文件符合限制时，直接提交视频。 |
| L2 音画对齐 | 不超过 5 分钟的短片可将 32 kbps 单声道原声与关键帧一起送入兼容模型。长片按场景突变选帧，把故事板与字幕或转写时间轴对齐。B 站还可参考弹幕高能峰，取帧困难时可用 `videoshot` 雪碧图兜底。 |
| L3 文本 | 使用已有字幕、转写、正文、OCR 结果和元数据，缺失的画面细节无法确认。 |

**精查、复看与后台接力**　优先选用可用的 720p 片源。可以先看 B 站章节和弹幕高能峰，再问「02:15 那张表写了什么」，或按原视频时间重看并重听指定片段（单次最多 60 秒；单轮预算群聊最多 6 段/360 秒、私聊最多 10 段/600 秒）。群聊或私聊遇到耗时较长的复看片段时，会自动转入后台精看，不卡当前回复，看完且会话条件允许时再自然补充。每个会话保留最近 8 条讨论记录，群内公开内容可以接着聊，受限素材按发送者隔离。客观媒体证据通过 LRU 缓存跨会话复用 6 小时。

**按需原生精看**　独立的付费路径由 `discussion.enable_native_video_api` 控制，默认关闭。启用前请确认 OpenAI 提供商和模型支持视频读取，并将 FFmpeg、FFprobe 加入 PATH。主人在私聊或获准群聊明确要求精看时，插件会向接口上传视频。`discussion.native_video_daily_limit` 默认每天 20 次，按北京时间计数，设为 0 表示不限次。

**同轮首回**　视频和慢工具共用 `AckSession`，默认等待 2.5 秒（`discussion.video_ack_delay_ms` 为 2500），同轮最多发一次，视频缓存命中时跳过。慢路径并行用标题、UP 主、时长和简介等纯文本拟一句短回复，不为首回下载封面。已发送的内容只临时提示主模型衔接，不写入对话历史，也不改动 KV 缓存的公共前缀。

### 2. 自主网上冲浪与 `gemini-decision-2` 决策漏斗

| 来源 | 浏览方式 |
| --- | --- |
| B 站 | 推荐、关注、搜索和热门四路轮换，先批量筛选再观看候选。可选开启「连续观看」（路线 D），在空闲时段分段连续看长视频并自动管好书签续看、每日/七天额度预算与缓存上限；接入陪伴插件时还能联动日程，看到诱人美食时顺手更新下一餐计划。 |
| 抖音 | 通过独立浏览器登录，按清醒时段低频浏览。每天 1～6 轮，每轮 1～8 条，轮次间隔独立设置，并优化了视频流码率选择与评分标尺。 |
| 小红书 | 默认关闭，需本机登录。按配额定时浏览首页与搜索关键词（留空则自动决定探索词），经评分筛选后精选私聊分享（每天最多 1 条，受全局配额与免打扰约束）。 |
| 贴吧 | 定点浏览常逛吧，新增「只逛不发名单」（`READ_ONLY_BARS`）支持匿名纯读帖；可另开跨吧漫游与发帖成稿复审。吧规无法确认就跳过互动，漫游不发图、不开新帖、不自动关注或签到。 |
| 热榜简报 | 汇集知乎、微博、抖音热榜与自定义 RSS。支持条件请求的来源返回 HTTP 304 时复用上次内容。抖音有效榜单缓存 1 小时，空榜或请求失败只缓存 5 分钟，到期后可重新抓取。工作台显示实际收到的 HTTP 状态码及错误分类。 |

**先筛选，再复评**　统一各平台 1～10 分评分标尺，默认尝试用 `gemini-decision-2` 的 Decisions API 返回选项和概率（支持多凭据容灾回退），无需生成正文（输出 Token 可为 0）。预筛可用低清图，多模态早停跳过的候选不扣看片配额。没有可用凭据时回退到文本模型。观看评分只用于筛选，分享或互动前还要独立复评，将外部标题、帖子和评论作为不可信数据隔离。

**分享节奏**　各来源共用 ShareGate，默认每天最多 4 条，间隔至少 55 分钟，支持渠道路由控制（如仅 QQ 分享）与近 48 小时同主题去重，23:00–08:30 免打扰。来源自身的配额也会生效。将 `share_gate.daily_limit` 设为 0 可暂停主动分享。

**回看简报**　主人私聊发送 `/简报` 查看今日内容。工作台可按日期回看近 30 天归档、查看来源健康度、在线试抓 RSS 和导入预设订阅包。

### 3. 私聊与公网人设分层

私聊讨论和推荐可沿用会话人设。B 站评论、贴吧回复等公开发言单独读取 `public_persona.mode`，私密日记不进入公开互动提示词。

| 模式 | 公开发言可用的信息 |
| --- | --- |
| 仅角色名（默认，`name`） | 只使用角色名和中性口吻。 |
| AstrBot 人设（`host`） | 选择适合公开使用的人设，留空跟随全局默认人设。 |
| 自定义（`custom`） | 在 `public_persona.custom_prompt` 独立编写，最多 2000 字。 |

可配合隐私词过滤。启用公开互动前，请检查选用的人设是否含有私人称呼或背景信息。

### 4. 「安静的仪表台」独立 WebUI

原生前端无需外部 CDN，支持浅色、深色主题和窄屏布局。各页外链旁提供「复制链接」，方便在受限的宿主窗口中使用。

| 主签 | 常用操作 |
| --- | --- |
| 冲浪总览 | 查看今日分享配额、冷却倒计时和跳过原因，管理跨平台收藏与快捷设置。 |
| B站冲浪 | 扫码登录，查看评分、分 P 详情和待看清单，分别管理互动权限。 |
| 贴吧冲浪 | 管理常逛吧与漫游候选，点击吧名访问原吧，屏蔽候选或转为常逛吧。拒收记录展示脱敏原因。 |
| 抖音冲浪 | 扫码登录，检查登录状态，调整轮次和间隔，回看浏览记录与高分内容。 |
| 媒体解析 | 筛选解析记录，查看模型路由，运行 Doctor 环境自检与白名单临时文件清理。 |
| 热榜简报 | 回看归档，检查抖音热榜等来源的状态、错误和 304 命中情况，试抓 RSS。 |

## 系统架构

```mermaid
flowchart LR
    A["聊天消息"] --> B["缓存查询与 AckSession 首回"]
    B --> C["并行取证与三层视频路由"]
    B -->|命中| D["会话回答与追问"]
    C --> D
    E["定时浏览与简报"] --> F["gemini-decision-2 或文本预筛"]
    F --> C
    C --> G["分享与互动独立复评"]
    G --> H["ShareGate 主动分享门控"]
    G --> I["社区互动权限与吧规检查"]
    D -.-> J["WebUI 仪表台"]
    H -.-> J
    I -.-> J
```

## 快速安装与配置

### 安装

在 AstrBot 插件市场搜索 `astrbot_plugin_media_surf` 一键安装，或在插件管理页通过[仓库地址](https://github.com/slimelu/astrbot_plugin_media_surf)安装。手动安装时，在 AstrBot 根目录使用宿主的 Python 环境执行以下命令，然后在插件管理页加载插件。

```bash
git clone https://github.com/slimelu/astrbot_plugin_media_surf.git data/plugins/astrbot_plugin_media_surf
python -m pip install -r data/plugins/astrbot_plugin_media_surf/requirements.txt
```

| 环境 | 用途 |
| --- | --- |
| AstrBot 4.30+、Python 3.11+ | 必需。基础依赖见 [requirements.txt](requirements.txt)。 |
| FFmpeg、FFprobe | 普通抽帧优先使用系统 FFmpeg，也可回退到 imageio-ffmpeg。付费精看需两个命令都在 PATH 中。 |
| Playwright、psutil、Chromium | 抖音浏览器登录与巡航按需安装。依次执行 `python -m pip install playwright psutil` 和 `python -m playwright install chromium`。 |
| curl_cffi | 部分公众号页面可选，执行 `python -m pip install curl_cffi`。 |

### 从一条链接开始

1. 在 AstrBot 配好常用模型，发一条公开 B 站链接或公众号文章，在「冲浪工作台 → 媒体解析」查看结果。`general.video_visual_provider_id` 留空时依次尝试宿主识图模型、当前会话模型和默认模型。
2. 如果其他插件也会回复同一链接，在「链接解析与附件 → 跳过这些平台」设置 `discussion.disabled_platforms`。
3. 需要主人指令或主动分享时，在 `access.owner_qq_umo`（QQ 或其他平台）或 `access.owner_wechat_umo`（微信）填入完整私聊会话标识。私聊机器人发 `/sid` 即可复制填入。按需登录对应平台，再分别开启浏览、互动或分享。
4. 抖音排程可在工作台调整。下表是每日上限，清醒时段不足时实际轮数会减少。

| 配置键 | 范围 | 默认值 |
| --- | --- | --- |
| `douyin_surf.rounds_per_day` | 1～6 轮/天 | 2 |
| `douyin_surf.per_round_limit` | 1～8 条/轮 | 3 |
| `douyin_surf.min_gap_minutes` | 30～720 分钟 | 150 |

### 常用指令

前缀跟随 AstrBot 设置。时间戳追问直接用自然语言，例如「回看刚才视频 01:10 到 01:30」。

| 指令 | 用途 |
| --- | --- |
| `/读图 <图片链接>` | 阅读公开图片或长图。 |
| `/简报` | 主人私聊查看今日简报，也可用 `/早报`、`/热榜`、`/新闻`。 |
| `/B站登录`、`/B站登出` | 扫码登录或退出 B 站账号。 |
| `/tieba`、`/tieba 登录` | 主人查看贴吧状态或发起扫码登录。 |

### 可选联动

- `astrbot_plugin_private_companion` 可提供作息、忙闲与日程联动（支持 B 站看美食看馋后自然微调下一餐安排），并接管聊天视频与后台复看接力。贴吧默认不读取其数据。需要联动时，分别用环境变量 `MEDIA_SURF_COMPANION_DB` 和 `MEDIA_SURF_COMPANION_RUNTIME` 指定新闻库文件和绘图运行目录的绝对路径。
- `astrbot_plugin_memory_companion` 可接收冲浪精选，供后续对话回顾。
- `meme_manager` 可管理贴吧互动表情包，跨吧漫游仍不发图。
- 读取主人私聊文档需接入兼容的 MarkItDown 工具、配置主人会话并开启 `discussion.enable_owner_documents`。

### 旧版离线迁移

新安装可跳过。迁移旧媒体、B 站或贴吧插件前，备份数据和配置，停止新旧插件写入。在 AstrBot 根目录运行 [迁移工具](tools/migrate.py)，先使用独立的演练目录。

```bash
python data/plugins/astrbot_plugin_media_surf/tools/migrate.py --host-data data --destination migration-check/media --target-config migration-check/media_config.json --dry-run
```

确认结果后去掉 `--dry-run`，将目标目录改为 `data/plugin_data/astrbot_plugin_media_surf`，配置文件改为 `data/config/astrbot_plugin_media_surf_config.json`。演练副本也可能含登录资料，请妥善保管。

## 安全与隐私边界

1. **登录与转写**　限制对插件数据目录及备份的访问。小红书优先匿名读取，Windows 通过 DPAPI 保存登录态加密备份，其他系统仅在内存保留该登录态。必剪云转写默认关闭。开启后，缺少字幕时可能将视频音频上传至必剪，请确认有权外传后再启用 `summary.enable_bcut`。
2. **公私隔离**　公开发言使用单独的人设策略，私密日记不进入公网提示词。会话讨论和重看引用隔离，工作台仅向可信管理员开放。
3. **外部内容与吧规**　识别到提示词注入时否决分享。跨吧漫游默认关闭（`tieba_dive.ENABLE_ROAM`），无法确认吧规时禁止互动。贴吧拒收时过滤凭据、隐私词、链接和邮箱，再记录截短的原因，跳过本次发送。
4. **白名单清理**　仅处理允许的临时媒体路径，避开活跃目录和近期音轨，不清理数据库、配置与登录态。Windows 使用独占句柄检查，其他系统仅统计。
5. **外链与 RSS**　公开链接和 RSS 试抓限制协议、目标地址、重定向与响应大小，阻止访问内网、回环和保留地址，降低 SSRF 风险。
6. **账号风险**　自动浏览、点赞和回复可能触发平台风控，导致限流或封号。请遵守各平台规则，使用者自行承担账号风险。
7. **模型费用**　多模态识别和原生视频分析可能按量计费。付费原生视频默认关闭，启用前请核对模型价格和预算。

## 常见问题 FAQ

<details>
<summary>只有纯文本模型能用吗？</summary>

可以。插件可利用正文、已有字幕、转写和元信息回答。若问题依赖画面中的细节，请配置支持图像输入的模型。

</details>

<details>
<summary>扫码并填写主人会话后，为什么没有自动浏览或推送？</summary>

检查对应来源的浏览与分享开关，再到「冲浪总览」查看配额、冷却、静默时段和跳过原因。每日总上限为 0 时会暂停主动分享。

</details>

<details>
<summary>短视频只看了画面，为什么没有听到声音？</summary>

先在「媒体解析 → Doctor」检查 FFmpeg，再确认片源有音轨、时长不超过 5 分钟，且模型网关支持音画输入。仅支持图文时会尝试结合故事板、字幕或转写，可能无法辨别语气和背景音乐。

</details>

<details>
<summary>群里发抖音链接需要安装 Playwright 吗？</summary>

普通公开分享链接解析无需 Playwright。需要独立浏览器登录和定时巡航时，再安装浏览器依赖并扫码。

</details>

<details>
<summary>YouTube、X、Reddit 或海外 RSS 抓不到怎么办？</summary>

先检查宿主网络。可在 `hot_topics.fallback_proxy` 设置 HTTP、HTTPS 或 SOCKS5 代理，留空时读取 `HTTPS_PROXY` 或 `HTTP_PROXY`。RSS 可在「热榜简报」中试抓，查看具体错误。

</details>

<details>
<summary>工作台里的外链点击没反应怎么办？</summary>

AstrBot 宿主的 iframe 沙箱可能默认限制弹窗。点击链接旁的「复制链接」，再到浏览器粘贴。工作台先调用剪贴板 API，失败后尝试浏览器复制命令。两者均受限时会选中只读输入框中的网址，按提示手动复制即可。

</details>

<details>
<summary><code>gemini-decision-2</code> 是必填的吗？</summary>

可选。`bili_surf.enable_decision_model` 默认开启，配置可用的 Google Gemini API 凭据后会自动尝试零输出 Token 决策。输入仍可能计费。没有可用凭据时回退到常规文本模型，可用 `bili_surf.decision_provider_id` 指定预筛回退模型。

</details>

## 开源协议与致谢

本项目采用 [MIT License](LICENSE)。抖音签名辅助模块的上游版权声明与许可条款见 [NOTICE](media/douyin_surf/signing/NOTICE) 和 [LICENSE](media/douyin_surf/signing/LICENSE)。

感谢 [AstrBot](https://github.com/AstrBotDevs/AstrBot)、yt-dlp、FFmpeg、Playwright 和 Pillow。请仅访问有权使用的内容和账号。

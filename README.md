<div align="center">

# Media Surf · 媒体冲浪工作台

**用 AstrBot 阅读 13 个平台的图文与视频，在 7 大主签工作台统一管理自主冲浪、小说共读与主动分享。**

[![AstrBot](https://img.shields.io/badge/AstrBot-4.30%2B-5865F2?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Release](https://img.shields.io/badge/Release-v3.6.0-10B981?style=flat-square)](https://github.com/slimelu/astrbot_plugin_media_surf/releases)
[![License](https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square)](LICENSE)

[核心亮点](#-核心亮点一览) · [系统架构](#-系统架构) · [快速安装](#-3-分钟快速安装与配置) · [WebUI 预览](#-界面预览) · [安全边界](#-安全与隐私边界) · [FAQ](#-常见问题-faq)

</div>

---

发送分享链接、卡片或视频后，机器人可以结合正文、画面、音轨和字幕回答问题；打开独立 WebUI 工作台，可一站式管理 13 平台解析诊断、定时冲浪、小说书架共读、登录态、分享配额与环境自检。

> **开箱安全设计**：新安装默认仅开启公开链接与媒体解析。必剪第三方转写（`enable_bcut`）、贴吧跨吧漫游（`ENABLE_ROAM`）、主人私聊文档、定时浏览、沉浸追片、小红书巡览、小说书架、社区互动与主动分享均**默认关闭**，扫码登录不会自动开启这些开关。
>
> **普通模型开箱即用**：所有模型配置项均可留空，直接沿用普通 AstrBot OpenAI 兼容文本 / 多模态模型即可稳定运行；本机 Codex 网关仅作可选增强，**非 Codex 环境无需配置，总览页会自动隐藏 Codex 泳道与额度卡片**。

---

## ✨ 核心亮点一览

### 1. 13 个平台的图文和视频解析

支持 B 站、抖音、小红书、快手、视频号、公众号、微博、知乎、贴吧、YouTube（含 Shorts）、TikTok、X（Twitter）和 Reddit。

另支持分享卡片、聊天原生视频、合并转发视频、网页长图（`/读图`）和 RSS。原版宿主可直接处理受信任的临时视频文件和公开媒体链接，合并转发仅读取其中的公开视频链接。
- **短片音画合看，长片分时对齐**：
  - `≤ 5 分钟` 视频在检测到兼容音画网关时支持抽取 **32kbps 单声道原生音轨** 伴随关键帧画面合看；普通仅支持图文的 OpenAI 兼容模型自动走「故事板 + 字幕 / 语音转写」，同样完整理解内容。
  - 长片自动启用 **场景突变关键帧故事板 + 字幕 / 语音转写时间轴对齐**；B 站视频结合高能进度条峰值选帧，超长片提供官方 `videoshot` 雪碧图零下载兜底。
- **跨会话复用 & 局部重看**：同一视频的客观媒体证据支持 **6 小时跨会话 LRU 缓存**，多处讨论不重复下载转码；追问细节时支持 **按秒局部重看**（单次最高 30 秒精细抽帧），重看上下文严格按会话隔离。
- **三层降级路由**：支持可选付费原生视频直传（需显式开启并填写所用网关支持的模型名，留空自动跳过） → **音画双轨 / 故事板 + 字幕** → **纯文本元数据 / 字幕 / OCR** 三层自动回退，普通 AstrBot 模型即可稳定运行。

### 2. 自主网上冲浪与沉浸阅读（6 大来源统一调度）

- **B 站冲浪 & 沉浸追片**：
  - 支持推荐流 / 关注 / 搜索 / 热门定时巡览与结构化观影笔记；
  - 新增 **沉浸追片**（默认关闭）：采用 **早 / 午 / 晚三段释放** 每日配额与兜底上限保护，支持 **书签续看**（默认最多保留 `3` 个书签、有效 `36` 小时）与单视频分段缓冲限容，长视频也能自然分批追完。
- **小红书巡览**：默认关闭，按需本机扫码或独立登录窗口登录后只读首页与可选搜索（每轮 1–2 篇），每日最多私聊分享 1 篇，严格受全局分享门控与免打扰约束。
- **抖音冲浪**：支持独立浏览器低频巡航与单次合并观影评分，**本地浏览器缓存自动限容 48MB**，长期运行不膨胀磁盘。
- **贴吧冲浪（跨吧漫游 + 楼中楼配图）**：支持常驻吧单、只逛不发匿名名单、**跨吧漫游**（默认关闭，每轮最多多逛一吧，观察期与体检通过后才按限额轻互动）及 **楼中楼配图**（支持自绘插画与表情包联动）。
- **热榜简报 & 在线 RSS**：聚合知乎、微博、抖音热榜与自定义 RSS，启用 **HTTP 304 增量复用**、当日话题去重与 **30 天按日归档**；支持 `/简报` 查阅追问、源健康度监测与 WebUI 在线试抓。
- **小说书架（本地入库 + 三层在线源 + 共读防剧透）**：
  - 支持 WebUI 上传或主人私聊附件导入 **`.txt` / `.md` / `.epub`**（自动识别编码与切章）；
  - 在线搜书与追更采用 **本机 `hectorqin/reader`（仅限回环地址） → 纯静态无 JS 干净书源 → 中文维基文库（公版）** 三层策略，并内置离线公版短篇兜底；
  - 支持 **自读** 与 **共读防剧透** 双模式：共读模式下允许最多偷跑 `+1` 章，但聊天上下文、小本本笔记、书架详情章节目录与冲浪余温均严格按主人已读进度截断，绝不剧透未读章节。

### 3. 进程级单专注锁 · 6 源冲浪余温卡 · ShareGate 门控

- **进程级单专注锁（Focus Lease）**：后台各平台定时任务（B 站、抖音、小红书、贴吧、小说阅读）共享进程级单专注租约，同一时刻只专心做一件事并在结束后自然休整，杜绝多任务并发争抢或机械刷屏。
- **6 源冲浪余温卡**：轻量汇总 B 站、贴吧、抖音、小红书、热榜、小说 **6 大来源** 的近期冲浪见闻，在私聊对话时自然带出近期话题余温；共读模式一旦切换或调整进度，超前章节余温即时撤回。
- **ShareGate 统一分享门控**：所有来源共用每日主动分享总上限（默认 `4` 条/天）、**`55` 分钟** 冷却间隔、近 `48` 小时主题去重与免打扰静默时段（默认 `23:00–08:30`）；同时支持与第三方陪伴类插件联动，热聊或忙碌时自动延后不打扰。

### 4. 私聊 / 公网人设分层

- **私聊保持熟人感**：主动推荐与日常讨论自动沿用 AstrBot 当前会话人设与称呼，避免机械播报腔。
- **公网发言三模式护盾**：在 B 站评论、贴吧发帖 / 回复等公开场景，提供三档独立策略切换：
  1. **仅角色名（默认安全）**：只带基础称谓与中性礼貌口吻，彻底隔绝私人设定；
  2. **选用 AstrBot 人设**：按需指定某套公开向人设；
  3. **自定义公网人设**：独立编写 `≤ 2000` 字的公开人设提示词，并可叠加隐私词过滤。

### 5. 「安静的仪表台」独立 WebUI（7 大主签）

- **零外部 CDN，原生轻量**：纯原生前端实现，内置 **浅色 / 深色双主题**，适配桌面端与手机窄屏横向标签栏与抽屉交互；未配置本地 Codex 网关时自动隐藏 Codex 泳道与 7 天额度卡片，界面保持清爽。
- **7 大主签清晰分区**：
  | 主签 | 核心能力 |
  | :--- | :--- |
  | **冲浪总览** | 24h 节律时钟、**沉浸追片 & 冲浪配额卡**（三段释放 / 书签 / 小红书 / 小说状态，Codex 卡按需显隐）、今日热榜与 **今日分享仪**（55 分钟冷却倒计时）、跨平台收藏夹与统一设置抽屉 |
  | **B站冲浪** | 扫码登录、看片评分与音画证据流水、72h 待看单、空间动态、私信与评论公开可见性检查 |
  | **贴吧冲浪** | 扫码登录、发帖与按帖盖楼（含楼中楼配图）、逛吧见闻、画册与常见吧友、常驻吧单 / 跨吧漫游与吧规管理 |
  | **抖音冲浪** | 扫码 / 独立窗口登录引导、暂停恢复、高分刷片记录与分享回执归档 |
  | **媒体解析** | **Doctor 环境自检**、小红书登录态与巡览见闻、13 平台能力矩阵、音画管线诊断、安全临时文件清理与按秒重看缓存管理 |
  | **热榜简报** | 30 天按日归档回看、HTTP 304 命中与源健康监测、RSS 预设包与在线试抓工作台 |
  | **小说书架** | 本地 `.txt/.md/.epub` 入库、Reader / 静态源 / 维基文库搜书与状态监控、公版短篇一键翻阅、自读 / 共读防剧透进度同步与小本本读后感管理 |

---

## 🧭 系统架构

```mermaid
flowchart LR
    subgraph Input["入口与专注调度"]
        M["聊天消息 / 链接 / 卡片 / 附件"]
        S["6 源自主冲浪 (B站沉浸追片 / 小红书 / 抖音 / 贴吧 / 热榜 / 小说)"]
        L["进程级单专注锁 (Focus Lease)"]
    end

    subgraph Core["缓存与并行取证"]
        C["6h 跨会话证据缓存 & HTTP 304 去重"]
        E["并行取证 (元信息 / 字幕 / 抽帧 / 32k音轨 / 雪碧图 / 书稿切章)"]
    end

    subgraph Route["三层模型路由 (普通 AstrBot 模型开箱即用)"]
        R1["L1 可选增强 (付费原生视频 / 本机 Codex 网关)"]
        R2["L2 音画合看 / 故事板 + 字幕时间轴"]
        R3["L3 纯文本正文 / 字幕 / OCR 降级"]
    end

    subgraph Out["门控输出与 7 大主签观测"]
        G["ShareGate 分享门控 (55min冷却 / 48h去重 / 6源余温卡 / 防剧透)"]
        U["独立 WebUI 仪表台 (7大主签 / 收藏 / Doctor)"]
    end

    M --> C
    S --> L --> C
    C --> E
    E --> R1
    R1 -.->|"未配置或超限自动降级"| R2
    R2 -.->|"纯文本模型降级"| R3
    R1 --> G
    R2 --> G
    R3 --> G
    G --> U
    C -.-> U
```

---

## 🚀 3 分钟快速安装与配置

### 方式一：AstrBot 控制台一键安装（推荐）
1. 打开 AstrBot 管理后台 → **插件管理** → **安装插件**。
2. 粘贴仓库地址并点击安装：
   ```text
   https://github.com/slimelu/astrbot_plugin_media_surf
   ```
3. 等待依赖安装完成后重载插件即可。

### 方式二：手动 `git clone` 安装
在 AstrBot 宿主根目录下执行（请使用 AstrBot 对应的 Python 环境）：

```bash
git clone https://github.com/slimelu/astrbot_plugin_media_surf.git data/plugins/astrbot_plugin_media_surf
python -m pip install -r data/plugins/astrbot_plugin_media_surf/requirements.txt
```

重启或重载 AstrBot 后，在插件管理页即可看到 **媒体冲浪工作台**。

### 环境依赖一览

| 依赖项 | 级别 | 用途说明 |
| :--- | :--- | :--- |
| **Python 3.11+ / AstrBot 4.30+** | 必需 | 插件最低要求。实测 [AstrBot 4.30.4](https://pypi.org/project/AstrBot/4.30.4/) 官方包搭配 Python 3.12，安装该宿主版本需要 Python 3.12+ |
| **FFmpeg** | 推荐必需 | 抽帧故事板与 32kbps 音轨处理；优先使用系统 `ffmpeg`，缺失时自动回退内置 `imageio-ffmpeg` |
| **核心 Python 依赖** | 自动安装 | `requirements.txt` 已完整声明 `aiohttp`、`httpx[socks]`、`yt-dlp>=2025.03.31`、`Pillow`、`beautifulsoup4`、`defusedxml`、`lxml`、`cryptography`、`segno` 等，干净环境安装零 `ImportError`；`aiocqhttp`、`openai`、`mcp` 使用 AstrBot 自带版本 |
| **Playwright + Chromium & psutil** | 可选 | 仅开启 **抖音 / 小红书扫码登录与定时巡览** 时需要：`pip install playwright psutil && playwright install chromium` |
| **opencv-python & numpy** | 可选 | 用于 WebUI 浏览器内小红书登录二维码的图像解码与真伪校验：`pip install opencv-python numpy` |
| **curl_cffi** | 可选 | 增强部分公众号与反爬页面的抓取稳定性：`pip install curl_cffi` |
| **网络代理** | 可选 | 访问 YouTube / X / Reddit / 维基文库 / 海外 RSS 时，在配置项 `hot_topics.fallback_proxy` 填入 HTTP / SOCKS5 代理，或使用宿主 `HTTPS_PROXY` 环境变量 |

### 可选联动插件

- 陪伴插件（`astrbot_plugin_private_companion`）可提供作息与忙闲状态、接收小说共读进度同步，并接管聊天视频处理；未安装时插件完全独立降级运行。
- 记忆插件（`astrbot_plugin_memory_companion`）可接收冲浪与阅读高光，供后续对话回顾。
- `meme_manager` 可管理贴吧互动用的表情包；配置生图模型后，还能生成并收藏自绘插画与楼中楼配图。
- 主人文档需另外接入兼容的 MarkItDown 工具，配置主人私聊会话，并显式开启 `discussion.enable_owner_documents`。

### 旧版数据迁移

[`tools/migrate.py`](tools/migrate.py) 用于离线迁移旧 `dsh_media`（含 `astrbot_plugin_dsh_media`）的数据目录与配置，也支持合并旧版 B 站和贴吧两个插件的数据。新安装无需运行。

先备份并停止旧插件及目标插件的写入。在 AstrBot 根目录执行以下命令，将演练结果写入 `data` 目录外的空目录和新配置文件：

```bash
python data/plugins/astrbot_plugin_media_surf/tools/migrate.py --host-data data --destination migration-check/media --target-config migration-check/media_config.json --dry-run
```

确认校验通过后，去掉 `--dry-run`，把两个输出位置分别改为 `data/plugin_data/astrbot_plugin_media_surf` 和 `data/config/astrbot_plugin_media_surf_config.json`。原始数据保留，演练副本也可能含登录资料，请妥善保管。

### 最小配置起步（普通 AstrBot 模型开箱即用）
1. **模型零负担（无需 Codex）**：所有模型字段均可留空——插件默认自动继承 AstrBot 的识图模型与当前会话 / 默认模型；如需把视频视觉理解单独分流到特定多模态模型，填入 `general.video_visual_provider_id` 即可。本机 Codex 网关纯属可选增强，未配置时零影响且自动隐藏相关监控卡。
2. **立即验证**：直接给机器人发一篇公开公众号文章或一条 B 站链接，再打开插件页进入 **冲浪工作台 → 媒体解析** 查看解析证据与 Doctor 状态。
3. **避让同类插件**：若已安装其他平台解析插件，在 **链接解析 → 跳过这些平台** 勾选对应平台即可和平共处。
4. **按需解锁冲浪、小说书架与主动分享**：
   - 先在 **使用范围与主人会话** 填写完整的私聊会话标识（UMO）；
   - 在工作台对应页签完成扫码登录（如遇抖音人机验证，可在宿主根目录运行 `python data/plugins/astrbot_plugin_media_surf/media/douyin_surf/login.py`）；
   - 按需开启对应平台的定时浏览、沉浸追片、小说书架（在 AstrBot 插件配置中开启 `novel_read`）与主动分享开关。

> **常用快捷指令**（前缀跟随 AstrBot 设置）：`/简报`（别名：早报 / 热榜 / 新闻）、`/读图 <图片链接>`、`/B站登录`、`/B站登出`、`/tieba`；聊天中直接说「帮我回看刚才视频 01:10 到 01:30」即可触发局部重看；开启小说书架后，私聊发送 `.txt/.md/.epub` 或直接让机器人搜书、一起看并同步进度即可。

---

## 🖼️ 界面预览

<!--
  📸 发布前截图替换区（建议放入 docs/screenshots/ 目录后取消下方注释）：
  建议优先补充以下 3 组实机截图（宽度 1280px 左右，隐藏个人账号与会话 ID）：
  1. 冲浪总览（浅色主题 + 沉浸追片与冲浪配额卡 & 今日分享仪）
  2. 媒体解析（深色主题 + 小红书巡览 & Doctor 环境自检）
  3. 小说书架（共读防剧透进度条 & 小本本笔记）
-->

> 💡 打开 AstrBot 插件管理页 → **冲浪工作台** 即可体验完整 7 大主签浅 / 深双主题界面。

---

## 🔒 安全与隐私边界

1. **安全默认值与音频转写**：插件数据保存在 `data/plugin_data/astrbot_plugin_media_surf/`。必剪第三方语音转写（`summary.enable_bcut`）、贴吧跨吧漫游（`tieba_dive.ENABLE_ROAM`）、付费原生视频精看（`discussion.enable_native_video_api`）及全部定时冲浪 / 互动 / 分享 / 小说后台任务默认关闭；Windows 用 DPAPI 保存加密登录备份，Linux、Docker 容器与 macOS 仅在内存保留登录态。
2. **公网人设隔离 & 共读防剧透**：公开发言默认启用「仅角色名」安全模式，避免私聊背景设定泄露到评论区或贴吧；跨会话证据缓存仅保留客观媒体信息；小说共读模式在聊天上下文、WebUI 书架、章节详情与 6 源余温卡全链路按主人已读进度截断，防止偷跑章节剧透。
3. **白名单安全清理 & 抖音缓存限容**：WebUI 临时缓存清理严格限定在受控临时媒体路径，自动跳过活跃目录及近 1 小时音轨文件，绝不触碰数据库、配置与登录态；抖音独立浏览器资料缓存自动裁剪至 48MB 以内。
4. **外链、书源与 RSS 防 SSRF**：RSS 在线试抓、公开链接解析、纯静态无 JS 书源（拒绝任何 JS 动态规则执行）与维基文库客户端均内置主机与 IP 校验，拒绝内网 / 回环 / 保留地址与非 HTTP(S) 协议；可选 `hectorqin/reader` 仅允许 `127.0.0.1` / `localhost` 显式配置。

---

## ❓ 常见问题 FAQ

<details>
<summary><b>1. 没有配置本地 Codex 网关，或者只配了普通纯文本模型，能正常用吗？</b></summary>

完全可以。本地 Codex 网关只是可选增强，未配置时总览页会自动隐藏 Codex 泳道与额度卡片，所有解析、冲浪与小说阅读功能都会直接使用你在 AstrBot 中配置的普通 OpenAI 兼容模型；纯文本模型也会自动走 L3 降级链路，依靠正文、字幕、转写与元信息完成阅读与讨论。
</details>

<details>
<summary><b>2. 为什么我扫码登录并填了主人会话，机器人还是没有自动冲浪、跨吧漫游或推送？</b></summary>

这是刻意的安全设计。为避免新装即产生非预期发帖、漫游或刷屏，所有定时浏览、沉浸追片、贴吧跨吧漫游、小说阅读、互动和主动分享开关默认均为关闭状态。请前往工作台设置抽屉或 AstrBot 插件配置中按需开启对应开关，并检查 ShareGate 每日上限是否大于 `0`、当前是否处于 55 分钟分享冷却或静默时段。
</details>

<details>
<summary><b>3. 短视频一直提示无法听音频，只看了抽帧画面怎么办？</b></summary>

首先在 **媒体解析 → Doctor** 检查 FFmpeg 是否就绪；其次原生音轨合看仅在检测到支持音画输入的兼容网关时启用，普通仅支持图文的 OpenAI 兼容接口会自动走「故事板 + 字幕 / 语音转写」路径；如需在缺少字幕时启用必剪云转写，请在 **视频与语音** 中手动开启 `enable_bcut`。
</details>

<details>
<summary><b>4. 抖音或小红书链接直接发在群里解析，需要安装 Playwright 吗？</b></summary>

不需要。普通分享链接的公开解析不依赖 Playwright；只有在你需要开启 **抖音 / 小红书扫码登录与自主定时巡览** 时，才需要额外安装 `playwright`、`psutil`（以及可选的 `opencv-python`、`numpy` 用于 WebUI 二维码识别）并安装 Chromium。
</details>

<details>
<summary><b>5. 海外链接（YouTube / X / Reddit）、维基文库或英文 RSS 抓不到怎么办？</b></summary>

先确认宿主网络环境是否可达，再于插件配置 `hot_topics.fallback_proxy` 中填入可用的 HTTP / HTTPS / SOCKS5 代理地址（留空则自动读取宿主 `HTTPS_PROXY` / `HTTP_PROXY`）。在 **热榜简报** 页签点击「试抓」可即时看到失败原因，且不会阻塞国内平台的正常解析。
</details>

---

## 📄 开源协议与致谢

- 本项目基于 [MIT License](LICENSE) 开源；抖音签名辅助模块的上游版权声明与许可条款请见 [NOTICE](media/douyin_surf/signing/NOTICE) 与 [LICENSE](media/douyin_surf/signing/LICENSE)。
- 感谢 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 提供强大的插件与多模态生态，以及 `yt-dlp`、`FFmpeg`、`Playwright`、`Pillow`、`BeautifulSoup`、`lxml` 等优秀开源项目。
- 请合理、合规地使用本插件，仅访问具备合法权限的内容与账号；工作台包含个人浏览、阅读与解析记录，请仅向可信管理员开放访问。

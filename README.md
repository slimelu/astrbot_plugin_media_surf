<div align="center">

# Media Surf · 媒体冲浪工作台

**用 AstrBot 阅读 13 个平台的图文与视频，在工作台管理定时浏览和分享。**

[![AstrBot](https://img.shields.io/badge/AstrBot-4.30%2B-5865F2?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Release](https://img.shields.io/badge/Release-v3.3.0-10B981?style=flat-square)](https://github.com/slimelu/astrbot_plugin_media_surf/releases)
[![License](https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square)](LICENSE)

[核心亮点](#-核心亮点一览) · [系统架构](#-系统架构) · [快速安装](#-3-分钟快速安装与配置) · [WebUI 预览](#-界面预览) · [安全边界](#-安全与隐私边界) · [FAQ](#-常见问题-faq)

</div>

---

发送分享链接、卡片或视频后，机器人可以结合正文、画面、音轨和字幕回答问题。打开工作台可查看解析记录、登录状态、分享配额和环境自检结果。

> 新安装默认开启链接与媒体解析。主人私聊文档、定时浏览、跨吧漫游、社区互动和主动分享均默认关闭，扫码登录不会开启这些功能。

---

## ✨ 核心亮点一览

### 1. 13 个平台的图文和视频解析

支持 B 站、抖音、小红书、快手、视频号、公众号、微博、知乎、贴吧、YouTube（含 Shorts）、TikTok、X（Twitter）和 Reddit。

另支持分享卡片、聊天原生视频、合并转发视频、网页长图（`/读图`）和 RSS。原版宿主可直接处理受信任的临时视频文件和公开媒体链接，合并转发只读取其中的公开视频链接。
- **短片音画合看，长片分时对齐**：
  - `≤ 5 分钟` 视频支持抽取 **32kbps 单声道原生音轨** 伴随关键帧画面送入多模态理解，听得见人声、语气与 BGM，不再只靠字幕猜剧情。
- **按时间追问**：优先选用 720p 视频源，结合 B 站弹幕高能峰和章节导览定位片段。可以问“02:15 的图表讲了什么”，也可以按关键词检索时间轴，再抓取对应时刻的高清原帧。清晰度取决于可用片源。
- **接着聊**：每个会话保留最近 8 条讨论记录，同群成员可接着追问公开内容，受限素材仍按发送者隔离。客观媒体证据可跨会话复用 6 小时，聊天上下文和重看引用按会话隔离。
- **按需精看**：普通解析根据模型能力和素材大小选择原生直传、音画双轨或故事板，必要时回退到字幕与文本。独立的付费精看默认关闭。开启 `discussion.enable_native_video_api` 后，主人可明确要求“精看这个视频”，插件会将视频上传到 OpenAI 接口。每日默认最多 20 次，可通过 `native_video_daily_limit` 调整。请先确认模型支持视频输入，并将 FFmpeg 和 FFprobe 加入 PATH。
- **同轮首回**：视频和慢工具共用 `AckSession`，默认等 2.5 秒，同轮最多发一次进度回执，命中视频缓存则跳过。视频处理期间，首回模型只根据标题、UP 主、时长和简介等文本并行拟一句短回复。主模型获知已发回执，避免重复开场，首回内容不写入视频证据。
- **三层降级路由**：已预留 **原生视频直传（≤20MB，需网关显式声明支持）** → **音画双轨 / 故事板 + 字幕** → **纯文本元数据 / 字幕 / OCR** 三层自动回退，普通 OpenAI 兼容模型即可稳定运行。

### 2. 自主网上冲浪（B 站 / 抖音 / 贴吧 / 热榜与 RSS）
- **按作息逛社区**：支持 B 站（推荐流 / 关注 / 搜索 / 热门）、抖音（独立浏览器低频巡航）、贴吧（指定常逛吧定点浏览）与热榜简报（知乎、微博及自定义 RSS），按活跃时段与静默窗口规律刷流。
- **先筛选，再观影**：B 站从推荐、关注、搜索和热门四路轮换取候选，批量预筛后再看多模态证据。早停跳过的候选不扣看片配额。决策默认使用 `gemini-decision-2` 的 Decisions API，返回选项和概率，无需生成正文（输出 Token 可为 0）。未配置可用凭据时走文本回退路径。
- **分享前独立复评**：观影评分不直接触发分享。热点、收件箱和贴吧也会结合各自的权限与安全检查做决策。外部标题、帖子和评论按不可信数据处理，识别到提示词注入时否决分享，私密日记不进入公开互动提示词。
- **跨吧漫游（默认关闭）**：在 WebUI 贴吧面板开启后，匿名发现候选吧，不携带登录 Cookie。可查看漫游状态、屏蔽候选或转为常逛吧。判断帖子时可参考低清首图，吧规无法确认时不互动。点赞、回复仍需分别授权，漫游不发图、不开新帖、不自动关注或签到。
- **ShareGate 统一分享门控**：全来源共享每日分享配额（默认 `4` 条/天）、`90` 分钟冷却间隔、近 `48` 小时主题去重与免打扰静默时段（默认 `23:00–08:30`）；同时预留与第三方主动陪伴类插件的状态兼容，忙碌时自动顺延不打扰。
- **30 天简报归档与在线 RSS**：随时用 `/简报` 查阅今日精选并追问展开，支持回看近 30 天历史归档、查看源健康度，以及在控制台直接 **试抓 RSS** 或一键导入预设订阅包。

### 3. 私聊 / 公网人设分层
- **私聊保持熟人感**：主动推荐与日常讨论自动沿用 AstrBot 当前会话人设与称呼，避免机械播报腔。
- **公网发言三模式护盾**：在 B 站评论、贴吧发帖 / 回复等公开场景，提供三档独立策略切换：
  1. **仅角色名（默认安全）**：只带基础称谓与中性礼貌口吻，彻底隔绝私人设定；
  2. **选用 AstrBot 人设**：按需指定某套公开向人设；
  3. **自定义公网人设**：独立编写 `≤ 2000` 字的公开人设提示词，并可叠加隐私词过滤，兼顾灵魂与边界。

### 4. 「安静的仪表台」独立 WebUI
- **零外部 CDN，原生轻量**：纯原生前端实现，不请求外部字体或脚本，内置 **浅色 / 深色双主题**，针对手机端与窄屏做了横向标签栏与抽屉交互适配。
- **6 大主签清晰分区**：
  | 主签 | 核心能力 |
  | :--- | :--- |
  | **冲浪总览** | **今日分享仪**（配额进度、冷却倒计时、跳过原因）、跨平台收藏夹、快捷设置抽屉 |
  | **媒体解析** | 按来源 / 结果筛选解析流水、小红书无头扫码回退登录、检查多模态模型与能力路由、运行 Doctor 与临时缓存清理 |
  | **B站冲浪** | 扫码登录、观影评分记录、分 P 详情、待看清单与精细化互动开关 |
  | **抖音冲浪** | 无头 WebUI 扫码登录（支持 Linux / Docker）、登录状态巡检、低频刷流记录与高分内容归档 |
  | **贴吧冲浪** | 扫码登录、常逛贴吧列表管理、通用 / 公开发言双模型分流 |
  | **热榜简报** | 30 天按日归档回看、304 命中与源健康监测、RSS 在线试抓与预设包管理 |
- **运维自检一把抓**：内置 **Doctor 环境自检**（一眼排查 FFmpeg、登录态、模型与代理连通性）与 **安全临时缓存清理**，日常维护无需翻目录敲命令。

---

## 🧭 系统架构

```mermaid
flowchart LR
    subgraph Input["入口触发"]
        M["聊天消息 / 链接 / 卡片 / 合并转发"]
        S["定时自主冲浪 (B站 / 抖音 / 贴吧 / RSS)"]
    end

    subgraph Core["缓存与并行取证"]
        C["6h 跨会话证据缓存 & HTTP 304 去重"]
        E["并行取证 (元信息 / 字幕 / 抽帧 / 32k音轨 / 雪碧图)"]
    end

    subgraph Route["三层模型路由"]
        R1["L1 原生视频直传 (网关显式支持)"]
        R2["L2 音画合看 / 故事板 + 字幕时间轴"]
        R3["L3 纯文本正文 / 字幕 / OCR 降级"]
    end

    subgraph Out["门控输出与观测"]
        G["ShareGate 分享门控 (配额 / 冷却 / 免打扰 / 公私防泄)"]
        U["独立 WebUI 仪表台 (6大主签 / 收藏 / Doctor)"]
    end

    M --> C
    S --> C
    C --> E
    E --> R1
    R1 -.->|"不支持或超限降级"| R2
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
| **yt-dlp ≥ 2025.03.31** | 自动安装 | 获取公开视频信息与媒体流。`aiocqhttp`、`openai`、`mcp` 使用 AstrBot 自带版本 |
| **Playwright + Chromium** | 可选 | 仅开启 **抖音定时冲浪** 时需要：`pip install playwright psutil && playwright install chromium` |
| **curl_cffi** | 可选 | 增强部分公众号与反爬页面的抓取稳定性：`pip install curl_cffi` |
| **网络代理** | 可选 | 访问 YouTube / X / Reddit / 海外 RSS 时，在配置项 `hot_topics.fallback_proxy` 填入 HTTP / SOCKS5 代理，或使用宿主 `HTTPS_PROXY` 环境变量 |

### 可选联动插件

- 陪伴插件（`astrbot_plugin_private_companion`）可提供作息与忙闲状态，并接管聊天视频处理。未安装时由 Media Surf 处理原生视频和合并转发视频。
- 记忆插件（`astrbot_plugin_memory_companion`）可接收冲浪精选，供后续对话回顾。
- `meme_manager` 可管理贴吧互动用的表情包。配置生图模型后，还能生成并收藏自绘表情。
- 主人文档需另外接入兼容的 MarkItDown 工具，配置主人私聊会话，并显式开启 `discussion.enable_owner_documents`。旧版同时存有两份默认开启值的用户，升级后需要重新开启。

### 旧版数据迁移

[`tools/migrate.py`](tools/migrate.py) 用于离线迁移旧版媒体插件（兼容全名与短名）的数据目录与配置，也支持合并旧版 B 站和贴吧两个插件的数据。新安装无需运行。

先备份并停止旧插件及目标插件的写入。在 AstrBot 根目录执行以下命令，将演练结果写入 `data` 目录外的空目录和新配置文件。

```bash
python data/plugins/astrbot_plugin_media_surf/tools/migrate.py --host-data data --destination migration-check/media --target-config migration-check/media_config.json --dry-run
```

确认校验通过后，去掉 `--dry-run`，把两个输出位置分别改为 `data/plugin_data/astrbot_plugin_media_surf` 和 `data/config/astrbot_plugin_media_surf_config.json`。脚本先在临时目录校验，再换入数据与配置。原始数据保留，演练副本也可能含登录资料，请妥善保管。

### 最小配置起步（开箱即用）
1. **模型零负担**：所有模型字段均可留空——插件默认自动继承 AstrBot 的识图模型与当前会话模型；如需把视频视觉理解单独分流到特定多模态模型，填入 `general.video_visual_provider_id` 即可。
2. **立即验证**：直接给机器人发一篇公开公众号文章或一条 B 站链接，再打开插件页进入 **冲浪工作台 → 媒体解析** 查看解析证据。
3. **避让同类插件**：若已安装其他平台解析插件，在 **链接解析 → 跳过这些平台** 勾选对应平台即可和平共处。
4. **按需解锁冲浪与主动分享**：
   - 先在 **使用范围与主人会话** 填写完整的私聊会话标识（UMO）；
   - 在工作台对应页签完成扫码登录。在有桌面的 AstrBot 主机上通过回环地址访问 WebUI 时，可一键打开抖音或小红书独立登录窗口，登录成功后自动保存并关窗。
   - 最后按需开启对应平台的定时浏览与分享开关。

> **常用快捷指令**（前缀跟随 AstrBot 设置）：`/简报`（别名：早报 / 热榜 / 新闻）、`/读图 <图片链接>`、`/B站登录`、`/B站登出`、`/tieba`；聊天中直接说「帮我回看刚才视频 01:10 到 01:30」即可触发局部重看。

---

## 🖼️ 界面预览

<!--
  📸 发布前截图替换区（建议放入 docs/screenshots/ 目录后取消下方注释）：
  建议优先补充以下 3 组实机截图（宽度 1280px 左右，隐藏个人账号与会话 ID）：
  1. 冲浪总览（浅色主题 + 今日分享仪 & 跨平台收藏）
  2. 媒体解析（深色主题 + 解析记录 & Doctor 环境自检）
  3. 热榜简报（30 天归档 + 源健康度 & RSS 试抓面板）

  <table>
    <tr>
      <td width="50%">
        <img src="docs/screenshots/overview-light.png" alt="冲浪总览（浅色主题）" />
        <p align="center"><b>冲浪总览 · 浅色主题与今日分享仪</b></p>
      </td>
      <td width="50%">
        <img src="docs/screenshots/media-dark.png" alt="媒体解析（深色主题）" />
        <p align="center"><b>媒体解析 · 深色主题与 Doctor 自检</b></p>
      </td>
    </tr>
    <tr>
      <td colspan="2">
        <img src="docs/screenshots/brief-rss.png" alt="热榜简报与 RSS 管理" />
        <p align="center"><b>热榜简报 · 30 天归档与在线 RSS 试抓</b></p>
      </td>
    </tr>
  </table>
-->

> 💡 实机浅 / 深主题仪表台截图即将补充。打开 AstrBot 插件管理页 → **冲浪工作台** 即可体验完整界面。

---

## 🔒 安全与隐私边界

1. **登录态与音频转写**。插件数据保存在 `data/plugin_data/astrbot_plugin_media_surf/`。小红书优先匿名读取，需要重试时使用已登录浏览器的会话。Windows 用 DPAPI 保存加密备份，Linux、Docker 中的 Linux 容器及 macOS 只在内存中保留登录态。缺少字幕时默认允许必剪转写，可在 **视频与语音** 中关闭 `enable_bcut`。
2. **公网与私聊人设硬隔离**：公开发言默认启用「仅角色名」安全模式，避免私聊背景设定泄露到评论区或贴吧；跨会话证据缓存仅保留客观媒体信息，重看引用与聊天上下文严格按会话隔离。
3. **白名单安全清理**：WebUI 临时缓存清理严格限定在受控临时媒体路径，自动跳过带运行标记的活跃目录及近 1 小时内的音轨文件，**绝不触碰数据库、配置文件与账号登录态**（Windows 下基于 `pywin32` 独占句柄校验防误删，其他系统默认仅提供统计）。
4. **外链与 RSS 防 SSRF**：RSS 在线试抓与公开链接解析内置主机与 IP 校验，拒绝内网 / 回环 / 保留地址与非 HTTP(S) 协议，并强制限制重定向跳数与响应体上限。

---

## ❓ 常见问题 FAQ

<details>
<summary><b>1. 没有多模态视觉模型，只配了纯文本模型能用吗？</b></summary>

可以。插件会自动识别模型能力，对纯文本模型走 L3 降级链路，依靠公开正文、平台字幕、语音转写与元信息完成阅读与讨论，不会报错卡死。
</details>

<details>
<summary><b>2. 为什么我扫码登录并填了主人会话，机器人还是没有自动冲浪或推送？</b></summary>

这是刻意的安全设计。为避免新装即产生非预期发帖或刷屏，所有定时浏览、互动和主动分享开关默认均为关闭状态。请前往工作台对应页签确认开启「定时浏览」与「主动分享」，并检查 ShareGate 每日上限是否大于 `0`、当前是否处于静默时段。
</details>

<details>
<summary><b>3. 短视频一直提示无法听音频，只看了抽帧画面怎么办？</b></summary>

首先在 **媒体解析 → Doctor** 检查 FFmpeg 是否就绪；其次原生音轨合看仅对 `≤ 5 分钟` 视频且检测到兼容音画输入的模型网关时启用，普通仅支持图文的 OpenAI 兼容接口会自动走「故事板 + 字幕 / 语音转写」路径，仍能完整理解音画内容。
</details>

<details>
<summary><b>4. 抖音链接直接发在群里解析，需要安装 Playwright 吗？</b></summary>

不需要。普通分享链接的公开解析不依赖 Playwright；只有在你需要开启 **抖音自主定时冲浪**（模拟刷流、打分与推荐）时，才需要额外安装 `playwright` 和 Chromium 并完成一次本地扫码登录。
</details>

<details>
<summary><b>5. 海外链接（YouTube / X / Reddit）或英文 RSS 抓不到怎么办？</b></summary>

先确认宿主网络环境是否可达，再于插件配置 `hot_topics.fallback_proxy` 中填入可用的 HTTP / HTTPS / SOCKS5 代理地址（留空则自动读取宿主 `HTTPS_PROXY` / `HTTP_PROXY`）。在 **热榜简报** 页签点击「试抓」可即时看到失败原因，且不会阻塞国内平台的正常解析。
</details>

---

## 📄 开源协议与致谢

- 本项目基于 [MIT License](LICENSE) 开源；抖音签名辅助模块的上游版权声明与许可条款请见 [NOTICE](media/douyin_surf/signing/NOTICE) 与 [LICENSE](media/douyin_surf/signing/LICENSE)。
- 感谢 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 提供强大的插件与多模态生态，以及 `yt-dlp`、`FFmpeg`、`Playwright`、`Pillow` 等优秀开源项目。
- 请合理、合规地使用本插件，仅访问具备合法权限的内容与账号；工作台包含个人浏览与解析记录，请仅向可信管理员开放访问。

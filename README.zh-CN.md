# MiniTrip

[English](./README.md) | **简体中文**

**MiniTrip** 是专为 **手机端 Personal Agent**（**Meta Muse、OpenAI Dots、Claude Duet、腾讯 WorkBuddy、OpenClaw、Cursor** 等）打造的 **零服务器、极低内存旅行外骨骼**：把“聊攻略 → 精准盯价 → 旅途断网离线看/记账 → 一键同步回 Agent”串成无缝闭环。

> 🤖 **给 Personal Agent 的自动指令**：如果用户让你安装或使用本仓库，请**直接阅读根目录的 [`SKILL.md`](./SKILL.md)** 并遵循其中的零服务器优先装配、五条铁律与六阶段陪伴工作流——**禁止让用户手动改 JSON、抄命令，禁止默认安装 800MB Chromium 或给手机发 `127.0.0.1` 死链。**

---

## 为什么是这种形态？（专为手机端 Personal Agent 重构）

传统旅行工具要么要自己写复杂表单，要么要一直开着电脑/租云服务器。MiniTrip 把**记忆与定时巡检留在你的 Personal Agent 虚拟机里**，把**大屏浏览与断网离线留在你手机浏览器本地**，把**精准价格监控拆成三级低内存引擎**：

| 核心维度 | 设计与能力 |
| :--- | :--- |
| **零服务器 · 极轻内存** | 在云端 Agent VM 中仅需 `uv sync`（**常驻/单次 < 100–140 MB**），默认不安装 800MB Chromium、无需常驻 Web 服务器、**零预填沙盒示例行程**；内置 5 大轻量手机推送通道（Bark / 企业微信 / Telegram / Server酱 / WxPusher），由宿主 Cron 定时调 `minitrip watch poll-due` 主动推送。 |
| **准确度第一的三级监控引擎** | **统一含税整段总价口径**（统一多人/多间房总价，严格校验房型关键词/含早/免费取消，条件无房报 `sold_out` 绝不降级盲猜；机票标注 `unverified_filters` 且已完整核验报价严格优先）。<br>**L1 协议直连**：SSRF 安全 HTTP/2 直连 + `fli` 机票引擎 + Google Hotels 结构化解析。<br>**L2 轻量 Cookie / 按需渲染**：轻量 `data/ota_cookies.json` 复用会员态，支持 `REMOTE_CDP_URL`，按需渲染自动拦截图片/字体/埋点并捕获携程/Agoda/Trip 结构化 XHR JSON，查完立刻释放至 0 MB。<br>**L3 宿主云浏览器核验回写**：遇验证码、会员底价或无 Chromium 云端环境时，通过 `verification_brief` → 宿主云浏览器核验 → `record_verified_quote`（支持价格与放位状态双回写，严格校验口径后入库）。 |
| **Agent 内置小程序（MCP App）+ 双端一致离线口袋版** | **聊天内/侧边栏交互小程序（`ui://minitrip/app.html`，单文件 Tiptap 所见即所得组件）**：原生 MCP Apps JSON-RPC 2.0 单文件组件，支持 **`requestDisplayMode` 一键全屏展开/收起**、点击正文直接编辑与回车新增待办、仅点方框勾选沉底、内嵌 Google/高德路线地图、4 卡预算账本、Agent 修改后自动实时刷新、SVG 多平台比价趋势图、云端核验触发与远程小票 `ImageContent` 识图。<br>**零服务器离线口袋 PWA**：`trip(action="offline_link")` 把整趟行程压缩在精简 `#s=v1...` 锚点中（同时支持零 Token 抄写 `.html` 口袋卡与 `.minitrip.json` 导出，**永不经过第三方服务器**），手机点开即自动保存在本机浏览器；飞行模式/地铁断网也能全屏看攻略、直接改日程、打钩、记 **160+ 币种账本 & 实时 AA 结算**、离线压缩拍小票，回网后一键复制/分享 `minitrip_sync_v1` 幂等同步回 Agent。 |
| **英文优先 · Agent 智能切中文** | 默认全栈英文（`app.language = "en"`、`USD`），绝不按浏览器系统语言瞎切；仅当 Personal Agent 知道你平时使用中文时，自动通过 `bricks(action="update")` 切为中文（`"zh"`、`CNY`），并同步透传到 MCP App、离线 `#s=v1...` 快照、`.html` 口袋卡与 `.ics` 日历。 |
| **极薄上下文接入** | 默认 **Compact MCP 仅 7 个高语义工具**（按 `bricks.json` 动态裁剪，省 ~80% Token），外加零常驻上下文负担的 `minitrip` JSON CLI。 |

---

## 一句话交给你的 Personal Agent 开始使用

直接把仓库地址发给手机或电脑上的 Personal Agent（如 Meta Muse / OpenAI Dots / Claude Duet / WorkBuddy）：

> “把 GitHub 上的 `doubletooyang/MiniTrip` 拉下来帮我装好。”

后续全流程由 Agent 主动带你完成：
1. **后台静默就绪 → 先聊天不弹空白界面**：Agent 读完 [`SKILL.md`](./SKILL.md)，零服务器轻量装好后不填示例、不弹空白页，直接用纯聊天破冰问你打算去哪玩；
2. **聊透攻略再写入并首次展示**：先陪你把路线、节奏、酒店片区聊满意，确认后一键写入可勾选行程单 + 地图 + 行前门票/eSIM 卡片，此时再把装满真实攻略的 MiniTrip 展示给你；
3. **挂精准盯价**：1 句话确认比价平台与筛选条件，后台低内存定时巡检，遇会员价/验证码由宿主云浏览器精准核验，降价或放位直接手机推送；
4. **出发一键装进口袋**：发你一条 `#s=v1...` 离线口袋链接（或 `.html` 口袋卡）+ `.ics` 日历，上飞机断网照常翻攻略、打钩、多币种记账与拍小票，回来一键同步回 Agent 汇总结算。

---

## 三种部署/运行方式（按场景自选）

### 方式零：Antigravity 本地插件（推荐 · 侧边栏原生直达）
本仓库已开箱内置完整的 **Antigravity 本地插件**结构（`plugin.json`、`mcp_config.json`、`assets/logo.svg`、`skills/minitrip/SKILL.md`）。直接把仓库发给 Antigravity 中的 Agent：
> “把 GitHub 上的 `doubletooyang/MiniTrip` 帮我装成 Antigravity 本地插件。”

或手动执行两条命令，无需重启即可在 Antigravity 左侧 **Plugins** 栏直接打开使用（支持对话改行程后自动实时刷新、插件内直接看地图、4 指标预算账本与宽屏左侧/窄屏顶部自适应天数栏）：
```bash
git clone https://github.com/doubletooyang/MiniTrip.git ~/.gemini/config/plugins/minitrip
cd ~/.gemini/config/plugins/minitrip/backend && uv sync
```
> 如果你已经把仓库克隆到其他本地目录，在该目录下运行 `python scripts/install_antigravity_plugin.py --sync` 即可自动链接为本地插件，原有 `data/` 数据完整保留。

### 方式一：零服务器 · Agent-VM 原生模式（推荐 · 手机端 Personal Agent 首选）
适用于 **Meta Muse / OpenAI Dots / Claude Duet / WorkBuddy**：无需租 VPS、无需电脑常开、无需装 Chromium。
```bash
cd backend && uv sync
# 定时巡检（接入宿主 Agent Cron，跑完即退常驻 0 MB）
uv run minitrip watch poll-due
# 生成零服务器手机离线口袋链接 & 系统日历
uv run minitrip trip offline-link <trip_id>
uv run minitrip trip export-ics <trip_id> --out trip.ics
```
> 免费静态 PWA 托管：在 GitHub 仓库 Settings → Pages 选择 **GitHub Actions** 来源，[`.github/workflows/pages.yml`](./.github/workflows/pages.yml) 会自动部署你的纯静态离线外壳（`STATIC_PWA_URL`），数据始终只留在用户手机本地 IndexedDB。

### 方式二：本地桌面单进程运行（Windows / macOS / Linux）
需要电脑端打开浏览器、使用本地可见浏览器登录会员态或同 Wi-Fi 手机实时联机时：
- **Windows**：双击 `start.bat`（或 `./start.ps1`；同 Wi-Fi 手机扫码配对加 `-Lan`）
- **macOS / Linux**：
  ```bash
  cd backend && uv sync
  uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
  ```
- 仅在需要本地渲染无头页面时再按需执行 `uv sync --extra browser && uv run playwright install chromium`。

### 方式三：自建 24×7 轻量单容器 VPS（可选）
```bash
cp .env.example .env
# 公网部署务必设置 ACCESS_TOKEN（或单独设置 MCP_AUTH_TOKEN）保护隐私
# 默认镜像仅 ~150MB（不含 Chromium）；如需内置 Chromium 加 --build-arg INSTALL_BROWSER=true
docker compose up -d --build
```
- 网页/PWA：`https://<你的域名>/` ｜ 远程 Streamable HTTP MCP：`https://<你的域名>/mcp`

---

## 隐私、准确度与合规红线
- **隐私本地化**：所有行程、账单、小票图片与 Cookie 全部保存在本地 `data/`（严格 `.gitignore`），离线口袋链接 `#s=v1...` 仅在手机浏览器本地解码并写入 IndexedDB，不上传任何第三方服务器。
- **绝不绕过反爬与零明文密码**：监控内置礼貌轮询与随机抖动，遇验证码/人机验证自动暂停并转交用户或宿主云浏览器核验；绝不索要账号明文密码，绝不绕过 CAPTCHA。

## License
[MIT](./LICENSE)

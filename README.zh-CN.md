# MiniTrip

[English](./README.md) | **简体中文**

**MiniTrip** 是专为高能力 AI Agent——**Antigravity** 与 **Codex**（同时兼容 Claude Code / Cursor）打造的**轻量、零爬虫本地旅行工作台**：把“对话聊攻略 → 真浏览器精准多平台核价 → 多币种 AA 账本 → 旅途断网离线口袋 PWA (`#s=v1...`) → 一键同步回 Agent”串成极简闭环。

> 🤖 **给 Agent（Antigravity / Codex）的自动指令**：请先阅读根目录 [`SKILL.md`](./SKILL.md)。本仓库已彻底淘汰无头爬虫，所有价格与放位检查统一走真实浏览器；禁止默认装 800MB Chromium、禁止创建假示例行程、禁止在聊定真实攻略前弹出空白界面。

---

## 核心架构（v0.9.0 · 零爬虫，100% 真浏览器核验）

| 核心能力 | 设计亮点 |
| :--- | :--- |
| **100% 真浏览器查价 & 放位巡检** | **彻底砍掉易失效的无头 OTA 爬虫**（移除 `fli`、`curl_cffi`、`beautifulsoup4`、`apscheduler`），全部酒店、机票、餐厅/门票放位监控统一走：<br>1. **宿主内置浏览器**（如 Antigravity 内置 `browser` 子代理，零配置、免反复验证码）<br>2. **宿主真实 Chrome / Edge**（面向 **Codex** / Claude Code 或无人值守定时巡检：优先 `chrome-devtools-mcp` / Playwright MCP，或通过 `session_notify(action="open_browser")` 直接拉起本机真 Chrome/Edge）<br>3. **手机 App 截图补录**（`source_type="app_screenshot"`，适合携程黑钻/航司 App 专属券或验证码场景）。<br>MiniTrip 专注做好确定性大脑：**预编译含日期/航线直达深链**（Google Flights `tfs` Protobuf / 携程 / Trip.com / Booking / Agoda）、**页面价格/放位蒸馏脚本**（省 ~95% Token）、**被动 XHR JSON 解析**、**防误报校验**（拆账数学验算、同平台环比、晚数/含早/免费取消硬闸门），并附带 **Google Flights / 携程官方 24×7 免费降价提醒直达链接**（电脑关机时由官方兜底）。 |
| **中英文分流 · 中文国际三家全查** | 默认英文配置（`bricks.json` → `en` / `USD`）。当 Agent 切为**中文模式（`zh`）**时，国际航线默认**三家全查**：**携程 (`ctrip`) + Google Flights + Trip.com**；国际酒店默认 **携程 + Trip.com + Booking**，绝不在国际航线上误踢携程。 |
| **侧边栏 MCP App + 零服务器离线口袋 PWA** | **嵌入式 MCP App（`ui://minitrip/app.html`）**：单文件 Tiptap 所见即所得行程单、全屏展开、内嵌 Google/高德地图、多平台价格曲线与 4 卡多币种 AA 账本。<br>**零服务器离线口袋 PWA（`#s=v1...` / `.html` 口袋卡）**：手机飞行模式也能看攻略、打钩、记 160+ 币种消费与拍小票，回网一键复制 `minitrip_sync_v1` 幂等同步回 Agent。 |
| **极轻核心（仅 8 个 Python 依赖）** | `uv sync` 秒装，Compact MCP 仅暴露 **7 个高语义工具** + 零上下文开销 `minitrip` JSON CLI。 |

---

## 安装接入（专注 Antigravity & Codex）

### 方式一：Antigravity 本地插件（推荐 · 侧边栏原生直达 + 内置浏览器）
仓库自带完整 Antigravity 本地插件配置（`plugin.json`、`mcp_config.json`、`assets/logo.svg`、`skills/minitrip/SKILL.md`）：

```bash
git clone https://github.com/doubletooyang/MiniTrip.git ~/.gemini/config/plugins/minitrip
cd ~/.gemini/config/plugins/minitrip/backend && uv sync
```
> 若已克隆到其他目录，运行 `python scripts/install_antigravity_plugin.py --sync` 即可一键链接，保留原有 `data/` 数据。

- **实时查价**：直接用 Antigravity 内置 `browser` 子代理打开预编译直达链接核价。
- **电脑开机定时巡检**：用 Antigravity 的 `/schedule` 定时调用 `watch(action="due_verification_batch")` + 浏览器核验（后台无人值守推荐配 `chrome-devtools-mcp`），命中目标价通过企业微信 / Bark / Telegram 推手机。

### 方式二：Codex 接入（MCP + `SKILL.md` + 本机真实 Chrome/Edge）
1. 克隆并安装精简后端：
   ```bash
   git clone https://github.com/doubletooyang/MiniTrip.git ~/MiniTrip
   cd ~/MiniTrip/backend && uv sync
   ```
2. 在 `~/.codex/config.toml` 注册 MiniTrip（推荐同时配置 `chrome-devtools` MCP 驱动本机真实 Chrome 核价）：
   ```toml
   [mcp_servers.minitrip]
   command = "uv"
   args = ["--directory", "/你的绝对路径/MiniTrip/backend", "run", "python", "mcp_server.py"]

   [mcp_servers.chrome-devtools]
   command = "npx"
   args = ["-y", "chrome-devtools-mcp@latest"]
   ```
   > 未配置 `chrome-devtools` MCP 时，也可通过 `session_notify(action="open_browser")` 或 `uv run minitrip session open-browser <url...> --cdp-port 9222` 直接用本机真实 Chrome/Edge 打开直达页面。
3. 如需在本地浏览器打开完整 Web 界面（`http://127.0.0.1:8000`）：Windows 双击 `start.bat`，macOS/Linux 运行 `uv run uvicorn app.main:app --host 127.0.0.1 --port 8000`。

---

## 隐私与合规红线
- 所有行程、账单、小票图片与可选 Cookie 均保存在本地 `.gitignore` 忽略的 `data/` 目录；离线口袋链接 `#s=v1...` 仅在手机浏览器本地解码，绝不上传第三方服务器。
- 浏览器查价**严格只读**：绝不索要明文密码、绝不点击下单/支付/取消，遇 CAPTCHA 或登录墙立即暂停交由用户。

## License
[MIT](./LICENSE)

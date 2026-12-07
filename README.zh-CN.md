# MiniTrip

[English](./README.md) | **简体中文**

**MiniTrip** 是一个面向 **Personal Agent**（OpenClaw、腾讯 WorkBuddy、Google Antigravity、Claude、Cursor 等支持 MCP / MCP Apps / Shell Skills 的 Agent）的轻量自托管旅行外骨骼组件。

> 🤖 **Personal Agent 自动指引**：如果你是被用户派来下载或部署本仓库的 Agent，请**直接阅读根目录的 [`SKILL.md`](./SKILL.md)**，严格按其中的全自动装配与首轮主动引导工作流执行，无需向用户暴露底层命令或 JSON 配置。

**设计理念：用户只用自然语言跟 Agent 聊想去哪玩，无需折腾配置、JSON 或爬虫；聊完确认后一键排进 MiniTrip，既能在 Agent 里像“个人小程序”一样直接看卡片、打钩和比价（MCP Apps），也能用手机桌面 PWA 断网离线随身看。**

---

## 核心能力

| 模块 | 说明 |
| :--- | :--- |
| **Agent 原生小程序 + 离线 PWA 双形态** | **MCP Apps (`ui://minitrip/app.html`)**：内置官方 `@modelcontextprotocol/ext-apps` 单文件交互视图，在支持 MCP Apps 的 Personal Agent 中可**对话内嵌卡片 / 侧栏 / 全屏侧边栏**直接打开，点勾选沉底、看多平台趋势折线图、点「立即查价」和确认小票无需跳出 Agent。<br>**随身离线 PWA**：同一后端托管 Next.js 静态 PWA，**Service Worker + `localStorage` 双重本地缓存兜底**，飞机/地铁断网也能完整翻看已加载行程、地图与账本。 |
| **极薄上下文接入（Compact MCP + CLI）** | **Compact 动态 MCP**（默认）：将原 29 个细碎 CRUD 工具收敛为最多 **7 个高语义工具**（`open_minitrip` / `trip` / `itinerary` / `watch` / `ledger` / `session_notify` / `bricks`），并按 `bricks.json` 开关动态裁剪，Schema Token 消耗降低 **~80%**；交互回调使用 `visibility: ["app"]` 对模型隐身（0 Token）。需要兼容旧脚本可设 `MCP_TOOL_PROFILE=full`。<br>**`minitrip` 极薄 CLI**：专为偏爱 Shell + Skill 的 Agent（如 OpenClaw / Claude Code）提供零常驻上下文负担的 JSON 命令行接口。 |
| **行程 & 地图** | 底层标准 Markdown 供 Agent 读写，前端所见即所得自动保存；勾选完成的日程项自动沉底且不弹手机输入法；支持按天完成沉底、拖拽重排、好友间一键分享包互传；总行程与单日绑定 **Google 地图 / 高德地图 / 百度地图**。 |
| **多平台监控 & 无状态事件协议** | **酒店**：单条监控并行比价 **Booking + Agoda + Trip.com + 携程**（可选 SerpApi Google Hotels），默认含税整段总价，支持后台隐式条件筛选与严格售罄提醒。<br>**机票**：内置 **Trip.com（国内免翻墙直查）+ Google Flights (`fli`)** 并行比价（可选携程/SerpApi/Amadeus），含税全包价且默认排除基础经济舱。<br>**持久化会话**：本地可弹窗登录一次，无头云端支持导入 Cookie JSON 复用会员价（Booking Genius / Agoda VIP / 携程会员）。<br>**两级提醒 + 无状态唤醒协议**：除内置 APScheduler 定时巡检外，开放纯无状态触发接口（`POST /api/watches/poll-due` / `minitrip watch poll-due` / `watch(action="poll_due")`）与出站 **`AGENT_WEBHOOK_URL`**（`minitrip.event.v1`），既可独立运行，也能无缝接入常驻 Personal Agent 中枢。 |
| **多币种账本 & 小票箱** | 支持全球 **160+ ISO 币种**自由记账与每日实时参考汇率；按原币种独立汇总与多人 AA 结清（不私自用假汇率换算）；内置多图**小票拍照箱**，暂存后由 Agent 识图批量入账。 |

---

## 一句话交给你的 Personal Agent 装配

把仓库地址直接发给电脑或手机上的 Personal Agent：

> “把 GitHub 上的 `doubletooyang/MiniTrip` 拉下来帮我装好。”

后续完全交给 Agent 主动带你走完闭环：
1. **自动装配**：Agent 自动读完 [`SKILL.md`](./SKILL.md)、后台启动服务并配好接入；
2. **主动聊攻略**：装好后 Agent 会主动问你打算去哪、几天、几个人和偏好，陪你把攻略聊清楚；
3. **一键落库与监控**：攻略差不多时，经你确认后一键排进 MiniTrip（生成每天可打钩行程单 + 地图），顺手整理门票/境外 eSIM/机场快线行前一键预订清单，并按需帮你挂上酒店/机票多平台自动盯价。

---

## 快速启动

### 方式一：本地单进程运行（Windows / macOS / Linux）
- **Windows**：双击 **`start.bat`**（或在 PowerShell 运行 `./start.ps1`，默认安全监听 `127.0.0.1`；如需同 Wi-Fi 手机扫码访问，运行 `./start.ps1 -Lan`）
- **macOS / Linux**：
  ```bash
  cd frontend && npm ci && npm run build
  cd ../mcp-app && npm ci && npm run build   # 仓库已附预编译 bundle，改 UI 时才需重编
  cd ../backend && uv sync && uv run playwright install chromium
  # 默认安全本机监听（如需同 Wi-Fi 手机扫码访问，改为 BACKEND_HOST=0.0.0.0 uv run uvicorn app.main:app --host 0.0.0.0 --port 8000）
  uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
  ```
启动后仅占 **1 个轻量 Python 进程**（SQLite WAL 并发防锁库）：
- 电脑 PWA：`http://127.0.0.1:8000`（本机自动信任，免登录直连）
- 同 Wi-Fi 手机访问（开启 `-Lan` 后）：在电脑端点击右上角「**手机打开**」扫一次 5 分钟有效二维码即可免密记住 30 天（或让 Agent 调用 `session_notify(action="pair_phone")` / `minitrip pair-phone` 发送一次性配对链接）
- 本机 Agent MCP（`stdio`）：`uv --directory <REPO_PATH>/backend run python mcp_server.py`
- Shell-first Agent CLI：`uv --directory <REPO_PATH>/backend run minitrip --help`

### 方式二：24×7 全天候云端单容器部署（推荐用于持续后台监控 & 手机/云端 Agent 远程调用）
> 本地运行在电脑关机或休眠后会暂停后台查价。部署到任意轻量云服务器（如新加坡 VPS，还可免代理直连 Google Flights）只需 **1 个容器**，同端口同时提供手机离线 PWA、远程 `/mcp`（含 MCP Apps）与无状态巡检接口：

```bash
cp .env.example .env
# 公网部署强烈建议在 .env 中设置 ACCESS_TOKEN（同时保护网页、REST API 与远程 /mcp）
# 若由外部常驻 Agent 中枢接管定时调度，可设 SCHEDULER_ENABLED=false 并配置 AGENT_WEBHOOK_URL
docker compose up -d --build
```
- 手机访问：`https://<你的域名>/`（首次输入 `ACCESS_TOKEN` 记住 30 天，添加到主屏幕享离线随身看）
- 远程 Agent 连接 MCP：`https://<你的域名>/mcp`（Header 带 `Authorization: Bearer <ACCESS_TOKEN>`）

---

## 隐私与合规
- 所有行程、账单、小票图片与可选浏览器登录态全部存储在本地 `data/` 目录（已被 `.gitignore` 严格忽略），不上传任何第三方服务器。
- 价格/放位监控内置礼貌轮询与随机抖动；遇人机验证/验证码自动暂停并通知用户人工处理，**绝不绕过验证码或反爬验证**。

## License
[MIT](./LICENSE)

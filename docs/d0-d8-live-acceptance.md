# D0–D8 隔离实机与原生 WebView2 交互验收报告（2026-12-29）

仅在 `oscar` 工作区执行，完整保留全部未提交与未跟踪改动（不合入主干、不提交推送、不重启用户主服务）。本次验收包含 **真实 `server.py` 进程 + 真实系统 WebView2 Runtime（离屏不激活、独立临时 `UserDataFolder`）+ 真实本地 `127.0.0.1` HTTP/WebSocket 端到端链路**；同时遵守严格隔离红线（独立临时用户数据目录、随机空闲 loopback 端口、零真实桌面键鼠注入、零 WinMM 音频采集、零真实桌面截屏、零外网请求、零触碰现有 Parasite / Breeze 主进程）。

## 1. 验收结论与缺陷摘要

- **总体结论**：**通过（0 阻塞缺陷，0 确认真实 Bug，无需修改生产代码）**。
- **阶段 1（真实服务 + 原生 WebView2 离屏首页）**：真实 `server.py` 冷启动与既有接口（含 `/api/status`、`/api/audio_purifier` 等）全部正常；原生系统 WebView2 Runtime（`159.0.4402.78`）在离屏不激活状态（`(-32000, -32000)`、`focus_stolen=false`、`fg_unchanged=true`）完整加载首页，**0 console error / 0 uncaught error / 0 unhandled rejection / 0 外网请求**，最大化/还原与基础 UI 交互无回归，旧 D6 视觉记忆入口已彻底封闭且 **0 抓帧**。
- **阶段 2（D7 / D8 真实本地 HTTP + WS 端到端）**：D7 **7/7** 项、D8 **7/7** 项全部通过；落盘 `taught-skills.json` 经深度隐私门禁扫描 **0 违规字段/明文/坐标/像素**；实测 7 组真实 loopback HTTP/WS RTT（每组预热 10 + 采样 100）均在 **0.50–4.74 ms** 区间，服务端进程 RSS 稳定在 **66.95–68.04 MiB**。
- **清理与零残留**：两阶段自启的 Python 服务端与 `msedgewebview2.exe` 子进程均已退出，临时目录均已删除并核实 `residual_processes_after_cleanup = []`、`tmp_root_exists_after_cleanup = false`。

---

## 2. 真实服务启动与原生 WebView2 离屏实机验收

### 2.1 运行环境与隔离配置

- **系统与运行时**：Windows / Python 3.12.10 / 系统原生 WebView2 Runtime `C:\Program Files (x86)\Microsoft\EdgeWebView\Application\159.0.4402.78\EBWebView\x64\EmbeddedBrowserWebView.dll`。
- **服务端隔离**：独立子进程启动真实未修改的 `CompanionServer`（`host="127.0.0.1", port=0` 实分端口 `61373`；`USERPROFILE` / `LOCALAPPDATA` / `APPDATA` / `TEMP` / `TMP` 全量指向独立临时目录；`fake_mic=True`、`skip_asr_warm=True`、`skip_smart_turn_warm=True`、`allow_filler_warm=False`、`auto_discover_orca_targets=False`、`breeze_base_url` 指向未监听临时 loopback 端口 `61363`，绝不触碰 `127.0.0.1:8080`；注入计数拦截版 `screen_grabber` 与 `desktop_executor`）。
- **原生 WebView2 离屏宿主**：基于 `frameless_host.FramelessWebViewWindow` 派生测试宿主，使用独立临时 `UserDataFolder`，以 `WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW` + `SW_SHOWNOACTIVATE` 创建于 `(-32000, -32000)`，并在 `WM_WINDOWPOSCHANGING` 与 `WM_NCCALCSIZE` 中锁定离屏位置与 `SWP_NOACTIVATE`（不调用 `SetForegroundWindow` 与 `MoveFocus`，关闭全局热键与托盘），通过 `ICoreWebView2::AddScriptToExecuteOnDocumentCreated` 注入只读探针并经 `window.chrome.webview.postMessage` 回传实测结果。

### 2.2 真实服务冷启动、既有接口与进程 RSS

| 指标 / 接口 | 实测结果 | 说明 |
|---|---:|---|
| 进程冷启到端口监听（`spawn_to_listen_ms`） | **2,832.06 ms** | 含 Python 解释器启动与 `aiohttp`/`numpy` 导入；进程内 `CompanionServer.start()` 仅 **42.23 ms** |
| 冷启到首个 `GET /api/status` 200 OK | **6,031.63 ms** | 含离线 Breeze 端口 `61363` 的 2 次本地健康/音色探测重试（`/api/status` 耗时 **3,183.39 ms**） |
| `GET /api/audio_purifier`（`_handle_get_audio_purifier`） | **200 OK · 20.36 ms** | `ok=true`，返回 `aec_enabled`、`ns_enabled`、`enrollment`、`cpu_only` 等完整字段 |
| `GET /api/desktop_control` / `/api/screen_vision` | **200 OK · 18.49 / 0.99 ms** | `ok=true` |
| `GET /api/user_habits` / `/api/latency` | **200 OK · 21.09 / 1.07 ms** | `ok=true` |
| `GET /api/skill_teaching` / `/api/skill_library` | **200 OK · 19.99 / 1.00 ms** | `ok=true`，且 `/api/status` 快照均包含 `skill_teaching`、`skill_library`、`audio_purifier` |
| 跨源访问拦截（`Origin: https://evil.example`） | **403 Forbidden** | `/api/status`、`/api/skill_teaching`、`/api/skill_library` 全部返回 403 |
| 服务端进程 RSS（冷启 / WebView2 交互后） | **64.95 MiB** / **65.73 MiB** | 峰值 WorkingSet **86.12 MiB**（退出前 **86.13 MiB**） |

### 2.3 原生 WebView2 首页加载与交互核验

| 验收项 | 实测结果 | 证据摘要 |
|---|---|---|
| 离屏与零抢焦保证 | **通过** | 窗口位置 `[-32000, -32000, 1180, 750]`，`focus_stolen=false`，全程 `GetForegroundWindow()` 零变化 |
| WebView2 控制器就绪与首屏渲染 | **通过** | Controller 就绪 **1,789.27 ms**；`DOMContentLoaded` **1,367.9 ms**；`load` **1,388.5 ms**；`wsOpen` **1,417.1 ms**；收到 WS `init` 快照 **4,558.9 ms**（含离线 Breeze 探测）；首屏渲染完成（双 rAF）**4,617.8 ms** |
| 运行时零报错与零外网 | **通过** | `consoleErrors=[]`、`uncaughtErrors=[]`、`unhandledRejections=[]`、`externalRequests=[]` |
| 最大化 / 还原（`#win-btn-max`） | **通过** | Win32 `IsZoomed` 真实转换 `false → true → false`；`orca:window-state` 尺寸 `787×500 → 1707×912 → 787×500 DIP`；`dataset.windowMaximized` 同步 `false → true → false`；按钮 `aria-label` 同步 `最大化窗口 → 还原窗口 → 最大化窗口` |
| 基础界面交互 | **通过** | 设置抽屉开关（`true → false`）；三标签页切换（`chat`/`diag`/`voice` 全激活）；主题循环（`dark → light → dark`）；三形态切换（`particle`/`ring`/`face`）；布局切换（`compact → wide → compact`） |
| 旧 D6 视觉记忆入口封闭 | **通过** | 旧 DOM 开关数 **0**；仅存隐藏 `#visual-memory-answer`；提交 `/刚才` 与 `刚才画面有什么变化？` 后 `wsSentDelta=0`；同源 WS 发 `visual_memory(op="enable", seq=1, confirmed=true)` 返回 `{"type":"visual_memory","seq":1,"enabled":false,"count":0}`；服务端 `grab_calls=0`、`screen_vision_frames_sent=0`、`visual_memory_available=false` |
| WebView2 子进程树 RSS（峰值 / 退出后） | **583.07 MiB**（6 进程） / **0 残留** | 按临时 `UserDataFolder` 命令行严格匹配统计；关闭后残留进程数为 **0** |

---

## 3. D7 / D8 真实本地 HTTP + WebSocket 端到端验收

### 3.1 核心链路验收矩阵

服务端运行于独立临时目录与随机端口 `127.0.0.1:54040`（`os_desktop_calls=0`、`screen_grab_calls=0`）。为严格禁止真实桌面键鼠注入，D8 执行器回调在测试子进程内接入内存仿真执行器与可信本地探针校验器（不修改任何生产源码），所有请求均真实走过 `aiohttp` HTTP 路由（`/api/skill_teaching`、`/api/skill_library`）与真实 TCP loopback WebSocket（`/ws`）。

| 模块 | 验收项 | 协议通道 | 实测结果 | 关键核验证据 |
|---|---|---|---|---|
| **D7** | 主动示教完整闭环与落盘 | HTTP + WS | **通过** | `start_active` → WS `record_step`（含坐标+UIA、`type_text` 参数化）→ `finish` → `edit_draft`（改名/增槽/挂接备用）→ `confirm_draft(confirmed=True)` 落盘 `taught-skills.json`（`skill_6b440dc51a`，4,026 B） |
| **D7** | 接管纠正单步修补 | HTTP + WS | **通过** | `start_takeover(patch_skill_id, patch_step_id, failed_effect_status="FAILED")` → `record_step` → `finish` → `confirm_draft(True)`，原技能原地修补并升至 `revision=2`（`search_box_v2`） |
| **D7** | 敏感输入与敏感窗口拦截 | HTTP | **通过** | 密码框（`passwordbox`/`is_password`）与含 `user@example.com`/支付密码步骤均自动 `paused` 且拒写；敏感标题窗口（`1Password 密码库`）拒绝 `resume`（400） |
| **D7** | 未确认不落盘 | HTTP | **通过** | `confirmed=False` 与 `confirmed="true"` 均 400 拒绝；未确认草稿 `draft_74bfb4c862` 未写入磁盘 `taught-skills.json` |
| **D7** | 外部/跨源 `source` 与 `seq` 门控 | HTTP + WS | **通过** | HTTP `source`/`Source` 均 400，跨源 `Origin` 403；WS 带 `source` 静默拒绝；WS 重放相等/更小 `seq` 静默拒绝 |
| **D7** | 断连 / 撤权 / 急停即时清空 | HTTP + WS | **通过** | WS 断连（`ws_disconnected`）、关闭桌面控制（`gui_emergency_stop:desktop_control_disabled`）、急停（`live_acceptance_estop`）均立刻清空活跃会话与未确认草稿 |
| **D7** | 落盘 JSON 零敏感/死坐标/像素 | 磁盘直读 | **通过** | 读取临时 `taught-skills.json` 通过 `_assert_safe_persisted_payload`，12 类禁止字样（原始明文、`x_px`/`y_px`/`x_norm`/`y_norm`/`coords`/`window_rect`/`hwnd`/`jpeg_bytes`/`data:image`/`keystrokes`/`mouse_stream`）**0 命中** |
| **D8** | 技能库 CRUD / 元数据 / 脱敏导出 | HTTP + WS | **通过** | `list` 筛选、WS `detail`、`set_enabled`（非布尔 400）、`edit_metadata`（槽位增改删+引用槽位 400 保护）、`revisions`（6 版）、`export`（`redacted=true`，零明文/死坐标/像素） |
| **D8** | Lv.0–Lv.4 规划与执行门控 | HTTP + WS | **通过** | Lv.0 未确认草稿硬拦截（`unconfirmed_draft_blocked`）；Lv.1 未确认拒绝；经真实可信本地执行逐级升级 `[1 → 2 → 2 → 3 → 3 → 3 → 4]`；Lv.3/Lv.4 低风险免确认自动执行（`model_calls=0`） |
| **D8** | 高风险步骤强制确认与参数掉包拒绝 | HTTP | **通过** | 含「对外发送」步骤技能升至 **Lv.4** 后仍强制暂停返回 `need_confirm` + `step_confirm_id`；伪造 `skip_confirm`/`override_risk` 均 400；Lv.1 `plan_id` 与 Lv.4 `step_confirm_id` 参数掉包均硬拦截（`stale_context`）且后者立即失效凭据并自动降回 Lv.2 |
| **D8** | 伪造 `window` 拒绝 | HTTP + WS | **通过** | HTTP `plan`/`execute` 与 WS `plan` 传入外部 `window` 均拦截并返回 `window_spoof_blocked` |
| **D8** | 修改 `scope` 自动降级 | HTTP | **通过** | Lv.4 技能 `edit_metadata` 修改 `scope` 后立刻自动降回 **Lv.2**（`reason="scope_edited"`、`autonomous_execution_enabled=false`） |
| **D8** | 路径统计与“仅建议不自改” | HTTP + WS | **通过** | Lv.4 主路径无副作用 `FAILED` 切换安全备用成功 2 次，`path_stats` 准确累计并生成 `status="pending", auto_applied=false` 建议，默认主路径仍为 `click` 未自改；仅显式 `apply_optimization(confirmed=True)` 后切换为 `hotkey` 并递增 `revision=5` |
| **D8** | 删除清理 | HTTP | **通过** | 全部测试技能 `delete` 后内存技能数 **0**、磁盘 `taught-skills.json` 技能数 **0** |

### 3.2 真实本地 HTTP / WS 端到端 RTT 与进程 RSS（与离线合成指标区分）

> **口径区分**：下表「真实本地实测」基于真实独立 `server.py` 进程与真实 `127.0.0.1` TCP/HTTP/WS 协议栈（含 JSON 编解码、同源校验、线程切换及磁盘原子写盘）；D7/D8 既有文档中的合成基准为同进程纯内存调用（无 TCP/HTTP/WS 往返），两者口径不可混用。

| 指标 | 样本 / 口径 | P50 (ms) | P95 (ms) | 均值 (ms) | 对照（离线合成指标） |
|---|---|---:|---:|---:|---|
| 真实 HTTP `GET /api/skill_library` | n=100（预热 10，loopback） | **0.499** | **0.607** | 0.507 | 离线无 HTTP 栈 |
| 真实 HTTP `POST /api/skill_library` (`list`) | n=100（预热 10，loopback） | **0.625** | **0.757** | 0.639 | 离线 `library_list_export` P50 0.347 / P95 0.400 ms |
| 真实 HTTP `POST /api/skill_library` (`export`) | n=100（预热 10，含深度门禁） | **1.258** | **1.469** | 1.287 | 同上（真实含 HTTP 序列化与往返） |
| 真实 HTTP `POST /api/skill_teaching` (`status`) | n=100（预热 10，loopback） | **0.751** | **0.927** | 0.764 | 离线无 HTTP 栈 |
| 真实 WS `skill_teaching` (`status`, 递增 `seq`) | n=100（预热 10，loopback） | **0.708** | **0.837** | 0.728 | 离线无 WS 栈 |
| 真实 WS `skill_library` (`list`, 递增 `seq`) | n=100（预热 10，loopback） | **0.505** | **0.607** | 0.512 | 离线无 WS 栈 |
| 真实 WS `skill_library` (`execute`, Lv.4 含落盘) | n=100（预热 10，内存仿真执行器 + 真实磁盘原子写，0 模型调用） | **4.094** | **4.744** | 4.285 | 离线 `lv4_local_skill_with_persist` P50 1.647 / P95 2.029 ms（差值主要来自真实 WS/线程调度与落盘 I/O） |

- **服务端进程 RSS（Win32 `WorkingSetSize`，区别于 `tracemalloc`）**：
  - 阶段 2 冷启后：**66.95 MiB**（峰值 87.55 MiB）
  - D7/D8 全套功能验证后：**67.86 MiB**（峰值 87.55 MiB）
  - 770 次 HTTP/WS 往返压测后：**68.04 MiB**（峰值 87.55 MiB，全程净增仅 **+1.09 MiB**）

---

## 4. 前端入口现状盘点与 D7 / D8 可视 UI 缺口

经核查 `web/index.html`、`web/app.js`、`web/visual-memory.js`、`web/window-shell.js` 当前实现：

### 4.1 已有前端入口盘点

| 区域 / 文件 | 已有可视入口 | 对应后端通道 | 当前状态 |
|---|---|---|---|
| 顶栏与窗口壳（`web/index.html`, `web/window-shell.js`） | 标题栏拖拽、最小化/最大化/还原/关闭、Mini Orb / 浮窗 / 三栏指挥台切换、主题切换、屏幕视觉状态按钮、连接与延迟诊断胶囊 | WebView2 `window_control` / `orca:window-state` | 正常可用 |
| 主舞台与底部交互（`web/index.html`, `web/app.js`） | 三形态核心舞台（圆脸/粒子球/Japlos 环）、F8 按住说话、连续对话开关、停止/打断、快捷文本输入栏（含 `/take_note` 快捷指令）、多窗口消歧卡片、普通对话确认条 | `/ws`、`/api/text_input`、`/api/desktop_control/select_window` | 正常可用 |
| 抽屉 Tab 1「音色预设」 | 语音生成模式（极速/表现力）、音色预设 CRUD、Breeze 音色库列表与试听 | `/api/presets`、`/api/tts_mode`、`/api/breeze/voices`、`/api/audition` | 正常可用 |
| 抽屉 Tab 2「对话与后端」 | 语音引擎模式（本地双脑 / Gemini Live）、**桌面快手操控（Computer Use + 边说边抢跑 + GUI 模型测试 + 紧急停止）**、**个人习惯与软件经验（D4/B3 本地卡片）**、**屏幕视觉（按需看屏/持续盯屏）**、**音频净化与主人声纹门禁**、对话后端、Orca 目标、双脑分流、停顿容忍/Smart Turn/热词/语气词 | `/api/voice_engine`、`/api/desktop_control`、`/api/user_habits`、`/api/screen_vision`、`/api/audio_purifier` 等 | 正常可用 |
| 抽屉 Tab 3「动效与诊断」 | 主题/粒子幅度/降动效、状态演示按钮、实时音频与服务诊断、全链路分段延迟瀑布表 | `/api/status`、`/api/latency` | 正常可用 |
| 旧 D6 视觉记忆入口（`web/visual-memory.js`） | 仅保留隐藏 `#visual-memory-answer` 与 `/刚才`、`刚才画面有什么变化？` 本地拦截拒绝（`isTrusted` 校验） | 无（禁止发 WS / 抓帧 / 回退聊天） | 已按 D6 规范封闭 |

### 4.2 D7 / D8 尚未做成可视 UI 的交互缺口（供产品决策）

当前 `server.py` 与 `relay_bridge.py` 已在 `/api/status`、WS `init` 快照及独立 `/api/skill_teaching`、`/api/skill_library` 和 WS `skill_teaching` / `skill_library` 通道完整就绪，并推送 `skill_teaching_updated` / `skill_library_updated` 事件；但 **`web/index.html` 与 `web/app.js` 尚未接入任何 D7/D8 DOM 面板或事件处理**，主要缺口如下：

| 缺口模块 | 缺失的可视交互能力 | 对应已有后端接口（已实机验通） | 建议优先级 |
|---|---|---|---|
| **D7 示教悬浮条 / 状态指示器** | 开始/暂停/继续/结束/取消主动示教与接管纠正按钮、录制步骤实时计数、敏感上下文自动暂停醒目提示与恢复入口 | `POST /api/skill_teaching` / WS `skill_teaching`（`start_active` / `start_takeover` / `pause` / `resume` / `record_step` / `finish` / `cancel`） | 高 |
| **D7 草稿编辑与显式确认卡** | 展示待确认语义草稿（技能名、范围、槽位、步骤、待确认疑点 `uncertainties`、高风险锁标识）、在线改名/删改步骤/挂接备用、显式勾选「确认保存」或「丢弃草稿」 | `edit_draft` / `confirm_draft(confirmed=True)` / `discard_draft` | 高 |
| **D8 个人技能库管理页（建议放抽屉新卡或独立区）** | 技能列表与筛选（按应用/启用态/熟练度 Lv.1–Lv.4）、启停开关、详情与步骤风险查看、元数据/槽位编辑、修订历史查看、一键脱敏导出（JSON 下载）、删除确认 | `GET/POST /api/skill_library` / WS `skill_library`（`list` / `detail` / `set_enabled` / `edit_metadata` / `revisions` / `export` / `delete`） | 高 |
| **D8 执行计划预览与高风险步骤二次确认弹窗** | Lv.1–Lv.2 展示完整执行计划与参数输入并确认 `plan_id`；任意等级（含 Lv.4）遇高风险步骤弹窗展示风险理由与冻结参数并确认 `step_confirm_id` | `plan` / `execute(plan_id / step_confirm_id, confirmed=True)` | 高 |
| **D8 路径统计与优化建议确认条** | 展示主/备路径成功率与耗时统计；对 `pending` 优化建议提供「查看对比 / 确认采纳 / 忽略」按钮（严禁静默切换） | `apply_optimization(confirmed=True)` / `dismiss_optimization` | 中 |

---

## 5. 人工隔离体验启动与手验步骤（不碰主服务）

以下命令均使用 **独立临时目录 + 独立空闲端口 + 独立临时 WebView2 配置文件 + `--no-lock --no-tray --no-global-hotkey --offline-breeze --no-breeze-autostart`**，不会读取/修改真实 `%LOCALAPPDATA%\Orca Voice Companion`，也不会干扰正在运行的 Parasite 或 Breeze 主服务。

### 5.1 一键启动隔离原生 WebView2 窗口（体验完整 UI，零主服务影响）

在 PowerShell 中进入项目根目录运行：

```powershell
Set-Location <path-to-orca-voice-companion-ui>
$tmp = Join-Path $env:TEMP ("parasite-manual-ui-" + [guid]::NewGuid().ToString("N").Substring(0,8))
New-Item -ItemType Directory -Force -Path "$tmp\LocalAppData","$tmp\RoamingAppData","$tmp\Temp" | Out-Null
$userSite = python -c "import site; print(site.getusersitepackages())"
$env:PYTHONPATH = "$PWD;$userSite"
$env:USERPROFILE = $tmp; $env:LOCALAPPDATA = "$tmp\LocalAppData"; $env:APPDATA = "$tmp\RoamingAppData"

# 启动独立端口(示例 18765) + 隔离原生 WebView2（关闭窗口自动退出后端）
python -X utf8 -B launcher.py --port 18765 --no-lock --no-tray --no-global-hotkey --fake-mic --skip-asr-warm --offline-breeze --no-breeze-autostart --breeze-url http://127.0.0.1:18799
```

> **提示**：
> - 上述命令中 `--fake-mic` 保证绝不触碰麦克风 WinMM 硬件；同时在 `relay_bridge.py` 中 `fake_mic=True` 默认将 `taught-skills.json` 设为纯内存模式（不落盘）。若希望在隔离目录里手验 D7/D8 **真实落盘至临时 `taught-skills.json`**，请使用下方 5.2 节的纯后端隔离命令。
> - 关闭体验窗口后，可执行 `Remove-Item -Recurse -Force $tmp` 清理临时目录。

### 5.2 手验清单（窗口内 + 本地 API 快速试用 D7/D8）

1. **首页与窗口交互手验**（在 5.1 弹出的隔离窗口内）：
   - 点击右上角「最大化 / 还原」图标、切换「展开指挥台 / 收起浮窗」、点击齿轮打开「设置与音色」抽屉并依次切换 3 个标签页。
   - 在抽屉「对话与后端」核对「桌面快手操控」「个人习惯与软件经验」「屏幕视觉」「音频净化与主人声纹门禁」均正常显示。
   - 在底部快捷输入框输入 `/刚才` 并回车，确认仅在本地弹出封闭提示，不进入对话且不触发截屏。
2. **D7 / D8 真实同源本地 HTTP 手验**（另开一个 PowerShell，指向 5.1 的 `http://127.0.0.1:18765`）：

```powershell
$base = "http://127.0.0.1:18765"
$hdr = @{ Origin = $base; "Content-Type" = "application/json" }

# 1) 检查 /api/status 与 /api/audio_purifier
Invoke-RestMethod "$base/api/audio_purifier" | ConvertTo-Json -Depth 3

# 2) D7：主动示教 -> 录 1 步 -> 结束生成草稿 -> 显式确认保存
Invoke-RestMethod -Method Post "$base/api/skill_teaching" -Headers $hdr -Body '{"op":"start_active","name":"示例居中技能","scope":{"app_name":"Chrome","process_name":"chrome.exe"}}'
Invoke-RestMethod -Method Post "$base/api/skill_teaching" -Headers $hdr -Body '{"op":"record_step","step":{"action":"window_action","window_action":"center","goal":"居中当前窗口","d6_receipt":{"ok":true,"effect_status":"SUCCESS"}}}'
$fin = Invoke-RestMethod -Method Post "$base/api/skill_teaching" -Headers $hdr -Body '{"op":"finish"}'
$draftId = $fin.draft.draft_id
$saved = Invoke-RestMethod -Method Post "$base/api/skill_teaching" -Headers $hdr -Body (@{ op="confirm_draft"; draft_id=$draftId; confirmed=$true } | ConvertTo-Json)
$skillId = $saved.skill.skill_id

# 3) D8：技能列表、脱敏导出、验证伪造 window 被拦截、清理删除
Invoke-RestMethod -Method Post "$base/api/skill_library" -Headers $hdr -Body '{"op":"list"}' | ConvertTo-Json -Depth 4
Invoke-RestMethod -Method Post "$base/api/skill_library" -Headers $hdr -Body (@{ op="export"; skill_id=$skillId } | ConvertTo-Json) | ConvertTo-Json -Depth 5
try { Invoke-RestMethod -Method Post "$base/api/skill_library" -Headers $hdr -Body (@{ op="plan"; skill_id=$skillId; window=@{hwnd=1} } | ConvertTo-Json) } catch { $_.Exception.Message }
Invoke-RestMethod -Method Post "$base/api/skill_library" -Headers $hdr -Body (@{ op="delete"; skill_id=$skillId } | ConvertTo-Json)
```

---

## 6. 已知限制与验后清理确认

- **执行器与 Breeze 隔离边界**：本次实机验收为严守零真实桌面键鼠注入与零触碰主 Breeze 服务红线，Stage 1/2 将 `breeze_base_url` 指向未监听临时 loopback 端口（因此 `/api/status` 与 WS `init` 含 ~3.1s 离线 Breeze 重试耗时，属 `breeze_client.py` 预期行为）；Stage 2 的 D8 本地动作执行器为内存仿真回调，真实桌面 UIA 定位与 Win32 注入耗时不在本次隔离实测范围内。
- **D7/D8 前端可视面板尚未建设**：目前用户仅能通过同源本地 HTTP/WS 调用 D7/D8 全部能力，可视 UI 入口待按第 4.2 节缺口表排期实现。
- **进程与临时目录零残留确认**：
  - Stage 1（`server_pid=33788` + 6 个 WebView2 子进程）：退出后 `residual_processes_after_cleanup = []`，`tmp_root_exists_after_cleanup = false`。
  - Stage 2（`server_pid=19720`）：退出后 `residual_processes_after_cleanup = []`，`tmp_root_exists_after_cleanup = false`。

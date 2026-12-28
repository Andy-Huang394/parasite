<p align="center">
  <img src="web/assets/parasite-icon.png" alt="parasite icon" width="112" height="112" />
</p>

<h1 align="center">parasite · Orca Voice Companion UI</h1>

<p align="center">
  <strong>本地 CPU 语音识别 · 三层双脑实时编排 · 极简原生桌面语音伴侣</strong>
</p>

<p align="center">
  <img alt="Platform" src="https://img.shields.io/badge/Platform-Windows%2011%20%7C%20WebView2-0ea5e9?style=flat-square" />
  <img alt="Python" src="https://img.shields.io/badge/Python-3.12%2B-3b82f6?style=flat-square" />
  <img alt="Local Speech" src="https://img.shields.io/badge/ASR%20%2B%20VAD%20%2B%20Turn-CPU%200%20VRAM-10b981?style=flat-square" />
  <img alt="License" src="https://img.shields.io/badge/License-MIT-a78bfa?style=flat-square" />
</p>

---

**parasite** 是一个面向 [Orca](https://onorca.dev) 与通用 LLM 对话后端设计的轻量级 Windows 原生语音伴侣前端。它在本地 CPU 零显存运行完整的 **Silero VAD + Qwen3-ASR-0.6B + Smart Turn v3.2** 语音理解链路，搭配 **Breeze TTS 2** 实时流式语音合成，并通过**三层双脑架构**将「毫秒级快脑闲聊」与「后台慢脑 Orca Agent 并行执行」无缝融合在一颗极简白脸黑眼桌面悬浮球中。

## 界面预览

> 以下全部截图均由无头 Edge 在 `--offline-breeze --fake-mic` 隔离演示模式下实时渲染采集，不包含任何真实用户会话数据。

### 1. 宽屏指挥台（1180 × 720 · 深色 / 浅色双主题自适应）

<table>
  <tr>
    <td align="center" width="50%">
      <img src="docs/images/command-center-1180x720.png" alt="Wide Command Center Dark 1180x720" />
      <br /><sub>黑夜模式 · 白脸黑眼 / 暖香槟金 Japlos 环</sub>
    </td>
    <td align="center" width="50%">
      <img src="docs/images/command-center-light-1180x720.png" alt="Wide Command Center Light 1180x720" />
      <br /><sub>白天模式 · 纯黑圆球白眼 / 深暖铜 Japlos 环</sub>
    </td>
  </tr>
</table>

### 2. 紧凑桌面浮窗（460 × 720）与纯圆白脸黑眼流量球

<table>
  <tr>
    <td align="center" width="60%">
      <img src="docs/images/compact-float-460x720.png" alt="Compact Float 460x720" width="360" />
      <br /><sub>紧凑桌面浮窗（460 × 720）</sub>
    </td>
    <td align="center" width="40%">
      <img src="docs/images/mini-orb-white-face.png" alt="White-Face Black-Eye Mini Orb" width="260" />
      <br /><sub>62px 纯圆透明流量球 + 自适应内向气泡</sub>
    </td>
  </tr>
</table>

---

## 核心亮点

- **v48 本机零模型费用「半句抢跑预执行（Speculative Early-Act）」（`speculative_early_act.py`，`backend_version=48`）**：
  - **说话中途提前动起来（Skydive 体验最后一块拼图）**：在 Gemini Live 全双工模式下实时监听 `inputTranscription` 增量流，零云端模型费用、零新增第三方依赖；总开关 `speculative_early_act_enabled` 默认开启并独立持久化在 `%LOCALAPPDATA%\Orca Voice Companion\speculative-early-act.json`（绝不覆盖 `desktop-control.json`），同时严格受 `desktop_control_enabled`、`emergency_stop()` 与人类接管状态硬约束；
  - **100% 可逆、零副作用三类安全起手白名单 + 否定词与防截断双护栏**：
    - 仅匹配明确可逆的起手动作：① 打开明确已知应用（复用 `desktop_actions.py` L1 运行窗 / L2 应用索引与别名词典，涵盖 Chrome/谷歌浏览器、Edge/浏览器、QQ音乐、微信、记事本、计算器、VS Code、Obsidian、资源管理器、高德地图、百度地图等）；② 切换单目标明确窗口（若命中多窗口消歧或无匹配窗口则静默跳过，交由完整句正常询问）；③ 直开含完整常见顶级域名（`.com`/`.cn`/`.org`/`.io`/`.net`/`.dev`）的 `http`/`https` 安全网址（拒绝危险协议）；
    - 绝不猜测、绝不对关闭窗口/删除/发送/付款/输入/点击等不可逆或副作用动作抢跑；遇 `别`/`不要`/`取消`/`不是`/`先别` 等否定词立即抑制并计数；需在实体后出现停顿/衔接词（`帮我`/`搜`/`查`/`找`/`放`/`看`/`然后`/`去`/`里`/`，`/`。`）或文本长度稳定 `~220ms` 防抖后再触发，杜绝半截词误触；
  - **10 秒同轮去重与 `gui_agent` 无缝衔接**：维护 10 秒抢跑记录表确保同一目标绝不重复执行；随后完整 `operate_desktop(goal=...)` 到达时，若首步 `fast_path` 为重复 `open_app`/`focus_window`/`open_url` 则直接复用跳过，进入视觉闭环时自动在首轮上下文注入「前置起手动作已提前完成，无需重复打开，直接执行后续目标」；通过 WebSocket 推送 `speculative_early_act_event` 给前端状态条实时提示，并在抽屉 Tab 2「桌面快手操控（Computer Use）」卡片提供「边说边抢跑」开关与命中次数显示（明暗双主题一致）。
- **v47 根治失效 `sessionResumption.handle` 握手被拒 + Tab 2 实时联动本地 Breeze 音色下拉框（`backend_version=47`）**：
  - **根治带失效 `sessionResumption.handle` 握手被拒报错（`gemini_live_client.py` + `relay_bridge.py`）**：
    - **配置指纹感知主动清 Handle**：`GeminiLiveClient` 改用不可变配置指纹 `(ws_url, model, voice_name, thinking_level, system_prompt)`，彻底消除就地修改配置对象时未检测到变更的隐蔽缺陷；只要 `voice_name`、`model`、`thinking_level` 或 `system_instruction` 变更，立即调用 `clear_resumption_handle(reason="config_changed")` 清空旧 handle，确保新配置以干净全新会话建连；
    - **握手失败自动清 Handle 立即干净重试**：当携带旧 `sessionResumption.handle` 建连但在收到 `setupComplete` 前即断线或被拒（如服务端拒绝过期 handle 返回 `1008`/`1011` 或直接关闭连接），不误记为 `idle_disconnect`、不触发并发自动重连，而是自动清空该失效 handle（记录 `stale_handle_cleared_count += 1` 与 `last_stale_handle_reason`）并立刻发起一次不带 handle 的全新连接重试（单次建连最多自动重试 1 次，绝不死循环）；
    - **状态快照可观测**：在 `session_resumption` 快照与 `/api/status` 中实时暴露 `stale_handle_cleared_count`、`last_stale_handle_reason` 与 `last_handle_clear_reason`。
  - **抽屉 Tab 2 实时联动「本地 Breeze 音色下拉框」（`web/index.html` + `web/app.js` + `web/styles.css` + `server.py`）**：
    - 在 Tab 2 Gemini Live 卡片「播报声音源」开关下方，选为「本地 Breeze 定制音色」时自动展开简洁的「当前本地 Breeze 音色」下拉框与一键「试听」按钮（明暗双主题纯净样式零波浪纹）；
    - 与 Tab 1 共享完全一致的本机 Breeze 已保存音色列表，选中即刻更新后端当前生效音色并双向实时同步 Tab 1 下拉框与音色徽章，全程无需重连 Gemini Live WebSocket。
- **v46 Gemini Live 接入本地 Breeze 定制音色播报 + 纯本地三层用户习惯与软件经验记忆（`backend_version=46`）**：
  - **Gemini Live「本地 Breeze 定制音色」播报开关（`gemini_live_client.py` + `relay_bridge.py` + `server.py` + `web/`）**：
    - 新增可持久化开关 `live_voice_output`（`gemini_native` 云端原生音色，默认保持向后兼容 ↔ `local_breeze` 本地 Breeze 定制音色），抽屉 Tab 2 Gemini Live 区域新增液态分段切换控件并实时展示当前生效的 Breeze 音色名，支持运行时即时切换无需重启或断连；
    - 切至 `local_breeze` 后完整保留 `gemini-4-live` 全双工连接、实时打断、看屏与 `operate_desktop` 工具调用，静默丢弃云端下行 24kHz PCM 防止重叠双声；
    - 实时截获流式下行 `outputTranscription`（及模型文本增量兜底）送入 `LiveBreezeSentenceSplitter`（短句合并保护：少于 8 个有效字符的「好。」「嗯。」暂存并入下一短句避免单字卡顿；遇句号/问号/感叹号或长句遇逗号且累计 >= 12 字立刻送本地 Breeze TTS 边合边播，`turnComplete` 自动冲刷尾句）；
    - 触发 `live_interrupted` / Esc / 插话打断时毫秒级清空待合成队列、中止当前 Breeze 流并清空前端播放器缓冲；若本机 Breeze 离线不可用，保持 Live 会话在线并弹出优雅降级提示与「一键切回 Gemini 原生音色」按钮。
  - **纯本地三层用户习惯与软件经验记忆（`user_habits.py` + `gui_agent.py` + `desktop_actions.py` + `server.py` + `web/`）**：
    - 独立持久化在 `%LOCALAPPDATA%\Orca Voice Companion\user-habits.json`（绝不进 git，零个人路径，零第三方依赖）：
      1. **场景默认软件映射（`intent_defaults`）**：内置听歌/播歌（`music`）、查网页/资讯（`browser`）、聊天/发消息（`chat`）、记笔记/知识库（`notes`）、写代码/看项目（`code`）五大高意图分类，支持本机通用应用探测与手动覆盖锁定；
      2. **静默被动学习（Passive Habit Learning）**：`gui_agent` / `desktop_open_app` / 多窗消歧每次成功完成任务自动为 `(intent, app_name)` 计次 `+1`，达到 `>= 2` 次且领先其他软件时自动升为默认偏好；支持口头声明（如「以后听歌都默认用 QQ 音乐」）立即写入锁定；
      3. **单软件小经验笔记（`app_notes`）**：仅限已知软件名或别名，每个软件最多两行、共 220 字。设置卡可手动替换、查看、删除，或在文字输入栏键入 `/take_note Chrome：按 Ctrl+L 聚焦地址栏` 并确认追加（重复行不写入）。不从语音、画面、网页、工具输出或模型推断自动记录。关闭笔记开关后停止保存和注入，已有笔记仍可查看、删除。
    - **省 Token 精准注入**：Gemini Live 建连时仅注入 3–5 行「用户场景默认软件表」；`gui_agent` 执行操作时每个任务至多一次将目标匹配的 `app_notes` 随现有请求发给所选 GUI 模型（可能是云端），仅作参考，不代表操作授权；进程与目标不符、只有窗口标题或场景默认值时不注入；新增 `/api/user_habits` 接口与抽屉 Tab 2 可折叠「个人习惯与软件经验（本地保存）」明暗双主题卡片。
- **v45 极速流式「一行一指令」边吐边执行 + 20ms 零模型即时指令层（`backend_version=45`）**：
  - **SSE 流式「一行一指令」边吐边执行（Streaming Line-Command Grammar，`gui_agent.py`）**：
    - 新增极简流式指令文法解析器（`parse_line_command`，大小写不敏感、引号感知），支持 `click` / `double` / `right`、`type text [enter] [clear]`、`press KEY[+KEY]`、`scroll DY [X Y]`、`drag X1 Y1 X2 Y2`、`open` / `focus` / `url` / `search`、`window minimize|maximize|restore|shrink|enlarge|snap_left|snap_right|center|show_desktop [target]`、`annotate box|arrow|label ...` / `clear_annotate`、`wait MS`、`confirm summary`、`done summary`、`failed reason`；
    - `openai_compat`（`stream=True`）与 `gemini_native`（`:streamGenerateContent?alt=sse`）均升级为实时流式读取：每收到完整换行符 `\n` 瞬间立刻解析并实时派发给 `desktop_actions.desktop_act`（完整经过安全护栏、人类接管检测、虚拟 AI 光标滑行、Pointer Lease、单坐标系 `explicit_bbox` 绑定与点击前像素校验），不等整段回复生成完；
    - 遇到 `done` / `failed` / `confirm` 或人类接管 `paused_by_user` / 急停 / `stale_target` 时立即关闭底层流连接，零浪费后续 Token；若模型或测试桩仍输出 JSON，无缝自动回退现有 `parse_vision_plan_json` 逻辑（100% 向后兼容）；
    - 在 `gui_agent.last_event`、`stats` 与 `/api/status` 中新增 `first_action_ms`（从发起视觉请求到首条动作开始执行的毫秒数）与 `stream_lines_executed` 计数。
  - **20ms 零模型即时指令层（Instant Commands，`gui_agent._match_fast_path` + `desktop_actions.py`）**：
    - **浏览器安全上下文感知**：实时检测当前前台业务窗进程（`chrome.exe` / `msedge.exe` / `firefox.exe` / `brave.exe` / `arc.exe` / `opera.exe`），仅在浏览器前台时本地直发安全浏览器快捷键（下一个/上一个标签页 `ctrl+tab`/`ctrl+shift+tab`、新建标签页 `ctrl+t`、刷新 `ctrl+r`、后退/前进 `alt+left`/`alt+right`、网页放大/缩小/恢复缩放 `ctrl+=`/`ctrl+-`/`ctrl+0`、页面查找 `ctrl+f`），非浏览器窗口安全回退视觉模型绝不乱按；
    - **滚屏与 15 秒记忆微调**：零模型直达「往下滑 / 向下滚 / 向上滑 / 往上滚 / 滚到底 / 回到顶部」，并记住最近 15 秒内的上次滚动方向与幅度，支持「再来一点 / 再滚一点」（半幅微调）与「继续滑 / 继续滚」（同向续滚）；
    - **安全白名单裸域名/URL 直开**：自动识别 `打开 github.com` / `打开 bilibili.com` / `打开 https://...`，经 `http`/`https` 安全协议白名单校验自动补全 `https://` 用默认浏览器毫秒级直开，显式拦截 `javascript:` / `file:` / `data:` 等危险协议；全部即时指令与既有窗口/媒体/应用快手路径统一受 `_run_lock` 与 `abort_epoch` 保护。
- **v44 Skydive 完整手感升级：Act-First 行动优先、前台浏览器边界、`operate_desktop` 非阻塞边说边做与独立透明穿透虚拟 AI 光标（`backend_version=44`）**：
  - **Act-First 行动优先与前后台清晰边界（`gemini_live_client.py` + `gui_agent.py`）**：
    - 重塑 Gemini Live 系统提示词与 5 项工具声明，明确桌面副驾（Act-First Copilot）身份铁律：凡涉及实时信息查询与页面浏览（查天气、搜附近好吃的餐厅/点评、看开源大模型排行榜、查新闻/股价/攻略、打开网页、搜歌播歌、操作任意桌面软件、屏幕画框指路），**严禁凭训练记忆瞎答、严禁口头教用户自己去搜或去点、严禁误派给后台 `dispatch_to_orca`**，一律立刻调用前台 `operate_desktop` 打开浏览器/软件把关键结果页点开展示在用户眼前并汇报亲眼看到的真实结论；
    - 严厉收紧 `dispatch_to_orca` 边界：严格仅限真正耗时的后台工程产出任务（写代码/改项目、生成完整 HTML/网页游戏/长文档报告/PPT、批量处理本地文件、跑命令行测试构建、设 Orca 定时自动化）；
    - `gui_agent.py` 将 `web_search` 与 `open_url` 纳入首轮优先起手规范：查实时信息且当前不在目标网页时，首轮即通过默认浏览器直接打开搜索页/目标页并等待稳定，下一轮看图点开高价值结果页滚动展示核心内容并在 `message` 中汇报真实结论。
  - **`operate_desktop` 非阻塞边说边做（`behavior=NON_BLOCKING` + `WHEN_IDLE` 回传）**：
    - `operate_desktop` 声明升级为 `behavior="NON_BLOCKING"`（与 `dispatch_to_orca` 对齐），`_on_live_tool_call` 收到调用后毫秒级返回异步受理并广播 `operate_desktop_accepted`（允许 Live 立刻口头应答一句如「好，我马上在屏幕上帮你查」同时保持全双工倾听），后台线程同步驱动 `gui_agent.run_goal(...)`；
    - 视觉引擎完成、需确认（`need_confirm`）、多窗消歧（`disambiguation_required`）或被人类打断时，通过 `toolResponse(scheduling="WHEN_IDLE")` 自然回传真实结果不粗暴打断用户；若旧 `operate_desktop` 仍在运行而收到新指令，先有序取消旧任务（沿用 v42 `_run_lock` + `abort_epoch` 保护，旧任务静默 `SILENT` 收尾）再启动新任务，绝不并发踩踏。
  - **Skydive 同款独立透明穿透虚拟 AI 光标（`screen_overlay.py` + `desktop_actions.py`）**：
    - 新增独立 `128×128` 纯 Win32 透明点击穿透分层虚拟光标窗（`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`，支持 `MockVirtualCursorBackend` / `NullBlockedVirtualCursorBackend` 隔离注入，测试期零真实窗口），2× 超采样绘制高 DPI 锐利极简白色主体 + 深色描边 + 淡青/白微光尾迹 AI 指针；
    - 提供 `animate_cursor_to(target_x, target_y, duration_ms=240, click_ripple=True)`（60fps 三次缓动 + 轻弧线平滑滑行与点击涟漪）与 `hide_cursor()`（任务结束、人类接管暂停或 Esc 急停立刻隐藏）；
    - 接入 `desktop_click` / `desktop_act`：每次点击前虚拟 AI 光标先丝滑滑行至落点（滑行期间检测到人类点击/滚轮/按键或 `emergency_stop()` 立刻中止滑行并隐藏虚拟光标绝不点击），到达瞬间再执行 Pointer Lease（~15ms 借用真实指针完成点击并立刻归还主人鼠标原位）并触发点击涟漪，同时完整保留 v43 的 parasite 挡路自动避让（`SW_HIDE → click → SW_SHOWNOACTIVATE`）。
- **v43 实测三项工程缺陷精修、1067px 极速截帧与可插拔 OpenAI / CPA 视觉引擎（`backend_version=43`）**：
  - **过滤挂件小窗与「框/窗/界面」快速缩放（`desktop_actions.py` + `screen_frames.py` + `gui_agent.py`）**：
    - 枚举与自动选定默认前台业务窗口时，显式跳过 `WS_EX_TOOLWINDOW` 扩展样式工具窗、宽高 `< 220×140` 的非最小化迷你挂件，以及 `StatusBarWnd` / `TrayNotifyWnd` / `Shell_TrayWnd` / `Progman` / `WorkerW` / `CEF-OSC-WIDGET` / `Qt51514WxTrayIconMessageWindowClass` 等已知托盘与状态栏小窗，确保无目标词缩放/分屏始终精准落到主业务软件窗口；
    - 扩充 `_WINDOW_ACTION_ALIASES` 与 `_match_fast_path`，全面识别「把框缩小 / 框缩小一点 / 把框变小 / 把框放大 / 框大一点 / 缩小一点 / 放大一点 / 把窗缩小 / 把界面放大」等口语，毫秒级直走原生 `SetWindowPos`。
  - **parasite 浮窗挡路自动短暂避让（`SW_HIDE → click → SW_SHOWNOACTIVATE`）**：当视觉点击坐标落入 parasite 自身置顶浮窗、但下方存在真实非敏感业务软件窗口时，自动执行 `ShowWindow(parasite_hwnd, SW_HIDE)` 极短避让 → 复核下方目标并完成点击与鼠标归位 → `finally` 保证 `ShowWindow(parasite_hwnd, SW_SHOWNOACTIVATE)` 无抢焦恢复；仅当下方无业务窗（纯点 parasite 自身）或命中敏感黑名单窗口时拦截。
  - **1067px 极速截帧与 12s 单轮超时放宽**：`gui_agent.py` 视觉闭环默认以 `max_width=1067, quality=70` 截帧（对齐 1067×600 极速甜点区，显著压低上传体积与视觉 Token 耗时），并将单轮 HTTP 读取超时放宽至 `>=12s`，大幅降低偶发 `read timed out` 中断。
  - **可插拔 OpenAI / CPA 中转站视觉协议（支持 `gpt-6.1-terra`）与连通性探针**：
    - `gui_agent.py` 新增 `provider` 切换：`gemini_native`（默认免费双模型自动兜底）与 `openai_compat`（支持标准 `/v1/chat/completions` 多模态 `image_url` 及 `/v1/responses` 多模态 `input_image` 自动适配/手选，支持自定义 OpenAI 官方或 CPA 中转站 Base URL、预设含 `gpt-6.1-terra` / `gpt-5.4` / `gpt-4o` / `deepseek-vl`、`reasoning_effort=none/low`、可选 `service_tier=fast/auto`）；密钥仅读取指定环境变量名（如 `OPENAI_API_KEY` / `CPA_API_KEY`）或临时内存密钥，**绝不落盘、绝不回显**；
    - 抽屉 Tab 2「桌面快手操控（Computer Use）」升级「GUI 视觉操控引擎」配置区并新增「测试连通性」按钮（`POST /api/desktop_control/test_gui_model`），发最小文本探针返回延迟与状态，明暗双主题一致。
- **v42 前后台冲突治理、窗口精细缩放、通用软件唤起、多窗口消歧与视觉主模型 429 冷却跳过（`backend_version=42`）**：
  - **前后台冲突治理（`relay_bridge.py` + `gui_agent.py` + `desktop_actions.py`）**：
    - **后台交付切焦保护门**：`_handle_deliverable_auto_switch` 在 `do_not_disturb` 之外同步检查 `gui_agent.active`、`desktop_actions.desktop_act_active` 与 `_running_tool`，前台正在执行桌面/GUI 操控时绝不抢焦点到 Orca，改为写入延迟提示队列并推送静默状态提示；
    - **打断与取消同步急停 `gui_agent`**：`_on_live_interrupted`、`_on_live_tool_call_cancellation` 与 `stop()`（Esc）同步调用 `gui_agent.emergency_stop()` 与 `desktop_actions.emergency_stop()`，立刻中止在途视觉 HTTP 请求并释放锁；
    - **`fast_path` 锁与 Epoch 令牌保护**：`gui_agent.py` 将 `fast_path` 与多窗口选定直达全部纳入 `_run_lock` 串行并校验 `abort_epoch`，严禁绕锁并发或误清 `_abort_flag` 引发新旧轮次交叉踩踏；
    - **前后台涉桌面串行协调 & 视觉主模型 429 自动冷却跳过**：前台 `gui_agent.active` 为真时自动串行协调后台涉桌面派活以防争抢剪贴板与焦点；视觉主模型（`gemini-3-flash-preview`）返回 HTTP 429 后启用 600 秒内存级冷却窗口，冷却期内直走 `fallback_model`（`gemini-3.5-flash-lite`），冷却状态实时透出在 `/api/desktop_control` 统计中。
  - **窗口精细缩放（`shrink` / `enlarge` / `resize`）**：`WINDOW_ACTIONS` 与 `desktop_window_action` 新增 `shrink`（默认 0.8）、`enlarge`（默认 1.25）与 `resize`（支持 `scale` 或 `width_pct`/`height_pct`），支持「缩小一点 / 放大一点 / 变小 / 变大 / 调整大小」零视觉延迟直达；最大化/最小化窗口先 `SW_RESTORE` 短暂 settle，再按中心锚点钳制于 `[max(360, work_w*0.25), work_w] × [max(260, work_h*0.25), work_h]` 与多屏 `rcWork` 边界内执行 `SetWindowPos(SWP_NOZORDER | SWP_NOACTIVATE)`，并回读 `GetWindowRect` 校验实际尺寸变化（固定大小或触及最小尺寸下限时如实返回 `resized=False, reason=not_resizable_or_min_size_reached`）。
  - **停用词清洗、3 级通用软件唤起与多窗口消歧**：
    - 自动剥离「当前 / 这个 / 那个 / 一下 / 页面 / 窗口 / 软件 / 应用 / 客户端」等前后缀修饰词并保留子标题关键词辅助打分（如「当前微信登录页面」精准命中微信登录窗）；
    - **L1 运行态优先**（先查可见与最小化顶层窗口，再通过 `CreateToolhelp32Snapshot` + `QueryFullProcessImageNameW` 拉回缩入托盘的 `Weixin.exe` 等运行进程避免重复启动报错）→ **L2 本机全量应用索引缓存**（`AppIndex` 内存缓存 TTL 600s，融合 `Get-StartApps`、开始菜单/桌面 `.lnk` 与注册表 `App Paths`/`Uninstall`，`SAFE_APP_SPECS` 退化为中英同义词词典，危险命令黑名单继续严格生效）→ **L3 模糊 Top-3 候选确认**；`open_app` / `focus_window` 接入零视觉延迟快速路径；
    - **多窗口消歧交互**：`find_matching_windows` 检测到 >=2 个高分同名/同进程窗口且无唯一精确子标题命中时，不盲切而是返回 `disambiguation_required`（含编号候选列表与 30 秒 `selection_token`），支持口语回复编号直达或点击浮窗暗/浅双主题编号窗口选择卡片（`POST /api/desktop_control/select_window`）一键切换并自动关闭卡片。
- **v41 纯 CPU 零显存三层本地音频净化与主人声纹门禁（`audio_purifier.py`，`backend_version=41`）**：
  - **第一关 · 防外放串麦（AEC 回声消除，默认开启）**：通过纯 `ctypes` Windows Core Audio **WASAPI Loopback** 实时回采电脑扬声器输出（16kHz 单声道环形缓冲，无设备/无权限时优雅降级不报错），结合纯 CPU NumPy 分块频域自适应滤波（PBFDAF / NLMS）+ 双讲检测（DTD）+ 相关性残留抑制，实测可将外放音乐/视频串音压制 >25 dB 同时完整保留近端主人正常人声。
  - **第二关 · 环境杂音实时降噪（NS，默认开启）**：80Hz 四阶 Butterworth 高通滤波（去除空调低频嗡嗡声与敲桌震动）+ 50% 重叠 STFT 自适应噪声基底跟踪与决策导向维纳滤波，单帧平均耗时 <0.3 ms（零显存），显著压制风扇/空调/键盘稳态底噪而不损伤人声清晰度。
  - **第三关 · 主人声纹门禁（Speaker Verification，录入后自动开启，未录入默认放行）**：复用现役 `sherpa-onnx` `SpeakerEmbeddingExtractor` 与轻量中文 **3D-Speaker CAM++** ONNX 模型（~27 MB，纯 CPU 零显存，支持 `PARASITE_SPEAKER_MODEL_PATH` 环境变量与 `scripts/download_models.py --only speaker-id` 一键下载）；支持**严格（0.72）/ 均衡（0.60，默认）/ 宽松（0.48）**三档阈值与一键 8 秒声纹录入/重新录入/清除；主人声纹向量严格仅存本地 `%LOCALAPPDATA%\Orca Voice Companion\owner-voiceprint.json`，**绝不上传云端**。同时守护**本地双脑模式**（VAD 语音段结束即校验，非主人直接丢弃不触发 ASR 与 LLM）与 **Gemini Live 模式**（滑窗实时声纹门禁，确认非主人时静音拦截不推给 WebSocket）。
- **v40 GUI 引擎单坐标系零偏移契约、视觉超时/观测性精修与 12 次自救点击预算（`backend_version=40`）**：
  - **单坐标系零偏移契约（`gui_agent.py` + `desktop_actions.py` + `screen_frames.py` + `screen_overlay.py`）**：彻底根治 `screen` 截帧与默认 `window` 点击 `scope` 不一致导致回退 `fallback_top_window` 产生 100+ 像素漂移的问题；`gui_agent` 每轮截帧后提取该帧精确物理 `frame_bbox=[left, top, right, bottom]` 与 `frame_scope`，直接通过 `explicit_bbox` / `explicit_scope` 透传给本轮 `desktop_act` 的全部 `click` / `double_click` / `right_click` / `drag` / `scroll` / `annotate` 步骤（`bbox_source="explicit_frame_bbox"` 优先级最高）；目标应用在前台时优先截 `scope="window"`（字更大、标尺更细），桌面/跨窗场景自动用 `scope="screen"`，且 0–1000 网格标尺绘制（`compute_grid_ruler_pixel`）与物理像素映射在高 DPI 非零偏移窗口下保持 0 像素误差。
  - **视觉请求稳定性与可观测性（`gui_agent.py`）**：核验 `gemini-3-flash-preview` 带图请求原生兼容 `inlineData`、`responseMimeType="application/json"` 与 `thinkingConfig={"thinkingLevel": "low"}`（温态单轮约 2.5–2.8s），将 `maxOutputTokens` 提升至 2048 防止思考+JSON 截断，细化单轮主/备超时预算并在 `audit_log`、`gui_agent.last_event` 与 `/api/status` 中记录脱敏后的 `primary_error_reason` 与每轮 `round_ms` 耗时。
  - **GUI 任务 12 次自救点击预算**：`gui_agent.run_goal()` 每次启动新目标时显式调用 `reset_turn_click_budget(max_steps=12)`，让多步操作与纠偏自救不再被 5 次上限熔断拦死，同时保持普通单次非 `gui_agent` 调用的 5 次安全上限不变。
- **并列双语音引擎一键切换（本地双脑模式 ↔ Gemini Live 全双工 · v39 嘴脑分离）**：默认使用**本地双脑模式**（CPU ASR + Breeze TTS + 三层双脑），可在设置抽屉第 2 页顶部液态墨滴滑块一键切换为 **Gemini Live 全双工**（基于 `aiohttp` WebSocket 直连 `BidiGenerateContent`）：16kHz PCM ~100ms 块实时直推、24kHz PCM 零转码直通播放与电平驱动（不占 Breeze 显存、不占本地 ASR CPU）、实时双语字幕与毫秒级打断清空；v39 采用 **Skydive / sayhand 同款「嘴脑分离」架构**，将 Gemini Live 注册工具大瘦身至 **5 项清晰高层工具**（`operate_desktop`、`look_at_screen`、`dispatch_to_orca`、`check_orca_progress`、`steer_or_cancel_orca`），让实时音频模型专注极速语音对话与高层意图理解。
- **v39 独立通用视觉 GUI 操控引擎（`gui_agent.py` · 免费双模型自动兜底 + 高风险误拦截修复）**：
  - **嘴脑分离视觉闭环（`operate_desktop`）**：将一切桌面 GUI 操控（开/关/最小化/最大化/分屏窗口、搜歌播放、点击打字、网页搜索、透明点击穿透屏幕画框标注）统一交由独立的通用视觉引擎 `gui_agent.py` 闭环执行（支持最多 6 轮、总限时 30s 的「带 0–1000 标尺截帧 → 结构化 JSON 决策 → `desktop_act` 安全执行 → 再次看新图视觉验收」闭环，单步媒体键/快捷窗口/显式关窗内置零视觉开销快速路径；执行期间圆脸小人自动切到深度思考问号 `?` 表情，抽屉 Tab 2 实时展示当前轮次与模型名）。
  - **免费双模型配置与 429/503 自动故障转移**：仅使用 Python 标准库 HTTP + 自动复用系统代理（零新增第三方依赖），默认主模型 `gemini-3-flash-preview`、自动兜底备模型 `gemini-3.5-flash-lite`（同时支持在抽屉 Tab 2 切换 `gemini-3.1-flash-lite-preview` / `gemini-3.5-flash`，非敏感配置持久化至 `%LOCALAPPDATA%\Orca Voice Companion\desktop-control.json` 的 `gui_agent` 字段，零明文密钥），遇到 429/503/超时无缝切换兜底模型并兼容自动回退 `thinkingConfig`。
  - **高风险点击关键词精细化修复**：修复此前 `reason` 含「清空」（如「点击搜索框全选并清空」）被误判为高风险点击的问题；仅当涉及付款/支付/转账/下单/购买/提交订单/删除/彻底删除/卸载/清空回收站/清空数据/清空记录/格式化/对外发送/群发等不可逆操作时触发 30 秒令牌二次确认，「清空搜索框 / 清空输入框」低风险直接放行。
- **v38 0–1000 视觉坐标网格标尺、智能分级回车、`clear_first` 清空重输与 0.45s 点击定位红圈反馈**：
  - **0–1000 视觉坐标网格标尺（`screen_frames.py`）**：`look_at_screen` 截帧默认开启 `grid_overlay=True`（持续盯屏保持默认关闭以免干扰日常视觉）；严格在 64×36 去重哈希与 `_last_frame_image` 原始内存缓存完成后，仅在发往 Gemini Live 的内存 JPEG 副本上用 Pillow 绘制极轻半透明 100 间隔红线、50 间隔四边短刻度与上/左 `100..900` 高对比小胶囊，绝不落盘、绝不污染点击前局部像素块比对缓存，让模型能精准读出搜索框与按钮的十位数中心坐标。
  - **智能分级 `press_enter=True` 与 `clear_first=True`（`desktop_actions.py`）**：精确区分对外发送/支付敏感窗口（`WeChat`/`Weixin`/`QQ.exe`/`TIM`/`Feishu`/`Lark`/`DingTalk`/`Telegram`/`Discord`/`Slack`/`Outlook`/`Thunderbird`/`Foxmail`/邮箱/支付/付款/结算/下单/转账等，严格精确区分 `qq.exe` 与 `qqmusic.exe` 绝不误伤）与非敏感搜索/编辑窗口（`QQMusic.exe`/`CloudMusic`/Chrome·Edge 常规搜索页/资源管理器/VS Code/记事本等）：敏感窗继续强制走 30 秒一次性 `confirmation_token` 口头二次确认，非敏感搜索/编辑窗直接放行回车；新增可选 `clear_first=True` 在粘贴前先发 `Ctrl+A` 全选清空输入框残留文字再 `Ctrl+V` 粘贴。
  - **点击落点 0.45s 定位红圈瞬时反馈（`screen_overlay.py`）**：`desktop_click` 与 `desktop_act` 点击步骤成功后，通过透明点击穿透层（`flash_click_marker`）在真实物理点击坐标处闪现约 0.45 秒定位红圈，不抢焦点、不挡鼠标，一眼看清 AI 落点。
- **v37 圆润方框留白眼镜、问号疑惑深度思考与 sayhand 中层体验（屏幕画框标注 + 批量连招 + 防错点校验 + 不抢鼠标与人类接管即停）**：
  - **悬浮球与主舞台表情精修**：
    - **圆润方框留白眼镜（Squircle）**：戴镜时双竖眼平滑微缩至约 58% 高度（宽约 82%）并自动对齐宽松圆润方框镜片中心（上下左右通透留白、精致鼻梁桥、镜腿微露与 45° 反光微扫），暗/浅双主题自动反色，打开「持续盯屏」开关即刻弹簧戴镜（不依赖 Gemini Live 连线状态），关闭即刻摘下，单次 `look_at_screen` 触发 1.3s 轻巧戴一下再摘下。
    - **深度思考「问号 ? + 朝右上角疑惑凝视」**：处于深度思考、`desktop_act` 连招执行或后台 `bot:parasite` 干活状态时，圆脸轻微歪头、左眼微眯略低右眼略抬望向右上角，并浮现柔和呼吸的清晰圆角问号 `?`；62px 悬浮球在 Win32 `SetWindowRgn` 下通过 `CombineRgn` 动态合并右上角微泡区域，确保问号绝不被窗口裁剪切掉。
  - **透明点击穿透屏幕标注（`screen_overlay.py` + `desktop_annotate`）**：纯 Win32 `ctypes` 分层穿透窗口（`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`），按 `get_last_capture_meta()` 高 DPI 零偏移映射 0–1000 坐标，绝不抢焦点、绝不拦截点击；支持 `draw_box`、`draw_arrow`、`label`、`clear` 四种动作，默认 12 秒自动清除，按 Esc 急停一键清空。
  - **批量连招（`desktop_act(steps)`）、不抢鼠标与防错点安全闭环**：
    - 一次接收多步动作数组（`click`/`double_click`/`right_click`/`drag`/`scroll`/`type_text`/`hotkey`/`open_app`/`focus_window`/`window_action`/`annotate`/`wait`），按序执行并汇总每步 `evidence`。
    - **不抢鼠标（Pointer Lease）**：点击/拖拽/滚动前记录 `GetCursorPos`，动作完成后几毫秒内立刻 `SetCursorPos` 归还原位。
    - **点击前防错点校验**：`screen_frames.py` 在内存中缓存最新一帧 PIL Image（绝不落盘），提供 `compare_patch_at(px, py, radius=32)` 与 `wait_for_screen_settle()`；点击前若前台窗口已切走或目标局部像素突变（弹窗遮挡/按钮移位），立刻拒绝并返回 `stale_target=true` 提示重看最新画面。
    - **人类接管即停**：多步 `desktop_act` 每步前后检测用户键鼠输入或 `emergency_stop()`，一旦检测到立刻中止后续步骤并返回 `paused_by_user=true`。
- **v36 视觉归一化坐标鼠标点击（`desktop_click`）与安全快捷键/媒体键（`desktop_hotkey`）闭环**：
  - **高 DPI 零偏移视觉点击（`desktop_click`）**：`screen_frames.py` 在每次成功截帧时记录内存元数据 `get_last_capture_meta()`（`scope`、物理像素 `bbox`、`window_title`、`hwnd`、`timestamp`），将模型给出的 `0–1000` 归一化坐标无损映射回 DWM 物理屏幕像素（彻底消除 125%/150% DPI 缩放偏差），通过纯 `ctypes` `SetCursorPos + SendInput` 支持左键/双击/右键点击；打通「打开 QQ 音乐 → `look_at_screen` 看图定位搜索框 → `desktop_click` 点击搜索栏 → `desktop_type_text` 搜歌 → `look_at_screen` 确认结果 → `desktop_click` 点播放」的 1–4 步视觉点击闭环。
  - **四重点击安全护栏**：① 严禁点击落入 `parasite` 自身窗口或敏感隐私黑名单窗口（密码管理器/无痕窗口）；② 单轮语音会话内连续自动点击超过 5 步（`max_click_steps=5`，新一轮用户发言自动调用 `reset_turn_click_budget()` 重置）立即熔断拦截并要求用户确认；③ `high_risk=true` 或 `reason` 命中高风险关键词（付款/支付/转账/删除/卸载/清空/确认发送/提交订单等）强制走 30 秒一次性 `confirmation_token` 口头二次确认；④ 全程受总开关与 `emergency_stop()` 急停约束。
  - **零视觉延迟媒体键与安全快捷键（`desktop_hotkey`）**：白名单放行媒体/音量键（`media_play_pause` / `media_next` / `media_prev` / `volume_up` / `volume_down` / `volume_mute`，对应 `VK_MEDIA_*` / `VK_VOLUME_*`）与常用导航/搜索键（`ctrl+f` / `ctrl+l` / `ctrl+a` / `ctrl+c` / `ctrl+v` / `ctrl+z` / `enter` / `esc` / `tab` / `space` / `backspace` / 方向键 / `pageup` / `pagedown`），显式拦截 `alt+f4` / `win+r` / `win+l` / `ctrl+alt+del` / `ctrl+shift+esc` / `shift+delete` 等危险系统组合键。
  - **三层协作分工**：切歌/暂停/调音量优先 `desktop_hotkey`（零视觉延迟）→ 1–4 步明确界面点击走 `look_at_screen` + `desktop_click` 视觉闭环 → 5 步以上超长流程、密集表格或跨软件复杂搬运统一调用 `dispatch_to_orca` 交由后台 `bot:parasite` 慢脑处理。
- **v35 圆脸小人持续盯屏戴/摘眼镜弹簧动效与悬浮球右键快捷项**：
  - **极简圆角细框眼镜与物理弹簧**：为圆脸小人（同时适配 1180×720 / 460×720 主舞台与 62px 纯圆透明悬浮球，明暗双主题自动反色——暗色白脸配纯黑镜框、浅色黑脸配纯白镜框）打造极简圆角细框、精致鼻梁桥、淡色半透明镜片与 45° 反光斜线；开启持续盯屏时眼镜从上方带弹性微过冲滑落并触发轻眨对焦与克制反光微扫，关闭或 Live 断开/切回本地时轻盈上抬淡出摘下；单次按需看屏（`look_at_screen` 或手动抓帧）触发约 1.3 秒的「戴一下看一眼再摘下」反馈；断联敲晕态自动歪斜淡出不遮挡晕眼表情。
  - **悬浮球右键快捷盯屏菜单**：62px 悬浮球右键菜单新增动态切换的「开启持续盯屏（戴上眼镜）/ 关闭持续盯屏（摘下眼镜）」与「看一眼屏幕（1 帧）」快捷项，全程与 `/api/status`、`/api/screen_vision` 及 `screen_vision_event` 实时同步。
- **v34 通用窗口操控与中文软件别名（`desktop_window_action`）**：
  - **7 种低风险窗口动作一键直达**：`minimize`（最小化，优先 `ShowWindow(SW_MINIMIZE)`，兼容 QQ 音乐等自绘/Chromium 窗口自动回退 `PostMessageW(WM_SYSCOMMAND, SC_MINIMIZE)`）、`maximize`（最大化）、`restore`（还原）、`snap_left`（左半屏）、`snap_right`（右半屏）、`center`（屏幕居中）与 `show_desktop`（逐一最小化所有业务窗口并保留 parasite 自身可用）。
  - **多屏高 DPI 精准排版与自保护**：`snap_left`/`snap_right`/`center` 通过 `MonitorFromWindow` + `GetMonitorInfoW` 获取目标显示器真实工作区 `rcWork`，最大化窗口先 `SW_RESTORE` 再 `SetWindowPos`，多屏高 DPI 绝不越界；`query` 留空时按 Z-order 自动定位最靠前的可见非 parasite 业务窗口，严禁误操作 parasite 自身及 `Progman`/`WorkerW`/`Shell_TrayWnd` 等系统桌面壳。
  - **中文常用应用安全别名扩充**：补齐 `QQ音乐`/`qqmusic`、`网易云音乐`/`cloudmusic`、`B站`/`bilibili`、`WPS`、`Steam`、`Discord`、`Telegram`、`Spotify`、`Typora`、`Cursor` 等安全别名，结合开始菜单 `.lnk` 与 App Paths 注册表查找，实现打开与窗口操控一次命中。
- **v33 屏幕视觉（按需看屏 + 可选持续盯屏）与长会话压缩续命**：基于纯 `ctypes` Win32 + `Pillow` 内存流转（`screen_frames.py`，独立配置持久化在 `%LOCALAPPDATA%\Orca Voice Companion\screen-vision.json`，**所有截帧仅在内存中流转，绝不落盘、绝不写入日志**）：
  - **按需看屏（`look_at_screen`，默认开启）**：仅当用户明确提到屏幕、报错、界面、窗口或说「你看」时由模型按需触发（闲聊严禁调用）；通过 `DwmGetWindowAttribute(DWMWA_EXTENDED_FRAME_BOUNDS)` 适配高 DPI 与多显示器（`all_screens=True`），并在 Z-order 中自动跳过 parasite 自身窗口选取下方最近业务窗口；严格保证先推 `realtimeInput.video` 帧再回 `toolResponse`，小字看不清如实明说不猜测。
  - **隐私保护与可选持续盯屏（默认关闭）**：预置敏感窗口黑名单（`1Password` / `Bitwarden` / `KeePass` / `InPrivate` / `无痕` 等，可自定义配置），命中即拦截返回 `blocked_sensitive_window`；开启持续盯屏后每 `0.8s` 执行 `64×36` 灰度 MD5/差分去重，仅画面变化时推帧，顶栏与 62px 悬浮球同步显示醒目脉冲隐私指示灯支持一键关停，关闭、Live 断开或切回本地双脑模式时后台线程立即干净退出。
  - **长会话压缩与断线续命**：`BidiGenerateContent` setup 默认启用 `contextWindowCompression`（滑动窗口 `slidingWindow`）与 `sessionResumption`，自动保存服务端 `sessionResumptionUpdate` 的 `newHandle`；收到 `goAway` 或意外断线时自动携带 handle 无缝重连，并通过回调将后台 Orca 活跃任务摘要补发给模型防止失忆，同时优雅处理 120 秒空闲断线。
  - **免费层数据用途提示**：Google Gemini API 免费层数据可能被 Google 用于改进服务；处理隐私或商业敏感信息时建议关闭看屏总开关或切换至付费 API 层。
- **v32 桌面快手操控（Computer Use）与三级安全护栏**：仅基于 Python 标准库（`ctypes` / Win32 API / `webbrowser` / `urllib.parse` / `winreg`，零新增第三方依赖，配置独立持久化在 `%LOCALAPPDATA%\Orca Voice Companion\desktop-control.json`），与后台慢脑 Orca（`orca computer`）清晰分工：
  - **快手单步直做（毫秒级）**：`desktop_open_app`（安全别名 + App Paths / Start Menu 查找，严禁 `shell=True`，显式拒绝 `format`/`diskpart`/`shutdown`/`regedit`/`bcdedit`/`del`/`rm`/`powershell` 等危险命令与注入）、`desktop_list_windows`（只读枚举可见顶层窗口）、`desktop_focus_window`（模糊匹配并还原置前，保护桌面/任务栏壳）、`desktop_web_search`（支持 Google/Bing/百度/GitHub/Bilibili/YouTube/知乎/抖音）、`desktop_type_text`（剪贴板保存恢复 + `SendInput` Ctrl+V，`press_enter=false` 直做）。
  - **三级安全护栏**：① **总开关**（抽屉一键关闭，全量拦截返回 `desktop_control_disabled`）；② **高风险口头二次确认**（`desktop_close_window` 仅发优雅 `WM_CLOSE` 且自保护 parasite/Orca/explorer 桌面壳及关键系统进程；`desktop_type_text(press_enter=true)` 同样走 30 秒短期单次 `confirmation_token` 口头确认）；③ **急停机制 `emergency_stop()`**（绑定 `Esc`、急停按钮与语音打断事件，立即清空待确认令牌并中止排队动作）。
  - **多步跨窗口慢脑分工**：凡涉及多步跨窗口复杂 GUI 操作（去某软件搜信息、提取内容再切窗发送、网页内多步点击填表）以及写代码/查资料/定时提醒，统一调用 `dispatch_to_orca`（`NON_BLOCKING` + `WHEN_IDLE`）交由后台 `bot:parasite` 使用 `orca computer` 执行。
- **全链路本地 CPU 语音（0 VRAM）**：集成 **Silero VAD**（防回声打断与停顿保护）、**Qwen3-ASR-0.6B**（`sherpa-onnx` Q8 量化，支持动态热词注入）与 **Pipecat Smart Turn v3.2**（语义停顿预测，大幅压低尾停等待延迟），全部运行在 CPU 上，零显存占用。
- **三层双脑实时编排**：
  - **Tier 1 独立路由层**：毫秒级规则引擎（可选切换本地 CPU Ollama / 云端路由），先判别闲聊、派活、进度查询、插话改向、取消任务与高危确认。
  - **Tier 2 流式快脑**：支持 Gemini Native / OpenAI 兼容接口 / 本地 Ollama，内置 HTTP Keep-Alive 预热、主备自动故障转移（超时 / 429 / 5xx 无缝切备脑）与 `[DISPATCH_ORCA]` 流式拦截兜底派活。
  - **Tier 3 后台慢脑（Orca Agent）**：异步执行写代码、查资料、跑测试等长任务；自带共享上下文账本、无打扰里程碑进度观察、说话中 `--now` 插话改向、取消静默丢弃与交付物自动提炼口语播报。
- **三种原生形态与深浅三态主题无缝切换**：基于原生 Win32 + WebView2 透明宿主，支持 **1180×720 指挥台**、**460×720 桌面浮窗** 与 **62px 纯圆透明悬浮球**（DWM 零黑框、不抢焦点、自动贴边吸附与内向气泡）；内置 **白天 / 黑夜 / 跟随系统** 三态主题切换，圆脸、3D 粒子团、Japlos 环与 62px 悬浮球均自动高对比适配。
- **锁定声线与实时音画同步**：严格校验本地 Breeze TTS 2 的已保存 `voice_id`（绝不静默漂移随机音色），实时提取 24kHz PCM 的 RMS、三频带 FFT 与 F0 基频驱动视觉反馈，按 `F8` / `Esc` 或说话打断均可 `<=100ms` 瞬时停播归零。
- **隐私与安全红线**：
  - 默认闭麦，仅按住 `F8` 或手动开启连续免提时采集音频，**不落盘保存任何录音文件**。
  - 所有云端 API Key 仅读取环境变量或会话内存，**绝不写入磁盘或代码仓库**，且不暴露在 `/api/status` 与遥测接口中。
  - 高危系统/删库命令自动拦截并要求显式确认，免打扰模式下自动抑制交付物弹窗切屏。

---

## 三层双脑架构

```mermaid
flowchart TD
    MIC["麦克风 PCM 16kHz (WinMM / 按住 F8 / 免提)"] --> VAD["Silero VAD + Smart Turn v3.2 (CPU 0 VRAM)"]
    VAD --> ASR["Qwen3-ASR-0.6B + 热词 (sherpa-onnx CPU)"]
    ASR --> T1["Tier 1: 独立决策路由 (decision_router.py)"]

    T1 -->|"chitchat_fast / 闲聊问答"| T2["Tier 2: 流式快脑 (Gemini Native / OpenAI Compat / Ollama)"]
    T2 -.->|"超时 / 429 / 5xx 自动故障转移"| T2FB["Tier 2 备脑 (Auto-Failover)"]
    T2 -.->|"流式检出 [DISPATCH_ORCA] 兜底"| T3

    T1 -->|"execute_orca / 复杂任务"| ACK["即时口语确认 (<=500ms)"]
    ACK --> T3["Tier 3: 后台慢脑 (Orca Bot / Session)"]
    T1 -->|"progress_query / 进度查询"| OBS["TaskProgressObserver (无打扰读取)"]
    T1 -->|"steer_modify / cancel_task"| T3
    T1 -->|"needs_confirm / 高危操作"| GUARD["高危安全拦截与二次确认"]

    T3 -->|"SharedContextLedger + 口语提炼"| DISTILL["agent_command_policy.py (去代码/路径/Markdown)"]
    T2 --> TTS["本地 Breeze TTS 2 (锁定 voice_id · 24kHz PCM)"]
    ACK --> TTS
    OBS --> TTS
    DISTILL --> TTS
    GUARD --> TTS
    TTS --> UI["WebView2 原生前端 (指挥台 / 浮窗 / 62px 纯圆流量球)"]
```

---

## 3 分钟 Quick Start

### 1. 环境前提

- **系统**：Windows 10 / 11（已内置或安装 Microsoft Edge WebView2 Runtime）
- **Python**：Python 3.12+
- **本地 TTS（可选，用于语音播报）**：[Breeze-TTS-2.cpp](https://github.com/MediaTek-Research/Breeze-TTS-2.cpp)（默认监听 `http://127.0.0.1:8080`；未启动时前端仍可正常打开并支持文字/演示模式）
- **本地 Orca（可选，用于慢脑 Agent 派活）**：已安装 `orca` CLI 并在 `PATH` 中可见

### 2. 安装 Python 依赖

```powershell
git clone <your-repo-url>
cd orca-voice-companion-ui
pip install -r requirements.txt
```

### 3. 一键下载本地 CPU 语音模型（Qwen3-ASR + Silero VAD + Smart Turn v3.2）

模型权重全部下载到 git 忽略的 `./models/` 目录，**不会提交任何大文件到仓库**：

```powershell
# 标准 Hugging Face 下载
python -B scripts/download_models.py

# 国内网络推荐使用 hf-mirror 镜像加速
python -B scripts/download_models.py --hf-mirror
```

> 也可以通过 `--only qwen3-asr silero-vad smart-turn` 按需下载，或 `--models-dir <目录>` 指定自定义路径。

### 4. 配置音色预设（自动初始化）

仓库内置了脱敏模板 [`presets.example.json`](presets.example.json)。首次启动时，若根目录不存在本地 `presets.json`，程序会自动从 `presets.example.json` 初始化；你的个人音色选择保存在本地 `presets.json`（已被 `.gitignore` 忽略）。

### 5. 启动桌面窗口

```powershell
# 方式一：PowerShell 启动（默认 460x720 原生无边框浮窗）
.\start_voice_companion.ps1

# 方式二：双击或 CMD 启动
.\start_voice_companion.cmd

# 方式三：以宽屏指挥台模式启动
.\start_voice_companion.ps1 -Width 1180 -Height 720
```

---

## 环境变量与配置说明

程序默认零配置即可自动探测 `./models/`、`%LOCALAPPDATA%\Orca Voice Companion\models\`、`~/.cache/orca-voice-companion/models/` 以及 `%LOCALAPPDATA%\Programs\Breeze-TTS-2\`；如需自定义路径或接入云端快脑，可设置以下环境变量：

### 模型与本地服务路径

| 环境变量 | 说明 | 默认自动探测位置 |
| --- | --- | --- |
| `ORCA_ASR_MODEL_DIR` | Qwen3-ASR-0.6B (`sherpa-onnx`) 模型目录 | `./models/sherpa-onnx-qwen3-asr-0.6B-*` |
| `ORCA_ASR_VAD_MODEL` | Silero VAD (`silero_vad.onnx`) 文件路径 | `./models/silero_vad.onnx` |
| `ORCA_SMART_TURN_MODEL` | Smart Turn v3.2 (`smart-turn-v3.2-cpu.onnx`) 文件路径 | `./models/smart-turn-v3/smart-turn-v3.2-cpu.onnx` |
| `ORCA_SMART_TURN_MODEL_DIR` | Smart Turn 模型目录 | `./models/smart-turn-v3/` |
| `PARASITE_SPEAKER_MODEL_PATH` | 3D-Speaker / WeSpeaker 本地声纹 ONNX 模型路径 | `./models/speaker-id/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx` |
| `BREEZE_SERVER_EXE` | 本地 `breeze-server.exe` 可执行文件路径 | `%LOCALAPPDATA%\Programs\Breeze-TTS-2\...\breeze-server.exe` |
| `BREEZE_WORKDIR` | Breeze TTS 2 工作目录（存放 `.gguf` 与 `voices/`） | `%LOCALAPPDATA%\Programs\Breeze-TTS-2\v0.1.7-q4` |
| `BREEZE_MODEL_PATH` | Breeze TTS 2 `.gguf` 模型路径 | 自动探测 `BREEZE_WORKDIR` 下 `*.gguf` |
| `PARASITE_BREEZE_AUTOSTART` | 启动时若 Breeze 离线是否静默自启（`1` / `0`） | `1`（隔离测试模式下强制禁用） |

### 双脑与快捷键配置

| 环境变量 | 说明 | 默认值 |
| --- | --- | --- |
| `GEMINI_API_KEY` | Gemini Native 快脑 / Gemini Live 全双工 API Key（仅内存读取，绝不落盘） | 未设置 |
| `PARASITE_GEMINI_LIVE_MODEL` | Gemini Live 全双工默认模型 ID（支持自定义） | `gemini-4-live` |
| `PARASITE_GEMINI_LIVE_VOICE` | Gemini Live 内置声线（`Puck`/`Charon`/`Kore`/`Fenrir`/`Aoede` 等） | `Puck` |
| `OPENAI_API_KEY` | OpenAI 兼容快脑 API Key（仅内存读取，绝不落盘） | 未设置 |
| `PARASITE_FAST_BRAIN_BACKEND` | 主快脑类型（`gemini_native` / `openai_compat` / `ollama`） | `openai_compat` |
| `PARASITE_DECISION_ROUTER_BACKEND` | Tier 1 路由引擎（`rules` / `ollama_d1_omni` / `jev_compat`） | `rules` |
| `ORCA_PRIMARY_BOT_NAME` | 优先绑定的 Orca 慢脑 Bot 名称 | `parasite` |
| `ORCA_DEFAULT_BOT_NAME` | 备选默认 Orca Bot 名称 | `agent 开发` |
| `PARASITE_PTT_HOTKEY` | 全局按住说话快捷键 | `F8` |
| `PARASITE_TOGGLE_HOTKEY` | 全局切换免提模式快捷键 | `F9` |

### 本地状态持久化目录

- **音色预设**：`./presets.json`（首次自动由 `presets.example.json` 初始化，已 `.gitignore`）
- **用户偏好与双脑元数据**：`%LOCALAPPDATA%\Orca Voice Companion\`（包含 `dual-brain.json`、`voice-engine.json`、`user-habits.json`、`desktop-control.json`、`screen-vision.json`、`audio-purifier.json`、`owner-voiceprint.json`、`orca-target.json`、`continuous-vad.json`、`hotwords.json` 等，**严禁存入明文 API Key、个人路径或屏幕图像，主人声纹向量仅留本机；习惯文件本地保存，场景表及匹配的经验提示会随对应模型请求发送，切勿填写隐私信息**）

### Breeze TTS 2 支持参数

预设抽屉仅暴露经实测核验的 Breeze `POST /v1/audio/speech` 参数（不虚构不支持的参数）：

| 参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `voice_id` | string | 必填 | 来自本地 `GET /v1/voices` 的已保存参考音色 ID，用于严格锁定声线 |
| `instruction` | string | `Speak clearly and naturally at a steady pace.` | 语气与表达指导（与 `voice_id` 声线身份严格分离） |
| `cfg_scale` | float | `1.0` | 分类器自由引导强度（`1.0` 极速；`2.0–3.0` 更贴合语气描述） |
| `seed` | int | `42` | 采样随机种子 |
| `temperature` / `top_k` / `top_p` / `repetition_penalty` | float / int | `0` | 采样控制参数（`0` 表示沿用模型默认） |
| `split_chars` / `max_new_tokens` | int | `600` / `0` | 长文本分段字符预算与单段最大帧数 |

---

## 目录结构

```text
orca-voice-companion-ui/
├── launcher.py                   # 单实例启动器（WebView2 无边框宿主 / Edge 回退 + 生命周期守护）
├── frameless_host.py             # 原生 Win32 + WebView2 透明无边框与 62px 纯圆悬浮球宿主
├── server.py                     # aiohttp 本地 HTTP / WebSocket 服务（仅监听 127.0.0.1）
├── relay_bridge.py               # 核心语音状态机、三层双脑协同、录播打断与防竞态编排
├── relay_core.py                 # 独立内置的 Orca 中继核心原语（零外部临时目录依赖）
├── decision_router.py            # Tier 1 独立决策路由（rules / ollama / jev_compat）
├── dual_brain.py                 # Tier 2 快脑主备自动故障转移与 SharedContextLedger
├── chat_backends.py              # Gemini Native / OpenAI Compat / Ollama 流式客户端 + Keep-Alive
├── gemini_live_client.py         # v46 Gemini Live (BidiGenerateContent) 全双工客户端、本地 Breeze 定制音色流式切句与 5 项清晰边界工具
├── user_habits.py                # v46 纯本地三层用户习惯与单软件经验笔记（场景默认映射 + 被动学习 + 按需注入）
├── gui_agent.py                  # v45 独立通用视觉 GUI 操控引擎（SSE 流式一行一指令边吐边执行 · 20ms 零模型即时指令层 · first_action_ms 遥测 · Gemini / OpenAI·CPA 双协议）
├── screen_frames.py              # v43 屏幕视觉内存截帧（0–1000 坐标网格标尺、高 DPI 物理 bbox、无污染内存 PIL 原图缓存、compare_patch_at 与稳定等待）
├── screen_overlay.py             # v45 透明点击穿透 Win32 屏幕标注 + 独立 60fps 虚拟 AI 光标滑行与点击涟漪（animate_cursor_to + hide_cursor + flash_click_marker）
├── desktop_actions.py            # v45 桌面快手底层执行器（安全浏览器快捷键白名单 + 实时前台业务窗感知 + 虚拟 AI 光标 + Pointer Lease + parasite 自动避让 + desktop_act）
├── orca_targets.py               # Orca Bot / Session 只读发现与切窗聚焦计划
├── agent_command_policy.py       # 高危命令拦截、交付物识别与口语化清洗提炼
├── progress_observer.py          # 后台任务里程碑进度观察器
├── continuous_vad.py             # Silero VAD 连续语音检测、停顿保护与防回声打断
├── qwen3_asr.py                  # sherpa-onnx CPU Qwen3-ASR-0.6B 离线识别适配器
├── smart_turn.py                 # Pipecat Smart Turn v3.2 语义停顿预测（CPU ONNX）
├── hotwords.py                   # 热词字典与轻权重识别纠偏
├── breeze_client.py              # Breeze TTS 2 流式 PCM 客户端与 PresetStore
├── breeze_autostart.py           # 本地 Breeze 服务无黑窗自动检测与静默拉起
├── thinking_filler.py            # 按意图分桶的过渡语音缓存管理
├── mic_winmm.py                  # Windows WinMM 低延迟 16kHz 麦克风采集与测试桩拦截
├── audio_analysis.py             # 实时 RMS / 三频带 FFT / F0 基频特征提取
├── speech_engines.py             # 可插拔 ASR / TTS 引擎协议契约（面向 v2.0 Rust trait 对齐）
├── latency_profiler.py           # 端到端语音延迟分阶段打点分析器
├── web/                          # 前端静态资源（index.html / styles.css / app.js / sphere.js / audio-player.js / window-shell.js / assets/）
├── scripts/
│   └── download_models.py        # 本地 CPU 语音模型一键下载脚本（支持 --hf-mirror）
├── tests/                        # 34 套隔离自动化回归测试（0 WinMM / 0 真实外发 / 0 真实截屏与桌面操控 / 0 控制台报错）
├── docs/images/                  # 脱敏界面预览图
├── presets.example.json          # 脱敏通用音色预设模板
├── requirements.txt              # Python 运行依赖
└── LICENSE                       # MIT License
```

---

## 自动化回归测试

全部 33 套隔离回归脚本位于 [`tests/`](tests/) 目录，全程使用内存假麦桩（`--fake-mic`）、Mock 抓帧器、Mock 桌面执行器、Mock 视觉模型调用器与本地模拟服务（`--offline-breeze`），保证 **0 WinMM 硬件调用、0 真实截屏与桌面操控、0 真实外部发送、0 控制台错误、0 污染本机配置**：

```powershell
# 运行单个端到端验收示例（需安装 playwright 与 Microsoft Edge）
python -B tests/verify_companion.py --offline-breeze --output-dir "$env:TEMP/orca-voice-verification"
python -B tests/verify_step17_gemini_live_duplex.py
python -B tests/verify_step18_desktop_computer_use.py
python -B tests/verify_step19_screen_vision_resumption.py
python -B tests/verify_step20_glasses_watch_ux.py
python -B tests/verify_step21_visual_click_and_hotkeys.py
python -B tests/verify_step22_annotate_act_and_thinking_orb.py
python -B tests/verify_step23_grid_ruler_and_smart_enter.py
python -B tests/verify_step24_gui_agent_v39.py
```

---

## 上游模型与开源许可声明

本项目自身源码基于 **[MIT License](LICENSE)** 开源。运行所需下载的上游语音模型与第三方引擎各自遵循其原始开源协议（本仓库**不分发**任何模型权重文件）：

| 组件 / 模型 | 上游来源 | 许可证 | 用途 |
| --- | --- | --- | --- |
| **Qwen3-ASR-0.6B** | [Qwen/Qwen3-ASR-0.6B](https://huggingface.co/Qwen/Qwen3-ASR-0.6B) / [mccma/sherpa-onnx-qwen3-asr-0.6B-q8-2026-12-11](https://huggingface.co/mccma/sherpa-onnx-qwen3-asr-0.6B-q8-2026-12-11) | **Apache-2.0** | 本地 CPU 离线语音识别 |
| **sherpa-onnx** | [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) | **Apache-2.0** | 跨平台 ONNX 语音推理运行时 |
| **Silero VAD** | [snakers4/silero-vad](https://github.com/snakers4/silero-vad) | **MIT** | 本地 CPU 语音端点与防回声打断检测 |
| **Smart Turn v3.2** | [pipecat-ai/smart-turn](https://github.com/pipecat-ai/smart-turn) / [pipecat-ai/smart-turn-v3](https://huggingface.co/pipecat-ai/smart-turn-v3) | **BSD-2-Clause** | 语义话轮结束预测 |
| **Breeze TTS 2** | [MediaTek-Research/Breeze-TTS-2.cpp](https://github.com/MediaTek-Research/Breeze-TTS-2.cpp) | **遵循上游模型与引擎协议** | 本地流式语音合成服务（独立安装） |

---

## v2.0 Roadmap：Tauri 2 + Rust 跨平台免安装

当前 v1.x（Python 3.12 + 原生 Win32 WebView2）已通过 [`speech_engines.py`](speech_engines.py) 与模块化状态机完成接口解耦，下一步 v2.0 规划将演进为 **Tauri 2 + Rust** 单文件安装包：

- [ ] **Rust 原生音频引擎**：基于 `cpal` / `rodio` 替代 Windows WinMM，提供 Windows / macOS / Linux 统一低延迟采集、硬件 AEC 兼容与毫秒级打断。
- [ ] **内嵌 ONNX / sherpa-onnx Rust 绑定**：直接以 `ort` + `sherpa-rs` 加载 Silero VAD、Qwen3-ASR-0.6B 与 Smart Turn v3.2，彻底消除 Python 运行时依赖。
- [ ] **Tauri 2 多端透明悬浮球与托盘**：原生支持 Windows DWM、macOS NSPanel 浮层与 Linux Wayland/X11 透明贴边球，开箱即用。
- [ ] **首次引导与模型管理器**：应用内可视化一键下载/校验本地模型权重与 Breeze TTS 2 引擎，实现真正零命令行配置体验。
- [ ] **可插拔引擎生态**：对齐 `speech_engines.py` 契约，支持自由切换本地/云端 ASR、TTS 与多 Agent 慢脑适配器。

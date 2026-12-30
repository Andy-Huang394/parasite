# D6 · 动作局部视觉记忆、结果判别与受限单次分支（2026-12-29）

仅 `oscar` 工作树，保留未提交的 D0–D5 及工作区全部既有改动。**本实现仅在可证明隔离且明确授权的合成窗口来源下启用动作内 64×64 局部像素短存；默认桌面裁切源恒拒绝留存。** 以下数据全部来自离线隔离合成测试（0 WinMM / 真实桌面 / 用户数据 / 网络），不代表实机成功率或真实渲染开销。

## 核验与实现边界

- **封闭旧 D6 不安全入口（`server.py`、`web/visual-memory.js`、`web/app.js`、`web/index.html`）**：
  - 移除旧版抽屉开关与 12 区明暗历史队列；旧前端快捷指令 `/刚才` 与 `刚才画面有什么变化？` 在 `quickTextForm` 提交前本地拦截（仅响应 `isTrusted` 用户事件，拒绝伪造 DOM 事件），不回退聊天、不发 WS、不触发重看屏或桌面工具。
  - `server.py` 保留旧 `visual_memory` WS 命令的同源严格校验（校验 `Origin`、字段集、严格递增 `seq` 与 `confirmed`），恒返回 `enabled: false, count: 0`；收到 `clear`/`disable`、多 UI 并发连接、WS 断开或 `close_clients` 时同步调用 `memory.end()` 失效闭环。无 HTTP 导出、日志、落盘或模型外发路径。
- **动作局部 64×64 视觉短存（`visual_memory.py`、`screen_frames.py`、`relay_bridge.py`）**：
  - 定义 `IsolatedWindowSource` 与 `Grant(hwnd, generation, regions, confirmed, nonsensitive)` 契约。默认 Pillow 桌面 bbox 裁切不是隔离源（`memory.available == False`），不建计时器、不挂观察器、不额外抓帧。
  - 仅在单步低风险 `window` 点击（无高风险确认、未自窗避让）时复用既有 `gui_agent` 授权帧与 `wait_for_screen_settle` 轮询，不新增后台采集或外发。按点击目标区与预期结果区（各 ≤ 128×128，首区须含点击点，最多 8 个 64×64 块）仅在 RGB 变化时追加 `(monotonic_ts, box, memoryview)`，通过 `tiles_at(ticket, at)` 仅向本地核验器按单调时间还原短暂提示（如一闪而过的 toast）。
  - **5 秒主动过期与 8 MiB 硬预算**：自截帧入口单调计时 `TTL = 5.0s`（存储 `_start` 消除浮点往返误差），非空即启 daemon `Timer` 主动清空；去重帧清空 `_isolated_start`，绝不为旧帧续期。硬上限 `LIMIT = 8 MiB`，预留 `2 MiB` 元数据/索引/计时器/PIL 裁切缓冲并按每版 `64×64×3 + 1024 B` 计费得 `CAPACITY = 472`；触及上限立即全量 `_clear()` 并 `release()` 全部 `memoryview`，禁止跨缺失版本拼装。
  - **全生命周期清空与防迟到**：切窗、窗口/授权代际变化、人类接管、看屏/桌面撤权、更改范围或敏感词、新帧替换、多 UI 连接、Live 断连、急停与关闭（`shutdown=True`）均推进 `_epoch` 并立刻清空释放；`observer()` 保留本线程票据守卫，即使撤权或 `shutdown` 竞态也不降级为无保护抓帧。
- **实际动作链结果判别与单次受限 B 策略（`desktop_actions.py`、`gui_agent.py`）**：
  - `effect_status()` 与 `_local_effect()` 仅凭可信本地条件（如 `GetWindowRect` / `IsIconic` / `IsZoomed` / `IsWindowVisible` / `GetWindowThreadProcessId` 与任务状态）判别 `SUCCESS` / `FAILED` / `PENDING` / `UNKNOWN` / `STALE`；画面变化、无变化、`settled`、超时或模型自述 `done`/`effect_status` 均不作为确定成败。`done` 但本地未核实时保持 `effect_status=UNKNOWN`、`result_unknown=True`、`auto_retry=False`（同时不误写失败态 `recovery`，兼容 D5 合同并阻断 Live 自动重入）；`settle` 超时归为 `UNKNOWN` 而非 `STALE`。
  - 仅当策略 A（`MonitorFromWindow`）在**零副作用前置阶段**明确 `FAILED`（尚未调用 `ShowWindow`/`SetWindowPos`/任何输入），且为明确无歧义的纯本地「居中当前窗口」快手目标（非模型规划、非确认步骤、无视觉帧、未用过 B），经 `center_guard()` 两次核验焦点、PID、类名、进程名、标题、几何、非最大化/最小化、非受保护/工具/敏感窗、未接管、同代际与未超时后，才允许切换一次只读策略 B（`MonitorFromRect(..., MONITOR_DEFAULTTONULL)`）并至多移动一次。禁止重放、递归、未核实后切换和高风险自动执行；急停/接管立即中止。

## 隔离验证与压测

环境：Windows / Python 3.12.10 / Node 24.13.1。使用 [D1](d1-self-interference.md) 的强隔离包装（临时目录隔离 `USERPROFILE`/`LOCALAPPDATA`/`APPDATA`，拦截 `WinMM`、`socket.connect/bind`、`subprocess.Popen`、`ImageGrab.grab`、`enumerate_windows_z_order_win32` 与 `_user32`），零真实桌面、用户数据、音频或网络接触。

```powershell
$OutputEncoding=[Text.UTF8Encoding]::new($false)
$guard=((Get-Content -Raw -Encoding utf8 docs/d1-self-interference.md) -split '```python')[2].Split('`')[0]
$guard=$guard.Replace('            for fn in [a.run_unit_tests','            from types import SimpleNamespace' + "`n" + '            da._user32 = SimpleNamespace(GetForegroundWindow=lambda: 42, GetAsyncKeyState=lambda key: 0)' + "`n" + '            import verify_step33_v48_speculative_early_act as h, verify_step30_v45_stream_lines_and_instant_cmds as i' + "`n" + '            for fn in [i.test_1_line_command_grammar_parser,i.test_4_instant_20ms_command_layer,h.test_unit_speculative_early_act_core,h.test_gui_agent_seamless_handoff,a.run_unit_tests')
foreach ($t in 'verify_gui_visual_memory.py','verify_gui_metrics.py','verify_gui_self_interference.py','verify_gui_action_guard.py','verify_gui_look_closer.py','verify_gui_context_budget.py','verify_gui_user_control.py','verify_gui_latency.py','verify_gui_first_round.py','verify_gui_uia_dual_locator.py','verify_gui_take_note.py','units') {
    $guard | python -X utf8 -B - $t; if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
node --check web/app.js; node --check web/visual-memory.js; node tests/verify_gui_visual_memory.mjs
$guard | python -X utf8 -B - verify_gui_visual_memory.py --bench
$probe6=@'
            import verify_gui_visual_memory as t, unittest
            cases = ['test_late_grant_revoke_no_refill', 'test_stop_during_settle_capture', 'test_concurrent_observe_tiles_at_and_end_race']
            result = unittest.TextTestRunner(verbosity=0).run(unittest.TestSuite(t.MemoryTests(k) for _ in range(100) for k in cases))
            assert result.wasSuccessful()
'@
$guard.Replace('            runpy.run_path(''tests/''+target,run_name=''__main__'')',$probe6) | python -X utf8 -B - stress6
$probe2=@'
            import verify_gui_action_guard as t, unittest
            cases = ['test_actual_worker_supersede_duplicate_and_late_cancel', 'test_exec_lock_queue_does_not_clear_abort']
            result = unittest.TextTestRunner(verbosity=0).run(unittest.TestSuite(t.GuardTests(k) for _ in range(100) for k in cases))
            assert result.wasSuccessful()
'@
$guard.Replace('            runpy.run_path(''tests/''+target,run_name=''__main__'')',$probe2) | python -X utf8 -B - stress2
$guard | python -X utf8 -B - verify_gui_metrics.py --bench --repeats 20
git diff --check
```

- **D6 功能、竞态与前端**：`tests/verify_gui_visual_memory.py` **18/18** 通过（覆盖桌面裁切拒绝、未证实授权拒绝、JSON/行流复用既有轮询本地还原瞬变 toast、切窗/代际/接管/撤权/替换/急停清空、去重不续期、shutdown 竞态阻断观察器、5s 真实计时器主动过期、最大 8 块 472 版 8 MiB 峰值与释放、并发写读清空竞态、真实 WS handler 拒绝越权/重放、本地条件分类 `SUCCESS`/`FAILED`/`PENDING`/`UNKNOWN`/`STALE`、B 策略正反例与 8 种并发竞态、部分执行/settle 超时不重放且不误判 `STALE`）。D6 并发竞态压力 **300/300** 通过（3 组 × 100 轮）。`node --check` 与 `tests/verify_gui_visual_memory.mjs` 通过（`D6 retired UI: local refusal, no WS, no replay`）。`git diff --check` 通过。
- **D0–D5 与 B1–B4 回归**：D0–D5 分别 **6 / 19 / 28 / 17 / 7 / 19** 项全过；B4/B2/B1/B3 分别 **5 / 8 / 26 / 9** 项全过；D2 指定 8 个旧版单元函数及并发压力 **200/200** 通过。D1 `patch FP=0/20 FN=0/20 poll FP=0/20 FN=0/20`。D0 `--bench --repeats 20` 正常 6 组 120/120 验收、180/180 命中、240 请求、0 重试；急停 6 组 120 次后新增派发/点击 0/0；5 项故障对照保留 2 验收、2 失败、1 未知，3 命中、1 误点。全过程 `WinMM=0 process=0 connect=0 windows=0 desktop_grab=0`、`WinMM mock calls=0`。

### 合成延迟与内存峰值

|指标|样本 / 配置|实测值|上限 / 对照|
|---|---|---:|---:|
|64×64 块更新 `tile_update`|n=297（预热 30）|P50 **0.0601** / P95 **0.0682** ms|—|
|瞬变局部还原 `reconstruct`|n=297（预热 30）|P50 **0.0054** / P95 **0.0065** ms|—|
|JSON 完整动作（无隔离源）`json_act_off`|n=120（预热 10，交替顺序）|P50 **8.6226** / P95 **10.1163** ms|基准|
|JSON 完整动作（隔离源开启）`json_act_on`|n=120（预热 10，交替顺序）|P50 **9.2888** / P95 **10.5820** ms|P50 +0.6662 ms|
|5 块 470 版内存（`tracemalloc`）|470 / 472 版|存活 **6,009,683 B** / 峰值 **6,101,246 B**|< 8,388,608 B（8 MiB）|
|满载 8 块 472 版内存（`tracemalloc` 增量）|双 128×128，472 / 472 版 + `tiles_at`|存活 **6,039,809 B** / 峰值 **6,105,978 B** / 清空后 **19,821 B**|< 8,388,608 B（8 MiB）|

## 限制与实际可用边界

- **生产默认不留存旧像素**：内置桌面抓屏是桌面 bbox 裁切而非可证明隔离源，`VisualMemory.available` 在生产默认恒为 `False`，旧 `/刚才` 指令与 WS 入口均恒拒绝。只有外部显式注入实现 `IsolatedWindowSource`（能独立证明单窗隔离、脱敏、进程实例与实时权限）的受信任抓取器时，动作局部 64×64 短存才会启用。
- **仅限本地受限核验与极窄策略 B**：当前本地条件仅覆盖已具明确读回探针的 Win32 窗口动作（最小化/最大化/还原/居中/分屏/缩放），常规点击、输入、快捷键在缺乏可信 UIA/应用语义探针时一律返回 `UNKNOWN` 且禁止自动重试；未指定策略时仅「当前前景窗口居中」在零副作用 `MonitorFromWindow` 失败后允许切换一次 `MonitorFromRect`。
- **非原子性与内存语义限制**：最后一次校验与 OS 注入之间仍非原子；`tracemalloc` 测得的是 Python 分配器对象与字节缓冲峰值，不含进程 RSS 或线程栈，释放后的物理内存归还及 5 秒计时器触发受 Python GC、系统调度与休眠影响，不承诺密码学安全擦除。

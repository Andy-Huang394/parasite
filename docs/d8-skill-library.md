# D8 · 个人技能库与渐进自主执行（2026-12-29）

仅 `oscar` 工作树，严格保留未提交的 D0–D7 及工作区全部既有改动。以下全部指标均来自离线隔离合成测试（0 WinMM / 0 真实桌面 / 0 真实用户数据 / 0 网络），不代表实机 UIA 耗时、真实桌面 I/O 或线上模型网络 RTT。

## 设计与实现边界

- **个人技能库管理（`skill_library.py` + `skill_teaching.py` 共享持久化与深度门禁）**：
  - 复用 D7 持久化存储（`%LOCALAPPDATA%\Orca Voice Companion\taught-skills.json`，共享 `SkillTeachingManager._lock` 防双写竞态）与 `_assert_safe_persisted_payload` 深度安全门禁。
  - 支持列表与多条件筛选（`enabled_only`/`app_name`/`min_level`/`query`）、详情查看（含各步骤有效高风险与确认策略）、启用/禁用（严格布尔 `enabled`，禁用时即时清理该技能全部待确认执行计划）、元数据与参数模板编辑（`name`/`description`/`tags`/`scope`/`add_slot`/`update_slot`/`remove_slot_name`，禁止删除仍被步骤引用的槽位，拒绝敏感词与伪造字段）、修订历史查看（`revision_history`，上限 16 条）、删除及**脱敏结构化导出**（`export_skills` 输出 `redacted: true` 结构化包并经深度门禁校验，严禁含原始输入、死坐标、截图/像素/Base64、键鼠流或敏感值）。
  - 仅通过同源本地 `GET/POST /api/skill_library` 与严格递增 `seq` 的 WS `skill_library` 暴露（校验 `Origin`、大小写不敏感拒绝外部 `source`、拒绝伪造字段与 `plan`/`execute` 外部伪造 `window` 上下文，强制实时核验本地前台窗口）；**绝不向模型暴露任何技能库/熟练度/绕过确认工具**（`build_operate_desktop_tool_declaration()` 与 `handle_tool_call()` 均拒绝）；不扩大采集权限、不新增后台监听或网络外发。顺带修复 `server.py` 中此前遗漏的 `_handle_get_audio_purifier` 方法定义头。
- **渐进式自主执行与熟练度状态机（Lv.0–Lv.4）**：
  - **Lv.0（未学习 / 未确认草稿）**：本地硬拦截（`unconfirmed_draft_blocked` / `skill_not_found`），不可规划或执行。
  - **Lv.1（初次学习，已确认保存）**：D7 `confirm_draft(confirmed=True)` 初始态（`autonomous_execution_enabled: false`）；执行前必须展示完整计划并经用户显式确认（严格 `confirmed is True` + 绑定 `epoch`/`revision`/`hwnd`/`generation`/`params` 的一次性 `plan_id`，拒绝参数掉包）。累计 ≥ 1 次本地可验证成功且成功率 ≥ 70% 后升至 Lv.2。
  - **Lv.2（尝试执行）**：每次执行仍展示完整计划并要求显式确认后执行；需同时满足：本地可验证成功 ≥ 3 次、连续本地可验证成功 ≥ 3 次、成功率 ≥ 85%、近期零接管纠正、适用范围匹配、存在低风险且具备可信本地探针（`trusted_local: true`）的步骤，方可升至 Lv.3。
  - **Lv.3（熟练执行）**：在适用范围匹配内，低风险且具备可信本地探针的步骤免逐次确认自动走本地 UIA / 结构化规则与 D6 本地条件核验执行（0 次视觉模型调用）；高风险或缺少可信本地探针的步骤仍强制确认。需满足本地可验证成功 ≥ 6 次、连续成功 ≥ 5 次、成功率 ≥ 90%、接管率 ≤ 15% 且近期零接管，方可升至 Lv.4。
  - **Lv.4（稳定掌握）**：优先复用最优主路径；**仅当同时满足 6 项硬条件**——① 熟练度为 Lv.4、② 主路径返回 D6 明确 `FAILED`（绝不含 `UNKNOWN`/`PENDING`/`STALE`）、③ 明确无残留副作用（`residual_side_effect is False`）、④ 同目标且用户已确认挂接的备用方案（不含盲目 `same_target` 绕过）、⑤ 授权内低风险可撤销且具可信本地探针、⑥ 执行备用前重验实时焦点/非零 HWND 一致/窗口代际/授权/非敏感/未急停接管——才允许尝试**至多 1 次**安全备用方案，严禁重放主路径或链式重试；备用返回 `UNKNOWN`/`STALE`/`PENDING`/`paused_by_user`/`emergency_stopped` 同样立即中止、清理并自动降级。
  - **禁止伪造、磁盘篡改与刷次升级**：仅靠执行次数或模型自述 `"done"`（`record_unverified_model_done`）永不升级；无 `trusted_local` 低风险步骤的技能永不升至 Lv.3。加载及每次执行前均执行 `_check_proficiency_integrity()` 严格核验熟练度计数/非负整型/成功率/接管率/修订号单调性、`path_stats` 字段与均值一致性、`optimization_suggestions` 未自动应用约束及全部步骤与备用分支高风险锁定，篡改磁盘 JSON 伪造熟练度/许可/路径统计/优化建议/高风险标记即刻硬拦截。
  - **路径统计与“仅建议不自改”优化**：记录每步主路径与各备用路径的成功次数、失败次数、未知次数及平均耗时（`path_stats`，单次执行结束合并原子落盘）；当同目标且低风险可撤销备用路径显著更稳定或更快时，仅生成 `status: "pending"`、`auto_applied: false` 优化建议，绝不自动改写默认主路径，仅经用户显式 `apply_optimization_suggestion(..., confirmed=True)` 才替换主备路径、同步轮转 `path_stats` 并递增修订；高风险步骤/备用路径永不生成自动替换建议且拒绝替换。
- **异常自动降级、高风险铁律与越权拦截**：
  - **自动降级**：界面/应用/窗口范围漂移（执行前、执行中或 `edit_skill_metadata` 修改适用范围）、连续失败（≥ 2 次）、用户接管纠正（执行中主/备路径 `paused_by_user`、`record_takeover_correction` 或 D7 `takeover_correction` 修补）、或本地核验返回 `UNKNOWN`/`STALE` 时立即中止并自动降回 Lv.2（`autonomous_execution_enabled: false`，禁止静默重试或重放）。
  - **高风险铁律**：删除、付款/支付/转账、对外发送/发布、权限/系统设置修改、敏感输入或显式高风险标记步骤，在任何熟练度等级（含 **Lv.4**）均强制暂停并要求绑定 `params`/`hwnd`/`generation`/`revision` 的一次性步骤确认（`step_confirm_id` + `confirmed is True`）；任何字段覆盖、标签降级、`skip_confirm`/`force_auto`/`override_risk` 请求一律硬拦截（`risk_override_blocked`）。
  - **越权拦截与全生命周期即时清空**：跨应用/跨窗口范围不匹配、伪造窗口上下文、参数掉包、未确认草稿、禁用技能、缺少必填参数、参数或实时窗口含动态敏感词/PII/路径/提示词注入、外部 `source`、伪造熟练度/路径统计/许可、急停（`gui_agent.emergency_stop` / `emergency_stop_desktop` / `stop`）、人类接管、关闭桌面控制、关闭看屏、修改敏感词、WS 断连、多 UI 并发连接、`close_clients` 及 `shutdown`，均本地硬拦截并立即递增 `_exec_epoch` 清空全部待确认计划、步骤确认凭据与运行态（执行收尾前重验代际与技能存续，并发删除/撤权绝不误计升级）。

## 隔离验证与压测

环境：Windows / Python 3.12.10 / Node v24.13.1。沿用 [D1](d1-self-interference.md) 强隔离包装（临时目录隔离 `USERPROFILE`/`LOCALAPPDATA`/`APPDATA`，拦截 `WinMM`、`socket.connect/bind`、`subprocess.Popen`、`ImageGrab.grab`、`enumerate_windows_z_order_win32` 与 `_user32`），零真实桌面、用户数据、音频或网络接触。

```powershell
$OutputEncoding=[Text.UTF8Encoding]::new($false)
$guard=((Get-Content -Raw -Encoding utf8 docs/d1-self-interference.md) -split '```python')[2].Split('`')[0]
$guard=$guard.Replace('            for fn in [a.run_unit_tests','            from types import SimpleNamespace' + "`n" + '            da._user32 = SimpleNamespace(GetForegroundWindow=lambda: 42, GetAsyncKeyState=lambda key: 0)' + "`n" + '            import verify_step33_v48_speculative_early_act as h, verify_step30_v45_stream_lines_and_instant_cmds as i' + "`n" + '            for fn in [i.test_1_line_command_grammar_parser,i.test_4_instant_20ms_command_layer,h.test_unit_speculative_early_act_core,h.test_gui_agent_seamless_handoff,a.run_unit_tests')
foreach ($t in 'verify_gui_skill_library.py','verify_gui_skill_teaching.py','verify_gui_visual_memory.py','verify_gui_metrics.py','verify_gui_self_interference.py','verify_gui_action_guard.py','verify_gui_look_closer.py','verify_gui_context_budget.py','verify_gui_user_control.py','verify_gui_latency.py','verify_gui_first_round.py','verify_gui_uia_dual_locator.py','verify_gui_take_note.py','units') {
    $guard | python -X utf8 -B - $t; if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
node --check web/app.js; node --check web/visual-memory.js; node tests/verify_gui_visual_memory.mjs
$guard | python -X utf8 -B - verify_gui_skill_library.py --bench
$probe8=@'
            import verify_gui_skill_library as t, unittest
            result = unittest.TextTestRunner(verbosity=0).run(unittest.TestSuite(t.SkillLibraryTests('test_concurrent_execution_edit_revoke_race') for _ in range(10)))
            assert result.wasSuccessful()
            print('stress8_passed=10x30_races')
'@
$guard.Replace('            runpy.run_path(''tests/''+target,run_name=''__main__'')',$probe8) | python -X utf8 -B - stress8
$guard | python -X utf8 -B - verify_gui_metrics.py --bench --repeats 20
git diff --check
```

- **D8 功能、安全审计加固与并发竞态**：`tests/verify_gui_skill_library.py` **11/11** 通过（覆盖技能库 CRUD/启停/元数据与参数模板编辑/修订查看/删除/脱敏结构化导出、Lv.0–Lv.4 升降级正反例与拒绝模型自述 `"done"` 升级、Lv.4 单次零副作用安全备用正反例含 `UNKNOWN`/`PENDING`/`STALE`/有副作用/焦点代际与零 HWND 漂移/高危备用/目标不匹配/备用失败或接管或 `UNKNOWN` 处理、Lv.4 五类高风险铁律强制确认与拒绝字段绕过、范围漂移与编辑 `scope`/连续失败/接管纠正/D7 修补/`UNKNOWN`/`STALE` 自动降级、路径统计与仅建议不自改/显式确认应用/忽略建议/高危禁替、HTTP/WS 窗口伪造拦截、计划与步骤确认参数防掉包、磁盘篡改熟练度/路径统计/优化建议/高危标记全量拦截、并发删除防 `KeyError` 与防撤权后误升级、真实 `DesktopActionManager.desktop_act` + UIA 联动 0 模型调用、真实 `server.py` HTTP/WS 同源与 `relay_bridge` 撤权钩子及禁止模型工具校验、多线程并发竞态）。并发竞态压力测试 **300/300**（10×30 轮 4 线程执行/规划编辑/启停/撤权竞态）通过，无异常且临时态清空归零。
- **D0–D7 与 B1–B4 全量回归**：D0–D7 分别 **6 / 19 / 28 / 17 / 7 / 19 / 18 / 12** 项全过；B4/B2/B1/B3 分别 **5 / 8 / 26 / 9** 项全过；8 个既有旧版单元函数全过；前端 `node --check` 与 `tests/verify_gui_visual_memory.mjs` 通过；D0 `--bench --repeats 20` 正常 6 组 120/120 验收、180/180 命中、240 请求、0 重试、急停 120 次后新增派发/点击 0/0、5 项故障对照完整保留；`git diff --check` 通过。全过程 `WinMM=0 process=0 connect=0 windows=0 desktop_grab=0`、`WinMM mock calls=0`。

### 合成延迟、模型调用节省与内存峰值

|指标|样本 / 配置|实测值|说明|
|---|---|---:|---|
|Lv.4 熟练技能本地调度 `lv4_local_skill_sched_only`|n=120（预热 15，交替顺序，2 步 UIA+窗口）|P50 **0.7533** / P95 **0.8952** ms|纯内存调度 + UIA 定位 + D6 本地核验，**0 次模型调用**|
|Lv.4 熟练技能含落盘 `lv4_local_skill_with_persist`|n=120（预热 15，交替顺序，2 步）|P50 **1.6474** / P95 **2.0294** ms|含单次结束原子 JSON 落盘与安全门禁，**0 次模型调用**|
|常规视觉规划（含合成抓帧编码）`visual_planning_with_capture`|n=120（预热 15，0 ms mock 模型 RTT）|P50 **7.1542** / P95 **8.2020** ms|含 `ScreenVisionManager.capture()` JPEG 编码，2 轮模型调用/次（未计真实网络/推理 RTT）|
|常规视觉规划（无抓帧下界）`visual_planning_zero_rtt`|n=120（预热 15，0 ms mock 模型与抓帧）|P50 **0.3012** / P95 **0.4307** ms|纯 Python 视觉循环调度下界，2 轮模型调用/次|
|模型调用次数节省（n=120）|Lv.4 本地技能 vs 视觉规划|**0 vs 240** 次|节省 **240** 次调用（**-100.0%**）|
|技能库列表与脱敏导出 `library_list_export`|n=120（预热 15）|P50 **0.3470** / P95 **0.3996** ms|含脱敏深度门禁校验|
|规模化内存开销（`tracemalloc` 增量）|32 技能 × 6 步 + 16 满载待确认计划|存活 **411,052 B** / 峰值 **1,984,889 B** / 清临时态后 **378,281 B**|无像素与明文滞留；清空后仅保留 32 条已持久化脱敏元数据|

## 已知限制与可用边界

- **本地核验依赖可信探针与显式无副作用声明**：仅具备 `trusted_local: true` 本地探针（`win32_window_state`/`foreground_app_match`/`uia_control_state`）的低风险步骤可升级至 Lv.3/Lv.4 免逐次确认；缺少可信探针的步骤会停留在需确认状态且不凭视觉变化或模型自述 `"done"` 升级。Lv.4 安全备用切换对副作用采用 fail-closed 策略，仅当主路径明确声明 `residual_side_effect is False`（如前置定位失败、未向 OS 注入输入）时才允许尝试单次备用。
- **非原子性与规则式高风险识别边界**：焦点/代际重验与实际 OS 注入之间仍非原子操作；高风险与敏感词拦截基于确定性规则与复用词表，无法覆盖所有非标准自绘界面中未标注的隐蔽高风险按钮。
- **离线合成基准语义限制**：合成对比中视觉规划路径的模拟模型 RTT 为 0 ms，真实环境下熟练技能跳过云端视觉推理的延迟与成本节省取决于线上网络与模型响应时间；`tracemalloc` 仅统计 Python 分配器增量而非进程 RSS。

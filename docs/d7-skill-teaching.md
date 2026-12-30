# D7 · 操作示教与技能学习（2026-12-29）

仅 `oscar` 工作树，严格保留未提交的 D0–D6 及工作区全部既有改动，不含 D8 渐进式自主执行引擎（持久化技能显式标记 `autonomous_execution_enabled: false`）。以下指标均来自离线隔离合成测试（0 WinMM / 0 真实桌面 / 0 真实用户数据 / 0 网络），不代表实机录制体验或真实桌面 I/O 开销。

## 设计与实现边界

- **统一学习管道与语义草稿模型（`skill_teaching.py`）**：
  - **主动示教（`active_teaching`）**：显式 `start` / `pause` / `resume` / `record_step` / `finish` / `cancel`，采集已授权的结构化操作语义、UIA 控件特征（`name`/`automation_id`/`control_type`/`class_name`）、D6 动作前后与局部变化布尔摘要（仅读取 `effect_status` 与局部变更标记，绝不拷贝像素或持有 `VisualMemory` 视图）及脱敏语音/文本讲解，生成多步骤草稿。
  - **接管纠正（`takeover_correction`）**：在 AI 失败（`FAILED`/`STALE`/明确 `failure_reason`）或人类接管（`takeover_reason`）后显式示教单步或局部修正，输出 `correction_comparison`（接管前失败点 vs 纠正后结果），建议单步替换（`single_step_replace`）或备用分支（`fallback_branch`），支持直接修补已有已保存技能的指定步骤（`patch_skill_id` + `patch_step_id`）并递增 `revision`，无需重录全流程。
  - **任务后学习（`post_task_learning`）**：在 `gui_agent.py` 成功结束（`status == "done"`）时非阻塞记录最近脱敏任务摘要（最多保留 8 条在内存中），按需生成可复核草稿；失败/空步骤/含敏感内容的任务一律拒录或拒绝生成草稿。
- **反误判与可编辑显式确认**：
  - 草稿包含技能名、脱敏适用范围（`app_name`/`process_name`/`window_class`/`window_title_hint`）、参数化槽位（`slots`）、步骤列表（`goal`/`primary`/`fallback`/`success_condition`/`risk_level`/`requires_confirmation`/`state_summary`/`uncertainties`）、来源模式及待确认疑点。
  - **顺序动作不误判为备用分支**：仅凭时间顺序“先做 A 后做 B”绝不把 B 归入 `A.fallback`；缺少前一步明确本地失败证据时一律保持为连续步骤，并在同目标/同语义连续动作时附加 `sequential_not_fallback` 疑点，在无失败证据的接管纠正中附加 `insufficient_failure_evidence` 疑点交由用户裁决。
  - **可信本地成功条件**：沿用 D6 语义，仅可信 Win32 窗口状态/前台应用匹配/显式 UIA 状态探针标为 `trusted_local: true`；纯视觉变化、静默超时或模型自述不作为可信本地成功条件，并附加 `unverified_success_condition` 提示。
  - **草稿编辑与显式落盘**：支持改名、改范围、增删改步骤、参数化槽位、单步替换、手动挂接备用分支、切换修补模式与丢弃草稿；高风险步骤（发送/删除/付款/权限与安全设置/关闭窗口/系统修改/敏感输入/高危快捷键等，与 D8 规则严格对齐）强制锁定 `risk_level="high"`、`requires_confirmation=True`、`allow_auto_execute=False`，编辑尝试任意大小写/布尔弱化一律抛 `ValueError` 拒绝。仅当严格布尔 `confirmed is True` 时重验动态敏感词并经 `_assert_safe_persisted_payload`（含 `list/tuple/set` 遍历、禁止字段黑名单与高风险语义重验）原子写入本地 `%LOCALAPPDATA%\Orca Voice Companion\taught-skills.json`（测试可注入隔离路径，写盘失败自动回滚内存）；未确认草稿绝不落盘。
- **隐私、安全与生命周期联动（`gui_agent.py`、`relay_bridge.py`、`server.py`）**：
  - **零原始输入 / 零死坐标 / 零原始像素**：`type_text`/`web_search`/`open_url` 在进入会话内存时即刻参数化为槽位并丢弃明文；点击/拖拽/滚动仅保留 UIA 语义特征与粗粒度区域角色，拒绝持久化死坐标（`x_px`/`y_px`/`x_norm`/`y_norm`/`coords`/`bbox_list`/`window_rect`/`hwnd`）、键鼠事件流（`keystrokes`/`mouse_stream`/`raw_events`）或图像字节/Base64。
  - **敏感上下文自动暂停并拒写**：命中密码框（`is_password`/密码控件类型/密码语义）、敏感窗口（复用 `screen_frames.DEFAULT_SENSITIVE_KEYWORDS` 与动态用户敏感词、网银/钱包/无痕等）、动态敏感词/凭证词/PII/本地路径/提示词注入（同时覆盖窗口、UIA 控件与全量文本字段，最长检查 4096 字符且回调在锁外触发防死锁）或隐私区域时，录制会话立即自动 `paused` 且拒绝写入草稿，窗口仍敏感时拒绝 `resume`。
  - **不扩权、不注册为模型工具、全生命周期清空**：无后台常驻录屏、无全局键鼠钩子、无网络外发；未向 `operate_desktop` 或任何模型工具声明暴露技能学习接口。`server.py` 仅提供同源本地 `GET/POST /api/skill_teaching` 与同源严格递增 `seq` 的 WS `skill_teaching` 入口（大小写不敏感拒绝外部 `source`）。在取消示教、关闭桌面控制、关闭看屏、修改敏感词、语音/按键急停（含 `stop()` 与 `emergency_stop_desktop()`）、多 UI 并发连接、WS 断开、`close_clients` 及 `shutdown` 时均立即递增 `_epoch` 并调用 `revoke_and_clear()` 清空会话、草稿与任务缓冲。

## 隔离验证与压测

环境：Windows / Python 3.12.10 / Node v24.13.1。沿用 [D1](d1-self-interference.md) 强隔离包装（临时目录隔离 `USERPROFILE`/`LOCALAPPDATA`/`APPDATA`，拦截 `WinMM`、`socket.connect/bind`、`subprocess.Popen`、`ImageGrab.grab`、`enumerate_windows_z_order_win32` 与 `_user32`），零真实桌面、用户数据、音频或网络接触。

```powershell
$OutputEncoding=[Text.UTF8Encoding]::new($false)
$guard=((Get-Content -Raw -Encoding utf8 docs/d1-self-interference.md) -split '```python')[2].Split('`')[0]
$guard=$guard.Replace('            for fn in [a.run_unit_tests','            from types import SimpleNamespace' + "`n" + '            da._user32 = SimpleNamespace(GetForegroundWindow=lambda: 42, GetAsyncKeyState=lambda key: 0)' + "`n" + '            import verify_step33_v48_speculative_early_act as h, verify_step30_v45_stream_lines_and_instant_cmds as i' + "`n" + '            for fn in [i.test_1_line_command_grammar_parser,i.test_4_instant_20ms_command_layer,h.test_unit_speculative_early_act_core,h.test_gui_agent_seamless_handoff,a.run_unit_tests')
foreach ($t in 'verify_gui_skill_teaching.py','verify_gui_visual_memory.py','verify_gui_metrics.py','verify_gui_self_interference.py','verify_gui_action_guard.py','verify_gui_look_closer.py','verify_gui_context_budget.py','verify_gui_user_control.py','verify_gui_latency.py','verify_gui_first_round.py','verify_gui_uia_dual_locator.py','verify_gui_take_note.py','units') {
    $guard | python -X utf8 -B - $t; if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
node --check web/app.js; node --check web/visual-memory.js; node tests/verify_gui_visual_memory.mjs
$guard | python -X utf8 -B - verify_gui_skill_teaching.py --bench
$probe7=@'
            import verify_gui_skill_teaching as t, unittest
            result = unittest.TextTestRunner(verbosity=0).run(unittest.TestSuite(t.SkillTeachingTests('test_cancel_revocation_shutdown_and_concurrent_race') for _ in range(10)))
            assert result.wasSuccessful()
            print('stress7_passed=10x30_races')
'@
$guard.Replace('            runpy.run_path(''tests/''+target,run_name=''__main__'')',$probe7) | python -X utf8 -B - stress7
$guard | python -X utf8 -B - verify_gui_metrics.py --bench --repeats 20
git diff --check
```

- **D7 功能、隐私边界、安全审计加固与并发竞态**：`tests/verify_gui_skill_teaching.py` **12/12** 通过（覆盖三大入口正反例、D6 `VisualMemory` 局部变化语义联动且不持有视图、接管纠正单步替换/备用分支修补已有技能与无失败证据拒绝误判、顺序动作 A→B 不误判为备用分支、草稿编辑与高风险强制锁定不可弱化、未显式确认绝不落盘与写盘失败原子回滚、密码框/敏感窗口/动态敏感词全字段/长文本截断绕过拦截/隐私区域自动暂停拒写、`tuple` 容器与高风险语义重验持久化门禁、锁外通知防死锁、大小写 `source` 与类型校验、取消/撤权/急停/关闭/多 UI/断连清理及真实 `server.py` HTTP/WS 同源校验）。并发竞态压力测试 **300/300**（10×30 轮多线程录制/结束确认/撤权竞态）通过，无异常且清空彻底。
- **D0–D6 与 B1–B4 全量回归**：D0–D6 分别 **6 / 19 / 28 / 17 / 7 / 19 / 18** 项全过；B4/B2/B1/B3 分别 **5 / 8 / 26 / 9** 项全过；8 个既有旧版单元函数全过；D1 `patch FP=0/20 FN=0/20 poll FP=0/20 FN=0/20`；前端 `node --check` 与 `tests/verify_gui_visual_memory.mjs` 通过；D0 `--bench --repeats 20` 正常 6 组 120/120 验收、180/180 命中、240 请求、0 重试、急停 120 次后新增派发/点击 0/0、5 项故障对照完整保留；`git diff --check` 通过。全过程 `WinMM=0 process=0 connect=0 windows=0 desktop_grab=0`、`WinMM mock calls=0`。

### 合成延迟与内存峰值

|指标|样本 / 配置|实测值|说明|
|---|---|---:|---|
|主动示教 3 步生成草稿 `active_teach_3steps`|n=200（预热 20）|P50 **0.3574** / P95 **0.4719** ms|纯内存脱敏编译|
|任务后学习生成草稿 `post_task_draft`|n=200（预热 20）|P50 **0.4086** / P95 **0.5022** ms|含任务摘要脱敏与草稿构建|
|接管纠正修补已有技能 `takeover_patch`|n=200（预热 20）|P50 **1.7596** / P95 **3.4656** ms|含安全门禁与原子落盘|
|编辑草稿并确认落盘 `edit_and_confirm`|n=200（预热 20）|P50 **2.1342** / P95 **5.4786** ms|含全量序列化校验与原子替换|
|满载草稿内存（`tracemalloc` 增量）|16 份草稿 × 24 步|存活 **878,732 B** / 峰值 **929,005 B** / 清空后 **56 B**|无像素与明文滞留|

## 已知限制与可用边界

- **不含 D8 执行引擎**：D7 仅负责示教采集、语义草稿编辑、人工确认落盘与单步修补，不自动回放、不自动执行任何已保存技能（`autonomous_execution_enabled: false`），且不向模型暴露技能写入工具。
- **依赖上游提供结构化语义事件**：由于严格禁止新增后台常驻录屏与全局键鼠监听钩子，主动示教与接管纠正依赖已有受权前端/本地接口传入结构化步骤语义与 UIA 特征；缺少 UIA 标识的点击步骤不会保存死坐标，仅标记 `missing_semantic_locator` 供人工补全。
- **规则式敏感拦截与内存语义限制**：敏感词与风险分级基于确定性规则与复用现有词表，无法保证识别所有非标准界面中的隐蔽敏感内容；`tracemalloc` 统计的是 Python 分配器对象峰值而非进程 RSS，不承诺密码学级内存擦除。

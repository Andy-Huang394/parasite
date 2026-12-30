# D2 · 动作校验与旧任务失效（2026-12-28）

仅 `oscar`，`a82a58d` + 原有未提交 D0/D1，Windows / Python 3.12.10。**数字仅针对合成执行链，不代表真实桌面成功率。** 未启动应用、UIA 子进程、麦克风、真实键鼠、剪贴板、网络、真实窗口枚举或屏幕捕获；未读取用户配置，没改依赖、主项目或版本历史。

## 核验与处置

- `gemini_live_client.py` 原先在 `operate_desktop` 的 worker 外又启动线程，旧回调可能在急停后才接单。现在按接收顺序登记，模型和执行仍在 worker；`relay_bridge.py` 将原有 generation、GUI / desktop abort epoch 和取消、替代状态一直带到执行入口。失效 worker 不写迟到会话回执、不发 `WHEN_IDLE`，被替代者至多发 `SILENT` 替代通知。近 256 个非空 `operate_desktop` ID 去重，旧 ID 的取消不急停新指令。旧版直连桌面工具也先绑定任务；`speculative_early_act.py` 在调度前捕获轮次与输入基线，旧候选不执行、不回填；起手仍在途时不重开。
- `desktop_actions.py` 的 `DesktopTask` 贯穿执行锁、JSON 批内、流式行间及派发前检查。复用接管检测，输入 tick 在自身注入后刷新，光标按原始租约核对；失焦、接管、关开总开关、超时、截帧替换等不续跑旧尾步。窗口选择不再回退到已消失的候选；核对 `focus_window` 的实际前台 HWND。点击沿用 D1 避让和像素检查，有视觉依据的定位滚动、拖拽端点也比较局部。`screen_frames.py` 在 D1 成对发布元数据时递增序号，去重不推进；本机 `time.get_clock_info('monotonic')` 是 `GetTickCount64()`，分辨率 15.625 ms，仅比时戳和窗口框会漏掉短间隔替换，测试固定双时钟验证。
- `gui_agent.py` 在生产多步 JSON 中随执行定位 UIA，保留歧义/不可用回退视觉。启动、切换、布局变化后允许被动等待，旧坐标不再沿用，必要时走已有下一轮观察；**不逐步调模型**。只对本轮未执行动作的前置拒绝或预期切换重看；回执不全、异常、部分发送、落点冲突、稳定验证失败等直接结束，不重放。旧执行器用签名预检兼容，避免 `TypeError` 发生在输入发送之后又换参数发一次。Win32 复合输入核对发送数及输入/回车前焦点。确认只恢复原任务已登记的一步，校验期限、epoch、焦点和帧；不再临时关闭全局确认开关，不将审批延伸到新计划。无具体步骤的口头确认不授权任意新高风险步骤。

## 实测

`tests/verify_gui_action_guard.py` 28 项全过。实际 Python 线程的两种竞态（阻塞旧模型→新指令替代→重复 ID 与旧取消；执行锁排队→急停）各 100 次，`Ran 200 tests ... OK`。另用挂起线程启动、受控回调、输入 tick 和模拟 User32 测接单、流式间隙、补丁比较、迟到定位、确认过期/复用、粘贴与回车间切窗等。正常三步点击→输入→热键，两种协议均 3 次输入、2 次观察/模型调用（计划、验收）、1 次局部比较。

`--compare` 同进程加载改前 D0+D1 的 `desktop_actions.py`、`gui_agent.py`，其余为共用替身。每组 40 次，JSON 和行流各 20。下表数**额外的合成执行器调用**，不是任务数；首步已发生的场景允许一次，补丁内急停允许零次。最后一组旧版既重复输入又执行尾步。

|触发条件|D1 多余输入|D2 多余输入|
|---|---:|---:|
|首击后前台改变|40|0|
|首击后同 HWND 同框新帧|40|0|
|点击前局部比较里仅 GUI 急停|60|0|
|文本 `ok=True` 但字符数不符|40|0|
|写入后抛 `TypeError`|80|0|
|总计（200 次任务）|260|0|

**开销**：同进程交替先后顺序，各预热 20 次，1000 次合成 `run_goal`。两步点击→输入 + 验收；每次 2 个模型替身请求、2 帧、1 次比较；无 JPEG、真实 Win32、等待及启动线程。`perf_counter_ns`，P50 / P95（ms）。

|协议|D1|D2|P50 增量|
|---|---:|---:|---:|
|JSON|0.1809 / 0.2320|0.2428 / 0.3136|+0.0619|
|行流|0.2269 / 0.3312|0.2863 / 0.4113|+0.0594|

[D0](d0-gui-metrics.md) 6、[D1](d1-self-interference.md) 19、B4/B2/B1/B3 各 5/8/26/9 项通过，另 8 个旧版单元函数通过（不跑网络 E2E）。D1 `patch FP=0/20 FN=0/20 poll FP=0/20 FN=0/20`。D0 `--bench --repeats 20`：正常 120/120 验证通过，180/180 命中，240 次请求，0 请求/动作重试，6 组首派发 P50 151.1957–163.2327 ms、P95 166.3812–172.7819 ms；120 次急停后派发 / 点击 0/0，打断至空闲 P50 0.3102–0.5139 ms、P95 0.3952–1.1458 ms。5 故障对照 2 验证、2 失败、1 未知，3 命中、1 误点，预设请求/动作重试各 1。`WinMM=0 process=0 connect=0 windows=0 desktop_grab=0`，`WinMM mock calls=0`；`git diff --check` 通过。

## 复现

复用 D1 报告的强隔离包装，不传 `--native`。v38 直接测 `Win32DesktopExecutor.type_text`，为新增前台和按键查询补纯内存替身。`--compare` 仅在有可信改前副本时执行，副本在本工作树忽略目录，不是 HEAD。

```powershell
$OutputEncoding=[Text.UTF8Encoding]::new($false)
$guard=((Get-Content -Raw -Encoding utf8 docs/d1-self-interference.md) -split '```python')[2].Split('`')[0]
$guard=$guard.Replace('            for fn in [a.run_unit_tests','            from types import SimpleNamespace' + "`n" + '            da._user32 = SimpleNamespace(GetForegroundWindow=lambda: 42, GetAsyncKeyState=lambda key: 0)' + "`n" + '            import verify_step33_v48_speculative_early_act as h, verify_step30_v45_stream_lines_and_instant_cmds as i' + "`n" + '            for fn in [i.test_1_line_command_grammar_parser,i.test_4_instant_20ms_command_layer,h.test_unit_speculative_early_act_core,h.test_gui_agent_seamless_handoff,a.run_unit_tests')
foreach ($t in 'verify_gui_action_guard.py','verify_gui_metrics.py','verify_gui_self_interference.py','verify_gui_latency.py','verify_gui_first_round.py','verify_gui_uia_dual_locator.py','verify_gui_take_note.py','units') {
    $guard | python -X utf8 -B - $t; if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
$guard | python -X utf8 -B - verify_gui_action_guard.py --compare tmp/d2_812d266986af
$guard | python -X utf8 -B - verify_gui_metrics.py --bench --repeats 20
$probe=@'
            import verify_gui_action_guard as t, unittest
            cases = ['test_actual_worker_supersede_duplicate_and_late_cancel', 'test_exec_lock_queue_does_not_clear_abort']
            result = unittest.TextTestRunner(verbosity=0).run(unittest.TestSuite(t.GuardTests(k) for _ in range(100) for k in cases))
            assert result.wasSuccessful()
'@
$guard.Replace('            runpy.run_path(''tests/''+target,run_name=''__main__'')',$probe) | python -X utf8 -B - stress
git diff --check
```

## 边界

- 已进入 OS 的输入不能撤销；最后检查与系统调用不原子。HWND、局部像素和输入 tick 不是应用语义：同窗内焦点控件变化、极快切走再切回、自己注入时重叠的人工输入、低于阈值的外观变化仍可能漏检。回执只证实发送和能观察到的状态，不证明表单提交成功；同流 `done` 仍不是独立验收。
- UIA、前台窗口、Win32 输入、服务端均为替身。未测原生 DWM、真实键鼠、真实接收循环时延或在途网络取消。点击不额外抓图，定位滚动新增至多 1 次局部比较、拖拽至多 2 次，真实抓取代价未测。旧注入执行器没有提供前台/图像探针时不伪造验证；D0 替身仅作原口径回归。异常时可能比以前更早停手。去重是进程内有限窗口，不是跨进程幂等保证。

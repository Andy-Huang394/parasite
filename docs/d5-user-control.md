# D5 · 鼠标让权、语音急停与失败恢复（2026-12-29）

仅 `oscar`，保留工作树 D0–D4。以下是**合成事件、模拟输入和进程内流**，不是实机或从声音开始的端到端数据。未运行应用、麦克风、音频、WinMM、真实桌面、网络服务或用户配置；无新依赖、提交或推送。

## 执行边界

- `desktop_actions.py`：复用 `DesktopTask`、原有输入 tick 和 epoch。Win32 租约在移动前后、注入后、双击间、拖动中、归位前后核对位置及输入；原有等待分片至每片计划 ≤10 ms，不注册钩子、不拦截输入。只在仍持有租约时尝试一次正常归还。偏移、读回失败、急停或异常不追赶、不强制复位。只为自己已发的按下补松键。旧适配器明确报告归位失败时不二次移动；粘贴和回车间也核对输入及焦点。
- `relay_bridge.py` / `gemini_live_client.py`：本地在最终原始 ASR 经既有声纹、generation 和取消检查之后、热词及路由之前识别；连续模式初识别的规范化文本只用于判断停顿，回用原文。Live 按接收顺序优先处理打断、输入转写，再准入工具。整句白名单；短半句如「停」暂缓新桌面调用，等待后缀、终止标点、`finished` 或 `turnComplete`，不是立即撤销已在途动作；「立刻停手」等六个明确短语可提前停。走 `emergency_stop_desktop`，取消视觉流和抢跑、失效旧任务、清确认。不是取消后台 Orca 任务或关闭录播。旧连接不能派发或清理新连接。停止时隔离本句迟到追加，`turnComplete` 自身不重开桌面权限；需新的有效完整输入。旧调用 ID 不等于新指令。
- `gui_agent.py` / `speculative_early_act.py`：保留动作前可恢复观察的有限切换和 D2 的必要重看；切换前再核接管，既往已执行、已流式派发、确认后执行及抢跑结果不明都不因超时自动重放。滚动失去窗口不再改在当前鼠标处重发。`turnComplete` 或断连不清掉未核实的起手。终止时 `auto_retry=false`，按 `user_control`（让权）、`verify_first`（先核实结果）、`retry_observation`（重新发起观察）、`check_configuration`（模型/权限/返回格式）、`check_target`（目标/权限）反馈，选窗与快捷路径也检查回执。Live 失败后不能只换调用 ID 再试。D3 确认不作为失败，不更改确认、候选几何或复核预算。

## D4 对照及延迟

`tests/verify_gui_user_control.py` 19 项通过。`--compare` 同进程加载已有改前副本 `desktop_actions.py`、`gui_agent.py`、`relay_bridge.py`，共用合成夹具和 Live 信封解析器；旧版解析顺序的差异不计入下表。前两行每组左击移动回读、右击归还前、双击之间、滚动前、拖动中各 20 次。**多余操作**计事件之后的 `SetCursorPos` 或成批发送调用次数，不是出错的任务数；拖动必要的 `LEFTUP` 单列，两版各 20 次/组，不能视为无系统调用。

|触发条件|次数|D4 多余操作|D5 多余操作|
|---|---:|---:|---:|
|仅光标移动，输入 tick 不变|100|420|0|
|租约内急停标志|100|100|0|
|已输入文本，Live 收到「停止操作！」后流又给点击|40|40|0|
|文本已输入，下一轮验收超时，备用模型要求重复输入|40|40|0|

`perf_counter_ns`，中位数 / 最近秩 P95，单位 ms。拖动为模拟 User32 + 实际分片等待：在第一个拖动等待**刚开始**注入事件并起计，至 `drag_to` 返回（含松键），不是随机相位。语音从合成 `inputTranscription` 交给 `_handle_server_json` 前开始，至阻塞流的 GUI worker 返回；不含说话、VAD、ASR、真实传输或后端停止生成。内存流收到 AbortToken 关闭仍故意返回迟到字节。

|事件|n|P50 / P95|事件后结果|
|---|---:|---:|---|
|拖动中用户移动|60|8.4024 / 9.0752|0 多余，60 次必要松键|
|拖动中急停|60|8.4277 / 9.2590|0 多余，60 次必要松键|
|转写急停，Gemini / Chat Completions / Responses × 首步前后各 20|120|1.1304 / 1.9337|新增派发 / 输入 0 / 0|

- **误触**：完整正例 15/15，否定、引用、疑问、同音近形及其他意图等负例 0/24 触发，6 组分段或重复累积在首段均未提前停，拼完 3 停、3 不停；另 6/6 明确急停短语无需等待 final。补测了热词制造/掩盖停止、失效本地结果、释放取消、同包工具、替换连接、急停后迟到半句与流式迟到结果。正常鼠标/GUI 下表每版各 6,040 次测量无误停。
- **恢复**：首次观察超时→备用计划→验收为 3 次请求、1 次输入；连续超时为 2 请求、0 输入并提示重发观察；HTTP 403、超时同时接管分别仅 1 请求、0 输入。已发送时断流 1 请求、1 输入；已确认的高风险点击后验收超时为 2 请求、1 点击，复用令牌不再执行。无回执的抢跑经过 `turnComplete` 仍只打开 1 次、0 视觉请求，新的用户轮才能解除。选窗结果不明与待确认分开处理。

## 正常路径开销

同进程先后交替，每版每项预热 20 次、测 1,000 次，除特别注明外不睡眠。模拟指针路径跑生产执行逻辑；GUI 跑 `run_goal` 点击→输入→验收，每次 2 请求、2 帧、1 次比较，无真实 I/O。含等待的两组各预热 1 次、测 20 次，拖动指定 220 ms，包含安定和归还时间。单位 ms，系统调度噪声会影响结果。

|路径|D4 P50 / P95|D5 P50 / P95|
|---|---:|---:|
|单击|0.0017 / 0.0021|0.0044 / 0.0053|
|双击|0.0020 / 0.0023|0.0065 / 0.0069|
|拖动|0.0096 / 0.0134|0.0360 / 0.0480|
|滚动|0.0064 / 0.0079|0.0171 / 0.0217|
|JSON|1.5409 / 2.0052|1.5462 / 2.0269|
|行流|1.6793 / 2.1778|1.6930 / 2.4108|
|双击含等待|30.7642 / 31.3361|31.6530 / 32.0752|
|拖动含等待|242.9296 / 249.1890|251.9681 / 255.7981|

分片增加调度次数，含等待时双击和拖动中位数分别增加 0.89 和 9.04 ms。不能把不睡眠的差值当成桌面上的真实额外耗时。

## 回归与复现

使用 [D1](d1-self-interference.md) 的强隔离包装；`tests/verify_gui_latency.py` 仅给文本入口的既有抢跑替身补 `reset_turn=noop`，未更改断言。仅在改前副本可信时运行 `--compare`（执行本地 Python；缺失时跳过，不用 HEAD 代替）。本次使用的三个文件 SHA-256 顺序与上文一致：`F51A7C42289C1DE649ADF6F5E88F7300A4B9A18603B101557ED6BD290D4F13C3`、`CD85BF2802228C91CBF93FCB38D3448565F1954D5EB16B5D779ADE3F128F787C`、`5DB592847F6733C6A59EBC86A301B0856D7EBD3041A1F9807813F3FE1FB36CD4`。

```powershell
$OutputEncoding=[Text.UTF8Encoding]::new($false)
$guard=((Get-Content -Raw -Encoding utf8 docs/d1-self-interference.md) -split '```python')[2].Split('`')[0]
foreach ($t in 'verify_gui_user_control.py','verify_gui_context_budget.py','verify_gui_look_closer.py','verify_gui_action_guard.py','verify_gui_metrics.py','verify_gui_self_interference.py','verify_gui_latency.py','verify_gui_first_round.py','verify_gui_uia_dual_locator.py','verify_gui_take_note.py') {
    $guard | python -X utf8 -B - $t; if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
Get-FileHash tmp/d5_2c81a553c8bf/*.py
$guard | python -X utf8 -B - verify_gui_user_control.py --compare tmp/d5_2c81a553c8bf
$guard | python -X utf8 -B - verify_gui_metrics.py --bench --repeats 20
# 另按 D2 的 $guard.Replace 和 $probe 跑 units、stress；不跑 E2E 或 --native。
git diff --check
```

- D0–D4：6 / 19 / 28 / 17 / 7 通过。B4/B2/B1/B3：5 / 8 / 26 / 9 通过；[D2](d2-action-guard.md) 指定旧单元函数 8、并发压力 200 通过。D1 `patch FP=0/20 FN=0/20 poll FP=0/20 FN=0/20`。D3 JSON/行流各自：未标记粗点仍 20/20 误点，错答无几何 20/20 转确认，越界 20/20 拒绝，局部唯一正确 20/20 命中。D4 跑独立回归，未重跑字节基准。
- D0 正常 120/120 验收、180/180 命中、240 请求、请求/动作重试 0；急停 120 次后派发/点击 0/0。5 故障对照保留 2 验收、2 失败、1 未知，3 命中、1 误点，请求/动作重试各 1。`WinMM=0 process=0 connect=0 windows=0 desktop_grab=0`、`WinMM mock calls=0`。

**限制**：不拦截真实输入，最后一次核验与 OS 注入不原子，已发操作不能撤销；同时发生且姿态相同、tick 合并、程序自行移动光标、原生移动是否改变 tick 等仍可能漏检或误停。鼠标让权为检查点检测，不承诺阻塞网络读取期间单靠移动即可唤醒；语音急停可经现有取消令牌关闭流。Live 无可靠逐字轮次编号时，无法区分同连接乱序和真正的新完整输入；早停短语后续若被 ASR 修订也不会续跑，缺终止边界可能须重新发起。数据不代表口音、识别准确率、真实推理或 Win32 时延。仅 D5，待协调者复核通过后接续 D6。

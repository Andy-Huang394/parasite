# D4 · GUI 动态上下文与图片预算（2026-12-28）

仅 `oscar` / `a82a58d` + 未提交 D0–D3。**同组 84 个合成任务各 180 次 GUI POST，正文总量 7,879,298 → 5,863,166 B（−25.59%）。没有省请求，不代表模型降费或用户等待缩短。** 不联网、不调用原生 UIA、桌面抓取、WinMM 或真实执行器，不读用户配置。只在内存生成、处理合成像素。

## 路径与取舍

- `GeminiLiveClient.build_setup_payload` 在每次连接 / 重连的 setup 发送 `functionDeclarations`（数组 `ensure_ascii=False` 序列化 6,149 B），**不是每个 GUI 轮次**。5 个工具保留：`operate_desktop`、`look_at_screen`、`dispatch_to_orca`、`check_orca_progress`、`steer_or_cancel_orca`。不改 NON_BLOCKING、确认和选窗参数。Live 的 `realtimeInput.video` 另经看屏/监看路径，不混入 GUI 请求数。快速路径不经过视觉规划。
- `GuiAgentManager.run_goal` → `_call_vision_with_failover` → `_stream_gemini_vision` / `_stream_openai_compat_vision`。Gemini、Chat Completions、Responses 的规划、后验、重新协商每次独立发系统指令、轮次文本和 **1 张当前图**，没有 Live 工具数组或历史图。即使输出整轮 JSON，主链请求仍是 `use_line_grammar=True`。旧非流式 JSON 系统模板未改。D3 `_post_review` 另发短定位指令和单张局部图，不夹带历史，不变更预算或路由。
- `gui_agent.py`：去除重复介绍、说明及对齐空格，保留完整行命令、JSON 和 UIA 示例、流式即时执行、风险先确认、下一轮验收、网页真实性、歧义 `@look_closer` / `look_closer` 规则。带标注的系统提示 3,716 → 2,504 B。仅当 `desktop_act` 的覆盖层明确为 `None`，才再省 149 B 标注声明；未知适配器和生产已接覆盖层时保留。**下表始终提供覆盖层**。不按目标关键词裁掉浏览器、切窗、输入等工具。复核已消耗、恢复或当前帧不支持时提醒无法核实应 `failed`，不允许去标记重试。没有改解析器、执行器、权限、确认或重试规则。
- 省略空 `app_hint` 和与帧相同的重复边界，保留不同边界、窗口、进程、物理框、图像尺寸、轮次和目标。近 5 条历史仍全保留，仅成功记录去空错误、空观察和否定过期标志；非空观察、真实步骤及落点、完成数、失败详情和恢复状态保留。不改变首轮规划、抢跑提示、按请求消费的应用笔记和原有回执。
- `screen_frames.py`：仅 `trigger="gui_agent"` 且缩放后 ≤100 万像素的 JPEG 以及 `gui_agent.py` 中 ≤512×512 的复核裁图开启 Pillow `optimize=True`，优化 Huffman 表，不改质量、尺寸、量化表、色度采样、网格、裁剪、原始缓存或 `detail=high`。大图保持原编码以限制额外遍历和内存。未跳过相同画面：独立请求不能假设服务端保有上图。单测比较 q30/70/95 合成界面及噪声的签名、量化表和解码 RGB，另测超限图沿用旧字节。前测仅 JPEG save（1067×534、q70、预热 2、交替 30 次）：界面 32,194 → 24,078 B，P50 0.7911 → 1.7377 ms；噪声样本 236,061 → 229,114 B，1.7410 → 5.5942 ms。**高熵图收益小且 CPU 代价更大**，不保证每张图都变小。

## 同任务交替对照

`tests/verify_gui_context_budget.py --compare` 在同进程加载改前两个文件和当前版本。每路径预热 2 对，再交替先后测 12 对，3 种传输 × 行流 / 整轮 JSON 点击各 2 对；chain 首步为 `press ctrl+f`。合成 1600×800 负原点窗口，真实 `ScreenVisionManager.capture` 经注入帧源缩至 1067×534 / q70 并画网格。以物理目标框判定点击，命中才使后续合成画面变红，再检查新观察、末张 POST 的目标像素和 `done`；chain 另查输入顺序。局部答复由实际发出的裁图分割绿色得出，独立 UIA 几何来自 D3 替身。每对逐请求核对主图/复核类型、尺寸、全部解码 RGB 相等。`perf_counter_ns` 计 `run_goal` 到返回，含编码、序列化、内存 HTTP/SSE、局部分割、模拟执行，不含事后计数与像素比较、网络、实际推理和人的确认等待。

下表请求和结果两版相同，字节为 **12 个完整任务总计**，P50/P95 单位 ms（中位数 / 最近秩；n=12 的 P95 即最大值）。

|路径|POST|结果|系统+用户 UTF-8 B，D3→D4|JPEG B，D3→D4|D3 P50/P95|D4 P50/P95|
|---|---:|---|---:|---:|---:|---:|
|普通准确视觉|24|验收 12，误点 0|103938→69090|772452→577536|40.70/45.42|41.86/44.17|
|快捷键→点击→验收|36|验收 12，误点 0|161682→107790|1158780→866472|106.28/337.64|64.18/362.06|
|标记，可信 UIA|24|验收 12，误点 0|105018→70170|772452→577536|208.90/223.46|214.67/231.46|
|标记，局部唯一候选|36|验收 12，误点 0|109374→75702|931908→700308|233.76/242.13|225.10/265.49|
|标记，UIA 只有数量|24|待确认 12，未点|54444→37812|545784→411708|126.44/140.98|134.90/149.94|
|标记，局部候选冲突|12|拒绝 12，未点|50124→33492|386328→288936|120.96/133.43|130.49/136.69|
|**故意未标记粗点**|24|验收 0，**误点 12**|104274→69426|772656→577872|201.84/216.62|213.74/253.32|

- 正常四组各版 48/48 验收、48 命中、0 误点、120 请求，正文 5,375,136 → 3,996,564 B。其余是确认、拒绝及已知失败探针，不能合并成产品成功率。各版 180 次请求含 24 次复核、0 重试；文本 688,854 → 463,482 B（−32.72%），JPEG 5,340,360 → 4,000,368 B（−25.09%），对应 Base64 7,120,896 → 5,333,952 B。正文按 `len(body)` 含 JSON、转义、参数及 Base64，不含 HTTP 头；JPEG 和 Base64 **不相加**。无请求或响应正文落盘。
- **文本 token 粗估，单列**：每次非 ASCII 字符数 + `ceil(ASCII 字符数 / 4)`，整组合计约 206,700 → 138,204。未用服务 tokenizer，不含图像、输出、缓存或计费。合成用量、RTK、图片字节及此估计都不是账单，视觉 token 未知。
- 时延波动明显，多组 P50/P95 上升。改前同源空对照 chain 的 P50 为 61.62/60.56 ms，不能把本次差值视为提速。固定回复不能验证实际模型遵循率、是否更容易漏标或实际重试率。**D3 未标记粗点仍可能误点**，本次没有以弱化确认、去掉复核或多次重试规避它。

## 复现与回归

改前测试先跑 5 项，3 处预期失败（成功历史带空错误、JPEG 等长、提示未显式禁止猜点），同源对照请求、验收、字节与像素一致。下列 `$guard` 来自 [D1](d1-self-interference.md)。比较参数只使用本工作树已核验的改前副本（忽略目录，非 HEAD），会加载其中的 Python；缺失副本时只跑独立测试。两个源文件 SHA-256 依次为 `EC06E51543A728B7293C6ACE7C2F3EA5CE4AE34B62FA7B8BA14788B5DB17D67C`、`14276ECB4FEEB599C93493D8EF177C43F5C095B3E9AEA5EC9915277BD4289130`。

```powershell
$OutputEncoding=[Text.UTF8Encoding]::new($false)
$guard=((Get-Content -Raw -Encoding utf8 docs/d1-self-interference.md) -split '```python')[2].Split('`')[0]
$guard | python -X utf8 -B - verify_gui_context_budget.py
Get-FileHash tmp/d4_fb7769010a/gui_agent.py,tmp/d4_fb7769010a/screen_frames.py
$guard | python -X utf8 -B - verify_gui_context_budget.py --compare tmp/d4_fb7769010a
foreach ($t in 'verify_gui_look_closer.py','verify_gui_action_guard.py','verify_gui_metrics.py','verify_gui_self_interference.py','verify_gui_latency.py','verify_gui_first_round.py','verify_gui_uia_dual_locator.py','verify_gui_take_note.py') {
    $guard | python -X utf8 -B - $t; if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
# 另按 D2 的 $guard.Replace 和 $probe 执行 units、stress；不运行网络 E2E 或 --native。
$guard | python -X utf8 -B - verify_gui_metrics.py --bench --repeats 20
git diff --check
```

D4 7、D0/D1/D2/D3 6/19/28/17、B4/B2/B1/B3 5/8/26/9、[D2](d2-action-guard.md) 旧函数 8 和并发压力 200 均通过。D1 `patch FP=0/20 FN=0/20 poll FP=0/20 FN=0/20`。D3 的 JSON 和行流各自：未标记粗点 20/20 误点，错答无几何 20/20 转确认，错答越界 20/20 拒绝，局部唯一正确 20/20 命中。D0 正常 120/120 验收、180/180 命中、240 请求、请求/动作重试 0；急停 120 次后新增派发/点击 0/0；故障对照 2 验收、2 失败、1 未知，3 命中、1 误点。D0 沿用原直接 `capture_frame_detailed` 路径，不代表本次编码收益。`WinMM=0 process=0 connect=0 windows=0 desktop_grab=0`、`WinMM mock calls=0`。待协调者复核通过后接续 D5。

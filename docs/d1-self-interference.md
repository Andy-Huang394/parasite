# D1 · 自身界面与截图校验（2026-12-28）

`oscar` / `a82a58d` + 未提交 D0，Windows，Python 3.12.10、Pillow 13.0.0。**仅证实给定像素时的行为，未证实实机捕获污染。** 无法保证非输入桌面上 Pillow 的屏幕 DC 只含测试内容，未建窗或抓屏。未枚举用户窗口、操作用户桌面、访问网络或音频设备。没有新增依赖，不保存截图、窗口或坐标轨迹。

## 核验与处置

- `screen_frames._default_pillow_grabber` 调用 `ImageGrab.grab(bbox=…, all_screens=True)`。本机 Pillow 把 `include_layered_windows=False`（原默认值，现显式传入）交给 `Image.core.grabscreen_win32`，未传 `window` 时是桌面图再裁切。Z 序跳过自己只决定业务框，不能证明裁切像素中有没有自身 UI。`frameless_host` 的 Mini Orb 是非 layered 的 TOPMOST + NOACTIVATE 宿主，104 DIP 画布内有 62 DIP 球及可选徽标、气泡，`SetWindowRgn` 定形。`screen_overlay` 光标、涟漪和标注为独立 layered 透明窗。参数和 API 有无均非实际包含或排除证据。
- 仅在抓取前后最前可见非分层窗是本进程、宿主类、Mini Orb 样式，复杂 HRGN 物理扫描矩形一致且裁切面积不超过帧 2% 时，精确区域替换为中性灰，再走缓存、缩放、64×36 签名、网格/JPEG。不是还原被挡内容。无区域时 JPEG 字节不变。未知/过大/移动区域不擦像素；已知但不确定的宿主范围只拒绝相交校验。分层画布、标题匹配、其他 PID 不提供擦除依据。全屏轮询保留负虚拟屏原点。
- `ScreenVisionManager` 成对发布图像和物理元数据，去重不拿新框套旧图；失败/关闭清空依据，关闭时不启动局部抓取或稳定轮询。局部只读已发布 RGB 引用，避免整帧复制。裁切参考图和现场图相同半开区间；仅排除双方一致的精确覆盖，按可见像素重算 MAD。中心 9×9 被挡、可见不足 75%、遮挡变化、尺寸异常或无依据时，不给出“没变化”。
- `relay_bridge` 的生产 `DesktopActionManager` 配有比较器。校验失效、无匹配参考、异常或跳过返回 `stale_target`，沿用 `gui_agent` 流式/批量重新观察。先前自窗避让跳过像素校验，现在隐藏后先核对实际露出的 HWND、敏感规则和像素，`finally` 恢复。虚拟光标滑行期间新进入的自窗也拒绝，滑行后只重查点属窗，不多抓帧。保留 v43/v44 纯注入执行器无比较器的旧契约，真实 Win32 避让缺比较器拒绝。未改模型、UIA、拖滚、阈值或等待时限。

## 合成对照

`python -B tests/verify_gui_self_interference.py` → `Ran 19 tests in 0.322s` / `OK`。替换 User32、窗口源、虚拟屏、Pillow `grab` 和执行器；真实 GDI 内存椭圆测 `GetRegionData` 解码，HWND 全是假对象。640×360 负原点帧，球半径 31，距目标中心 43–47 px，同一对帧位置相同、明暗反转。每组预热两次；静止 20 对，另 20 对叠加 96×72 业务变更。误报=仅球变化却报变化；漏报=叠加业务变化却未报变化。比较返回均有效，遮挡拒绝另测，不混入分母。

|指标|改前|D1|
|---|---:|---:|
|局部误报 / 漏报|20/20、0/20|0/20、0/20|
|稳定轮询 `changed_seen` 误报 / 漏报|20/20、0/20|0/20、0/20|
|未变化角点 MAD|191.25|0.0|
|原本遮挡、校验抓取失败各一次的模拟点击|1、1|0、0（均 stale）|
|仅球动效，虚拟时钟 50 ms 轮询、100 ms 安静期、250 ms 截止|250 ms 超时|100 ms 稳定|
|完整捕获 P50/P95 ms|2.1846 / 2.6517|2.3917 / 2.7257|
|局部 P50/P95 ms|0.2924 / 0.4395|0.3170 / 0.3574|
|单次轮询 P50/P95 ms|1.3266 / 1.6213|1.3720 / 1.7009|

耗时为同脚本分批 `perf_counter_ns`，n=40/项，中位数、最近秩。捕获含网格与 JPEG，轮询用 `mock_fast=True` 跑一次；虚拟时钟另走非快速路径。未计真实窗口查询、抓屏或系统调度，差值不代表实机开销。关键输出：

```text
patch FP=0/20 FN=0/20 poll FP=0/20 FN=0/20
covered: stale= True clicks= 0
failed patch: stale= True clicks= 0
cursor simulated MAD= 21.41 changed= False
annotation simulated MAD= 55.4 changed= True
clock changing= False settled= True ms= 100.0
clock changing= True settled= False ms= 250.0
```

**残余边界**：强行合成真实渲染器的光标/白色标注框仅为风险探针，前后结果相同，后者仍可误报；不盲屏蔽分层窗口。未核验 DWM、混合 DPI、实际 WebView2 绘制与原生抓取是否包含这些层，亦不覆盖 `--framed` 外进程浏览器。形状/位置变动、大气泡可继续触发变化；低于原有 MAD 阈值的细微变化可能漏检。采样非原子，不能保证最后检查和 OS 点击间没有变化。实机对照需隔离 VM 的专用无用户桌面。

## 复现与回归

下面的 Python 块可分别用 PowerShell here-string 管道到 `python -B -`。改前加载两份原版代码，不切分支、不覆盖 D0。6 项预期 5 失败，分层探针前后一致：

```python
from pathlib import Path
import subprocess,sys,types,unittest
for name in ('screen_frames','desktop_actions'):
    source = subprocess.check_output(['git','show','a82a58d:'+name+'.py'])
    mod=types.ModuleType(name); mod.__file__=str(Path(name+'.py').resolve()); sys.modules[name]=mod
    exec(compile(source,mod.__file__,'exec'),mod.__dict__)
sys.path.insert(0,'tests')
import verify_gui_self_interference as probe
cases='metrics boundary dodge failed_patch settle_clock layered_risk_only'.split()
suite=unittest.TestSuite(probe.Interference('test_'+c) for c in cases)
r=unittest.TextTestRunner().run(suite)
assert not r.errors and len(r.failures)==5
```

[原 D0](d0-gui-metrics.md) 的默认六项全过，B4/B2/B1/B3 分别 5/8/26/9 项通过。`--bench --repeats 20` 正常组 120/120 已验证，180/180 命中，六组首派发 P50 150.5332–159.1274 ms；120 次急停后新增派发/点击 0/0；故障对照 2 验证、2 失败、1 未知，3 命中、1 误点。D0 替身未接生产比较器，不能替代上面的 D1 对照。节选：

```text
profile_requests_ms {"False": {"n": 1000, "p50": 1.5408, "p95": 2.1512}, "True": {"n": 1000, "p50": 1.5602, "p95": 2.0797}}
WinMM=0 process=0 connect=0 windows=0 desktop_grab=0
WinMM mock calls=0
```

强隔离回归：将下块赋给 `$guard`，按下方命令每项独立进程运行。旧脚本只跑指定单元函数，绝不整文件启动 E2E。B3 原 `asyncio.run` 在 Windows 用 loopback socketpair 自唤醒，被 bind 禁令拦截；直接送入协程又没有 `to_thread` 所需事件循环。最终使用无自管道的离线事件循环，不放开网络。

```python
import sys, os, ctypes, socket, tempfile, subprocess, runpy, asyncio
from unittest.mock import Mock
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / 'tests'))
with tempfile.TemporaryDirectory(dir=Path.cwd()) as d:
    env = {k:os.getenv(k,'') for k in ('SystemRoot','WINDIR','PATH','COMSPEC','PATHEXT')}
    os.environ.clear(); os.environ.update(env, **dict.fromkeys(('USERPROFILE','HOME','LOCALAPPDATA','APPDATA','ORCA_RELAY_DIR','TMP','TEMP'),d))
    tempfile.tempdir = d
    dll, wm = ctypes.WinDLL, Mock()
    ctypes.WinDLL = lambda n,*a,**kw: wm if str(n).lower()=='winmm' else dll(n,*a,**kw)
    import mic_winmm
    ctypes.WinDLL = dll; mic_winmm.set_winmm_blocked(True)
    import screen_frames as sf, desktop_actions as da, screen_overlay as so
    def deny(*a,**kw): raise AssertionError('native/io')
    sf._user32 = da._user32 = so._user32 = None
    socket.socket.connect = socket.socket.bind = subprocess.Popen = sf.ImageGrab.grab = sf.enumerate_windows_z_order_win32 = deny
    target = sys.argv[1]; sys.argv = sys.argv[1:]
    try:
        if target == 'units':
            sys.modules['server'] = sys.modules['playwright.sync_api'] = Mock()
            import verify_step22_annotate_act_and_thinking_orb as a, verify_step23_grid_ruler_and_smart_enter as b
            import verify_step28_v43_dodge_filter_and_terra_provider as c, verify_step29_v44_act_first_nonblocking_virtual_cursor as e
            for fn in [a.run_unit_tests,b.run_unit_tests,c.test_bug2_parasite_auto_dodge,e.test_2_virtual_cursor_trajectory_ripple_hide_and_takeover]:
                fn()
        else:
            if target == 'verify_gui_take_note.py':
                class OfflineLoop(asyncio.SelectorEventLoop):
                    def _make_self_pipe(self): self._selector.select=lambda t: []
                    def _close_self_pipe(self): pass
                    def _write_to_self(self): pass
                asyncio.get_event_loop_policy()._loop_factory = OfflineLoop
            runpy.run_path('tests/'+target,run_name='__main__')
    finally:
        assert not wm.mock_calls and not any(mic_winmm.get_winmm_call_counts().values())
        print('WinMM mock calls=0')
```

```powershell
foreach ($t in 'verify_gui_metrics.py','verify_gui_latency.py','verify_gui_first_round.py','verify_gui_uia_dual_locator.py','verify_gui_take_note.py','units') {
    $guard | python -B - $t; if ($LASTEXITCODE) { exit $LASTEXITCODE }
}
$guard | python -B - verify_gui_metrics.py --bench --repeats 20
git diff --check -- screen_frames.py desktop_actions.py
```

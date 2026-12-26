"""Windows WinMM streaming microphone capture (explicit hold-to-talk only).

- Default mic is OFF. Opens only while explicitly recording.
- Captures 16 kHz mono 16-bit PCM into small ring buffers (~32 ms per chunk)
  so real-time RMS / FFT / F0 pitch can drive the dual-layer sphere immediately.
- Never writes audio recordings to disk.
- Maps Windows MMRESULT error codes into actionable Chinese permission / device prompts.
"""

from __future__ import annotations

import ctypes as c
from ctypes import wintypes as wt
import threading
import time
from typing import Callable, Dict, List, Optional

INPUT_RATE = 16000
MAX_SECONDS = 15
CHUNK_SAMPLES = 512  # 32 ms @ 16 kHz -> ~31 Hz real-time metrics
CHUNK_BYTES = CHUNK_SAMPLES * 2
RING_BUFFERS = 16
WHDR_DONE = 0x00000001
WAVE_MAPPER = 0xFFFFFFFF

WINMM = c.WinDLL("winmm")


class WaveFormat(c.Structure):
    _pack_ = 1
    _fields_ = [
        ("tag", wt.WORD),
        ("channels", wt.WORD),
        ("rate", wt.DWORD),
        ("byte_rate", wt.DWORD),
        ("align", wt.WORD),
        ("bits", wt.WORD),
        ("extra", wt.WORD),
    ]


class WaveHeader(c.Structure):
    _fields_ = [
        ("data", c.c_void_p),
        ("capacity", wt.DWORD),
        ("recorded", wt.DWORD),
        ("user", c.c_size_t),
        ("flags", wt.DWORD),
        ("loops", wt.DWORD),
        ("next", c.c_void_p),
        ("reserved", c.c_size_t),
    ]


class WaveInCapsW(c.Structure):
    _pack_ = 1
    _fields_ = [
        ("wMid", wt.WORD),
        ("wPid", wt.WORD),
        ("vDriverVersion", wt.UINT),
        ("szPname", wt.WCHAR * 32),
        ("dwFormats", wt.DWORD),
        ("wChannels", wt.WORD),
        ("wReserved1", wt.WORD),
    ]


for _name, _args in {
    "waveInGetNumDevs": (),
    "waveInGetDevCapsW": (c.c_size_t, c.POINTER(WaveInCapsW), wt.UINT),
    "waveInOpen": (
        c.POINTER(wt.HANDLE),
        wt.UINT,
        c.POINTER(WaveFormat),
        c.c_size_t,
        c.c_size_t,
        wt.DWORD,
    ),
    "waveInPrepareHeader": (wt.HANDLE, c.POINTER(WaveHeader), wt.UINT),
    "waveInUnprepareHeader": (wt.HANDLE, c.POINTER(WaveHeader), wt.UINT),
    "waveInAddBuffer": (wt.HANDLE, c.POINTER(WaveHeader), wt.UINT),
    "waveInStart": (wt.HANDLE,),
    "waveInReset": (wt.HANDLE,),
    "waveInClose": (wt.HANDLE,),
}.items():
    _fn = getattr(WINMM, _name)
    _fn.argtypes = _args
    _fn.restype = wt.UINT


WINMM_CALL_COUNTS: Dict[str, int] = {"enumerate": 0, "open": 0}
_WINMM_BLOCKED = False


def set_winmm_blocked(blocked: bool) -> None:
    """When True (e.g. --fake-mic tests), any real WinMM enum/open raises immediately."""
    global _WINMM_BLOCKED
    _WINMM_BLOCKED = bool(blocked)


def get_winmm_call_counts() -> Dict[str, int]:
    return dict(WINMM_CALL_COUNTS)


class MicrophoneError(RuntimeError):
    def __init__(self, code: str, message: str, mm_code: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.mm_code = mm_code


def list_input_devices() -> List[Dict[str, object]]:
    """Enumerate currently attached Windows waveIn microphone devices."""
    WINMM_CALL_COUNTS["enumerate"] += 1
    if _WINMM_BLOCKED:
        raise RuntimeError("WinMM enumeration blocked in --fake-mic mode")
    count = int(WINMM.waveInGetNumDevs())
    devices: List[Dict[str, object]] = []
    for idx in range(count):
        caps = WaveInCapsW()
        rc = WINMM.waveInGetDevCapsW(idx, c.byref(caps), c.sizeof(caps))
        if rc == 0:
            devices.append(
                {
                    "id": idx,
                    "name": caps.szPname.strip() or f"麦克风 #{idx + 1}",
                    "channels": int(caps.wChannels),
                }
            )
    return devices


def _map_winmm_error(fn_name: str, code: int) -> MicrophoneError:
    # Standard Windows MMRESULT codes
    if code in (2, 6):  # MMSYSERR_BADDEVICEID / MMSYSERR_NODRIVER
        return MicrophoneError(
            "no_device",
            "未检测到可用麦克风设备，请接入麦克风后点击「重新检测设备」。",
            code,
        )
    if code in (4, 5):  # MMSYSERR_ALLOCATED / MMSYSERR_INVALHANDLE
        return MicrophoneError(
            "permission_or_busy",
            "麦克风访问被拒绝或正被其他应用占用。请检查 Windows「设置 → 隐私和安全性 → 麦克风」权限后重试。",
            code,
        )
    if code == 32:  # WAVERR_BADFORMAT
        return MicrophoneError(
            "bad_format",
            "默认麦克风不支持 16 kHz 单声道 16-bit 采集格式，请检查系统默认输入设备。",
            code,
        )
    return MicrophoneError(
        "device_error",
        f"麦克风操作失败（{fn_name} 错误码 {code}）。请检查设备连接或系统麦克风权限。",
        code,
    )


def _ok(fn_name: str, *args) -> None:
    rc = int(getattr(WINMM, fn_name)(*args))
    if rc != 0:
        raise _map_winmm_error(fn_name, rc)


class StreamingMicrophone:
    """Streams real-time 16 kHz s16le chunks while recording, never touching disk."""

    def __init__(
        self,
        on_chunk: Optional[Callable[[bytes, float], None]] = None,
        on_disconnect: Optional[Callable[[MicrophoneError], None]] = None,
        on_limit: Optional[Callable[[], None]] = None,
        *,
        max_seconds: Optional[int] = MAX_SECONDS,
        retain_buffer: bool = True,
    ):
        WINMM_CALL_COUNTS["open"] += 1
        if _WINMM_BLOCKED:
            raise RuntimeError("WinMM microphone open blocked in --fake-mic mode")
        if int(WINMM.waveInGetNumDevs()) <= 0:
            raise MicrophoneError(
                "no_device",
                "未检测到可用麦克风设备，请接入麦克风后点击「重新检测设备」。",
            )

        self._on_chunk = on_chunk
        self._on_disconnect = on_disconnect
        self._on_limit = on_limit
        self._lock = threading.Lock()
        self._handle: Optional[wt.HANDLE] = wt.HANDLE()
        self._closed = False
        self._chunks: List[bytes] = []
        self._total_bytes = 0
        self._retain_buffer = bool(retain_buffer)
        self._max_bytes: Optional[int] = (
            int(max_seconds) * INPUT_RATE * 2 if max_seconds is not None else None
        )
        self._started_at = time.monotonic()

        self._buffers = [c.create_string_buffer(CHUNK_BYTES) for _ in range(RING_BUFFERS)]
        self._headers = [
            WaveHeader(data=c.addressof(buf), capacity=CHUNK_BYTES)
            for buf in self._buffers
        ]
        self._prepared = [False] * RING_BUFFERS

        fmt = WaveFormat(1, 1, INPUT_RATE, INPUT_RATE * 2, 2, 16, 0)
        try:
            _ok("waveInOpen", c.byref(self._handle), WAVE_MAPPER, c.byref(fmt), 0, 0, 0)
            for i, hdr in enumerate(self._headers):
                _ok("waveInPrepareHeader", self._handle, c.byref(hdr), c.sizeof(hdr))
                self._prepared[i] = True
                _ok("waveInAddBuffer", self._handle, c.byref(hdr), c.sizeof(hdr))
            _ok("waveInStart", self._handle)
        except Exception:
            self.close()
            raise

        self._stop_evt = threading.Event()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()

    def _poll_loop(self) -> None:
        last_chunk_at = time.monotonic()
        while not self._stop_evt.is_set():
            any_done = False
            with self._lock:
                if self._closed or not self._handle:
                    break
                for i, hdr in enumerate(self._headers):
                    if hdr.flags & WHDR_DONE:
                        any_done = True
                        last_chunk_at = time.monotonic()
                        recorded = min(int(hdr.recorded), CHUNK_BYTES) & ~1
                        if recorded > 0:
                            data = self._buffers[i].raw[:recorded]
                            if self._retain_buffer:
                                self._chunks.append(data)
                            self._total_bytes += recorded
                            elapsed = time.monotonic() - self._started_at
                            if self._on_chunk:
                                try:
                                    self._on_chunk(data, elapsed)
                                except Exception:
                                    pass
                        if self._max_bytes is not None and self._total_bytes >= self._max_bytes:
                            self._stop_evt.set()
                            if self._on_limit:
                                threading.Thread(target=self._on_limit, daemon=True).start()
                            return
                        hdr.recorded = 0
                        hdr.flags &= ~WHDR_DONE
                        rc = int(WINMM.waveInAddBuffer(self._handle, c.byref(hdr), c.sizeof(hdr)))
                        if rc != 0:
                            err = MicrophoneError(
                                "disconnected",
                                "麦克风设备在录音过程中断开连接，请检查设备后重试。",
                                rc,
                            )
                            self._stop_evt.set()
                            if self._on_disconnect:
                                threading.Thread(
                                    target=self._on_disconnect, args=(err,), daemon=True
                                ).start()
                            return

            # Detect silent mid-stream device disconnect (>1.5s without a single 32ms buffer)
            if not any_done:
                if int(WINMM.waveInGetNumDevs()) <= 0 or (time.monotonic() - last_chunk_at > 1.8):
                    err = MicrophoneError(
                        "disconnected",
                        "麦克风无音频流或已断开连接，请检查连接与系统权限后重试。",
                    )
                    self._stop_evt.set()
                    if self._on_disconnect:
                        threading.Thread(
                            target=self._on_disconnect, args=(err,), daemon=True
                        ).start()
                    return
                time.sleep(0.008)

    def close(self) -> bytes:
        self._stop_evt.set()
        if hasattr(self, "_thread") and self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout=0.5)

        with self._lock:
            if self._closed:
                return b"".join(self._chunks)
            self._closed = True
            handle = self._handle
            self._handle = None
            if handle:
                try:
                    WINMM.waveInReset(handle)
                except Exception:
                    pass
                # Harvest any trailing completed bytes after waveInReset
                for i, hdr in enumerate(self._headers):
                    if self._prepared[i]:
                        if (hdr.flags & WHDR_DONE) and hdr.recorded:
                            rec = min(int(hdr.recorded), CHUNK_BYTES) & ~1
                            if rec > 0 and self._retain_buffer and (
                                self._max_bytes is None or self._total_bytes < self._max_bytes
                            ):
                                self._chunks.append(self._buffers[i].raw[:rec])
                                self._total_bytes += rec
                        try:
                            WINMM.waveInUnprepareHeader(handle, c.byref(hdr), c.sizeof(hdr))
                        except Exception:
                            pass
                        self._prepared[i] = False
                try:
                    WINMM.waveInClose(handle)
                except Exception:
                    pass
            return b"".join(self._chunks)

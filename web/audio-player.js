/**
 * Real-time 24 kHz s16le PCM Web Audio Player with strict generation isolation.
 *
 * - Rejects any PCM chunk whose generation !== activeGeneration (never plays, never raises energy).
 * - Aligns audio-reactive orb metrics directly with active playback callback time (`audioCtx.currentTime`).
 * - During wait-for-first-chunk or inter-segment silence (>=500ms), returns strictly 0 energy.
 * - `stop(newGen)` synchronously disconnects all sources, zeros gain, and snaps metrics to 0 (<1ms).
 */

const SAMPLE_RATE = 24000;
const FLAG_PIPELINED = 0x01;
const KIND_FILLER = 7;
const KIND_LIVE = 8;

function analyzeFloatSlice(slice, sampleRate) {
  const n = slice.length;
  if (!n) {
    return { active: false, rms: 0, level: 0, db: -96, low: 0, mid: 0, high: 0, pitch_hz: 0, pitch_norm: 0, voiced: 0 };
  }
  let mean = 0;
  for (let i = 0; i < n; i++) mean += slice[i];
  mean /= n;

  let sumSq = 0;
  for (let i = 0; i < n; i++) {
    const v = slice[i] - mean;
    sumSq += v * v;
  }
  const rms = Math.sqrt(sumSq / n);
  if (rms < 1e-4) {
    return { active: false, rms: 0, level: 0, db: -96, low: 0, mid: 0, high: 0, pitch_hz: 0, pitch_norm: 0, voiced: 0 };
  }

  const db = Math.max(-96, 20 * Math.log10(Math.max(rms, 1e-6)));
  const level = Math.min(1, Math.max(0, rms * 3.4));

  // Lightweight 3-band energy via Goertzel / zero-crossing + band filters (fast in JS per frame)
  // Low (180Hz), Mid (950Hz), High (3400Hz) probes + envelope split
  const probeBand = (freq) => {
    const w = (2 * Math.PI * freq) / sampleRate;
    const coeff = 2 * Math.cos(w);
    let s1 = 0, s2 = 0;
    for (let i = 0; i < n; i++) {
      const s0 = (slice[i] - mean) + coeff * s1 - s2;
      s2 = s1;
      s1 = s0;
    }
    const power = Math.max(0, s1 * s1 + s2 * s2 - coeff * s1 * s2);
    return Math.sqrt(power) / n;
  };

  const low = Math.min(1, probeBand(180) * 6.5 + probeBand(260) * 4.5);
  const mid = Math.min(1, probeBand(700) * 7.5 + probeBand(1400) * 7.5);
  const high = Math.min(1, probeBand(3000) * 9.0 + probeBand(4800) * 9.0);

  // Autocorrelation F0 pitch (80..420 Hz)
  let pitch_hz = 0;
  let pitch_norm = 0;
  let voiced = 0;
  if (rms >= 0.008 && n >= 320) {
    const minLag = Math.floor(sampleRate / 420);
    const maxLag = Math.min(n - 2, Math.floor(sampleRate / 80));
    let r0 = 0;
    for (let i = 0; i < n; i++) {
      const v = slice[i] - mean;
      r0 += v * v;
    }
    if (r0 > 1e-7) {
      let bestPeak = 0;
      let bestLag = 0;
      // Step by 2 samples for speed, then refine +/-1
      for (let lag = minLag; lag <= maxLag; lag += 2) {
        let sum = 0;
        const limit = n - lag;
        for (let i = 0; i < limit; i++) {
          sum += (slice[i] - mean) * (slice[i + lag] - mean);
        }
        const norm = sum / r0;
        if (norm > bestPeak) {
          bestPeak = norm;
          bestLag = lag;
        }
      }
      if (bestPeak >= 0.42 && bestLag > 0) {
        pitch_hz = sampleRate / bestLag;
        pitch_norm = Math.min(1, Math.max(0, (pitch_hz - 85) / (340 - 85)));
        voiced = Math.min(1, Math.max(0, (bestPeak - 0.35) / 0.55));
      }
    }
  }

  return {
    active: true,
    rms: Number(rms.toFixed(5)),
    level: Number(level.toFixed(4)),
    db: Number(db.toFixed(1)),
    low: Number(low.toFixed(4)),
    mid: Number(mid.toFixed(4)),
    high: Number(high.toFixed(4)),
    pitch_hz: Number(pitch_hz.toFixed(1)),
    pitch_norm: Number(pitch_norm.toFixed(4)),
    voiced: Number(voiced.toFixed(4)),
  };
}

export function createPcmAudioPlayer({ onPlaybackStart, onFirstAudioScheduled, onPlaybackDrained } = {}) {
  let ctx = null;
  let masterGain = null;
  let fillerGain = null;
  let analyser = null;
  let tdBuf = null;
  let fdBuf = null;

  let activeGeneration = 0;
  let streamEndedForGen = false;
  let nextPlayTime = 0;
  let activeNodes = new Set();
  let fillerNodes = new Set();
  let fillerActive = false;
  let fillerActiveGen = -1;
  let fillerNextPlayTime = 0;
  let fillerPlayedCount = 0;
  let fillerStoppedCount = 0;
  let fillerChunksAccepted = 0;
  let fillerLastStopReason = '';
  let fillerLastStopMs = 0;
  let fillerFirstScheduledMs = 0;
  let pendingFrames = [];
  let pendingSamples = 0;
  let prebufferSeconds = 1.5;
  let underrunCount = 0;
  let isPipelinedStream = false;
  let completedPieces = 0;
  let firstFrameArrivalMs = 0;
  let initialBurstSamples = 0;
  let totalReceivedSamples = 0;
  let smoothedArrivalRatio = 0;
  let rateReliable = false;
  let lastTargetPrebufferSec = 1.5;
  let bufferedSecAtStart = 0;
  let firstAudioScheduledMs = 0;
  let lastClientPlaybackDelayMs = 0;
  let lastPrebufferWaitMs = 0;
  let lastScheduledEndAt = 0;
  let scheduledGapCount = 0;
  let totalGapMs = 0;
  let maxGapMs = 0;
  let unityRate = true;
  let scheduledSegments = []; // { startTime, endTime, samples, wallStartMs, wallEndMs }

  // Monotonic telemetry for verification
  let droppedStaleChunks = 0;
  let droppedReceiptChunks = 0;
  let acceptedChunks = 0;
  let liveChunksAccepted = 0;
  let firstChunkQueuedMs = 0;
  let firstPlaybackCallbackMs = 0;
  let lastStopMs = 0;
  let lastWallEndMs = 0;
  let lastObservedCtxTime = -1;
  let ctxClockAdvancing = false;
  let drainFallbackTimer = null;

  function ensureContext() {
    if (!ctx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      ctx = new AC({ sampleRate: SAMPLE_RATE });
      masterGain = ctx.createGain();
      masterGain.gain.value = 1.0;
      fillerGain = ctx.createGain();
      fillerGain.gain.value = 1.0;
      fillerGain.connect(ctx.destination);
      analyser = ctx.createAnalyser();
      analyser.fftSize = 512;
      analyser.smoothingTimeConstant = 0.55;
      masterGain.connect(analyser);
      analyser.connect(ctx.destination);
      tdBuf = new Float32Array(analyser.fftSize);
      fdBuf = new Uint8Array(analyser.frequencyBinCount);
      lastObservedCtxTime = ctx.currentTime;
      ctxClockAdvancing = false;
    }
    if (ctx.state === 'suspended') {
      ctx.resume().catch(() => {});
    }
    if (ctx.currentTime > lastObservedCtxTime + 0.0005) {
      lastObservedCtxTime = ctx.currentTime;
      ctxClockAdvancing = true;
    }
    return ctx;
  }

  function unlock() {
    try {
      ensureContext();
    } catch {}
  }

  function setActiveGeneration(gen) {
    if (gen > activeGeneration) {
      stop(gen);
    } else {
      activeGeneration = gen;
    }
  }

  function stopFiller(reason = 'stopped') {
    const wasActive = fillerActive || fillerNodes.size > 0;
    fillerActive = false;
    fillerActiveGen = -1;
    fillerNextPlayTime = 0;
    for (const node of fillerNodes) {
      try {
        node.onended = null;
        node.stop();
        node.disconnect();
      } catch {}
    }
    fillerNodes.clear();
    if (fillerGain && ctx) {
      try {
        fillerGain.gain.cancelScheduledValues(ctx.currentTime);
        fillerGain.gain.setValueAtTime(0, ctx.currentTime);
        fillerGain.gain.setValueAtTime(1.0, ctx.currentTime + 0.008);
      } catch {}
    }
    if (wasActive) {
      fillerStoppedCount += 1;
      fillerLastStopReason = String(reason || 'stopped');
      fillerLastStopMs = performance.now();
    }
    return wasActive;
  }

  function scheduleFillerPcm(view, generation, seq, sampleCount) {
    const ac = ensureContext();
    if (fillerGain) {
      try {
        fillerGain.gain.cancelScheduledValues(ac.currentTime);
        fillerGain.gain.setValueAtTime(1.0, ac.currentTime);
      } catch {}
    }
    if (fillerActiveGen !== generation) {
      fillerNextPlayTime = 0;
      fillerActiveGen = generation;
      fillerPlayedCount += 1;
      fillerFirstScheduledMs = performance.now();
    }
    const samples = new Float32Array(sampleCount);
    for (let i = 0; i < sampleCount; i++) {
      const s = view.getInt16(10 + i * 2, true);
      samples[i] = s / 32768.0;
    }
    const buffer = ac.createBuffer(1, sampleCount, SAMPLE_RATE);
    buffer.copyToChannel(samples, 0);
    const src = ac.createBufferSource();
    src.buffer = buffer;
    src.connect(fillerGain || ac.destination);
    const startAt = Math.max(ac.currentTime + 0.004, fillerNextPlayTime);
    const duration = sampleCount / SAMPLE_RATE;
    fillerNextPlayTime = startAt + duration;
    fillerActive = true;
    fillerNodes.add(src);
    fillerChunksAccepted += 1;
    src.onended = () => {
      fillerNodes.delete(src);
      try { src.disconnect(); } catch {}
      if (fillerNodes.size === 0) {
        fillerActive = false;
      }
    };
    try {
      src.start(startAt);
    } catch {
      fillerNodes.delete(src);
      if (fillerNodes.size === 0) fillerActive = false;
    }
    return true;
  }

  function stop(newGeneration = null) {
    lastStopMs = performance.now();
    stopFiller('player_stop');
    if (drainFallbackTimer) {
      clearTimeout(drainFallbackTimer);
      drainFallbackTimer = null;
    }
    if (typeof newGeneration === 'number') {
      activeGeneration = newGeneration;
    }
    streamEndedForGen = false;
    nextPlayTime = 0;
    pendingFrames = [];
    pendingSamples = 0;
    prebufferSeconds = 1.5;
    underrunCount = 0;
    isPipelinedStream = false;
    completedPieces = 0;
    firstFrameArrivalMs = 0;
    initialBurstSamples = 0;
    totalReceivedSamples = 0;
    smoothedArrivalRatio = 0;
    rateReliable = false;
    lastTargetPrebufferSec = 1.5;
    bufferedSecAtStart = 0;
    firstAudioScheduledMs = 0;
    lastClientPlaybackDelayMs = 0;
    lastPrebufferWaitMs = 0;
    lastScheduledEndAt = 0;
    scheduledGapCount = 0;
    totalGapMs = 0;
    maxGapMs = 0;
    unityRate = true;
    lastWallEndMs = 0;
    firstChunkQueuedMs = 0;
    firstPlaybackCallbackMs = 0;
    scheduledSegments = [];

    for (const node of activeNodes) {
      try {
        node.onended = null;
        node.stop();
        node.disconnect();
      } catch {}
    }
    activeNodes.clear();

    if (masterGain && ctx) {
      try {
        masterGain.gain.cancelScheduledValues(ctx.currentTime);
        masterGain.gain.setValueAtTime(0, ctx.currentTime);
        // Restore gain slightly later for future turns
        masterGain.gain.setValueAtTime(1.0, ctx.currentTime + 0.012);
      } catch {}
    }
  }

  function enqueuePcmFrame(arrayBuffer) {
    if (arrayBuffer.byteLength < 10) return false;
    const view = new DataView(arrayBuffer);
    const generation = view.getUint32(0, false);
    const seq = view.getUint32(4, false);
    const kindCode = view.getUint8(8);
    const flags = view.getUint8(9);

    // Waiting-stage receipt (legacy kindCode 1) is permanently disabled
    if (kindCode === 1) {
      droppedReceiptChunks++;
      return false;
    }

    // STRICT generation isolation: stale chunks are dropped immediately!
    if (generation !== activeGeneration) {
      droppedStaleChunks++;
      return false;
    }

    const pcmBytes = arrayBuffer.byteLength - 10;
    const sampleCount = Math.floor(pcmBytes / 2);
    if (sampleCount <= 0) return false;

    // Cached thinking-wait filler PCM plays immediately on its own isolated gain path
    if (kindCode === KIND_FILLER) {
      scheduleFillerPcm(view, generation, seq, sampleCount);
      return true;
    }

    // Any formal reply / audition / test audio immediately cuts off any active filler
    if (fillerActive || fillerNodes.size > 0) {
      stopFiller('reply_audio_arrived');
    }

    // Test/demo PCM (6) and Gemini Live direct 24kHz PCM (8) bypass Breeze 1.5s prebuffer
    // for ultra-low-latency direct Web Audio playback & real-time level/FFT/F0 analysis.
    if (kindCode === 6 || kindCode === KIND_LIVE) {
      if (kindCode === KIND_LIVE) {
        liveChunksAccepted += 1;
      }
      schedulePcm(view, generation, seq, kindCode, sampleCount);
      return true;
    }
    if (flags & FLAG_PIPELINED) {
      isPipelinedStream = true;
    }
    const nowPerf = performance.now();
    if (!firstFrameArrivalMs) {
      firstFrameArrivalMs = nowPerf;
    }
    totalReceivedSamples += sampleCount;
    const elapsedSinceFirstMs = nowPerf - firstFrameArrivalMs;
    // Samples delivered inside the initial loopback flush burst (<= 55ms from first frame)
    // were synthesized before arrival began; exclude them when estimating steady-state rate.
    if (elapsedSinceFirstMs <= 55) {
      initialBurstSamples += sampleCount;
    } else {
      const postBurstSamples = Math.max(0, totalReceivedSamples - initialBurstSamples);
      const wallSec = elapsedSinceFirstMs / 1000;
      const postBurstAudioSec = postBurstSamples / SAMPLE_RATE;
      // Only treat steady-state arrival rate as reliable once we have >= 260ms of real wall-clock
      // elapsed time AND >= 240ms of post-burst audio (prevents single-flush 240x misjudgment!).
      if (wallSec >= 0.26 && postBurstAudioSec >= 0.24) {
        const rawRatio = Math.min(6.0, Math.max(0.2, postBurstAudioSec / wallSec));
        smoothedArrivalRatio = rateReliable
          ? (smoothedArrivalRatio * 0.65 + rawRatio * 0.35)
          : rawRatio;
        rateReliable = true;
      }
    }

    const ac = ensureContext();
    const dry = !nextPlayTime || (ac.currentTime + 0.008 >= nextPlayTime && nowPerf + 8 >= lastWallEndMs);
    if (!dry && pendingFrames.length === 0) {
      schedulePcm(view, generation, seq, kindCode, sampleCount);
    } else {
      if (nextPlayTime && pendingFrames.length === 0) {
        underrunCount++;
        prebufferSeconds = Math.min(3.0, prebufferSeconds + 0.5);
      }
      pendingFrames.push([view, generation, seq, kindCode, sampleCount]);
      pendingSamples += sampleCount;
      const bufferedSec = pendingSamples / SAMPLE_RATE;
      const targetPrebuffer = computeTargetPrebuffer();
      lastTargetPrebufferSec = targetPrebuffer;
      if (bufferedSec >= targetPrebuffer) {
        if (!nextPlayTime) {
          bufferedSecAtStart = bufferedSec;
        }
        flushPending();
      }
    }
    return true;
  }

  function computeTargetPrebuffer() {
    if (!isPipelinedStream || nextPlayTime || underrunCount > 0) {
      return prebufferSeconds;
    }
    // Safe watermark when stream rate is not yet provably faster than real-time:
    // protects against single-flush bursts & near-1.0x Breeze decoding underruns.
    if (!rateReliable) {
      return Math.max(1.25, Math.min(prebufferSeconds, 1.45));
    }
    if (smoothedArrivalRatio >= 2.1 && pendingFrames.length >= 6) {
      return 0.64;
    }
    if (smoothedArrivalRatio >= 1.55 && pendingFrames.length >= 6) {
      return 0.88;
    }
    if (smoothedArrivalRatio >= 1.25) {
      return 1.15;
    }
    // Slow / <= 1.0x stream: guard with fuller cushion to prevent mid-sentence underrun
    return Math.max(1.45, prebufferSeconds);
  }

  function flushPending() {
    const frames = pendingFrames;
    pendingFrames = [];
    pendingSamples = 0;
    for (const frame of frames) schedulePcm(...frame);
  }

  function schedulePcm(view, generation, seq, kindCode, sampleCount) {
    const ac = ensureContext();
    if (masterGain) {
      try {
        masterGain.gain.setValueAtTime(1.0, ac.currentTime);
      } catch {}
    }

    const samples = new Float32Array(sampleCount);
    for (let i = 0; i < sampleCount; i++) {
      const s = view.getInt16(10 + i * 2, true);
      samples[i] = s / 32768.0;
    }

    const buffer = ac.createBuffer(1, sampleCount, SAMPLE_RATE);
    buffer.copyToChannel(samples, 0);

    const src = ac.createBufferSource();
    src.buffer = buffer;
    src.connect(masterGain);

    const nowCtx = ac.currentTime;
    if (nowCtx > lastObservedCtxTime + 0.0005) {
      lastObservedCtxTime = nowCtx;
      ctxClockAdvancing = true;
    }
    const startAt = Math.max(nowCtx + 0.008, nextPlayTime);
    const duration = sampleCount / SAMPLE_RATE;
    const endAt = startAt + duration;
    if (lastScheduledEndAt > 0) {
      const gapMs = Math.max(0, (startAt - lastScheduledEndAt) * 1000);
      if (gapMs > 1.0) {
        scheduledGapCount += 1;
        totalGapMs += gapMs;
        if (gapMs > maxGapMs) maxGapMs = gapMs;
      }
    }
    lastScheduledEndAt = endAt;
    nextPlayTime = endAt;
    if (src.playbackRate && src.playbackRate.value !== 1) {
      unityRate = false;
    }

    const nowPerf = performance.now();
    if (!firstAudioScheduledMs) {
      firstAudioScheduledMs = nowPerf;
      if (kindCode === 2 || kindCode === KIND_LIVE) {
        const prebufMs = firstFrameArrivalMs ? Math.max(0, nowPerf - firstFrameArrivalMs) : 0;
        const schedAheadMs = Math.max(0, (startAt - nowCtx) * 1000);
        const totalClientMs = prebufMs + schedAheadMs;
        lastPrebufferWaitMs = prebufMs;
        lastClientPlaybackDelayMs = totalClientMs;
        onFirstAudioScheduled?.(generation, {
          clientPlaybackDelayMs: Number(totalClientMs.toFixed(1)),
          prebufferWaitMs: Number(prebufMs.toFixed(1)),
          firstAudioScheduledMs: Number(nowPerf.toFixed(2)),
        });
      }
    }
    const wallStartMs = Math.max(nowPerf + 8, lastWallEndMs);
    const wallEndMs = wallStartMs + duration * 1000;
    lastWallEndMs = wallEndMs;
    const seg = {
      generation,
      seq,
      kindCode,
      startTime: startAt,
      endTime: endAt,
      wallStartMs,
      wallEndMs,
      samples,
    };
    scheduledSegments.push(seg);
    activeNodes.add(src);
    acceptedChunks++;

    if (!firstChunkQueuedMs) {
      firstChunkQueuedMs = nowPerf;
    }

    src.onended = () => {
      activeNodes.delete(src);
      try { src.disconnect(); } catch {}
      if (generation === activeGeneration && activeNodes.size === 0 && streamEndedForGen) {
        scheduledSegments = [];
        onPlaybackDrained?.(generation);
      }
    };

    try {
      src.start(startAt);
    } catch {
      activeNodes.delete(src);
    }

    return true;
  }

  function markPieceEnded(generation, pieceIndex, pieceCount) {
    if (generation !== activeGeneration) return;
    completedPieces = Math.max(completedPieces, Number(pieceIndex || 0));
    if (!nextPlayTime && pendingSamples > 0) {
      const bufferedSec = pendingSamples / SAMPLE_RATE;
      const countNum = Number(pieceCount);
      // Only flush unconditionally when this is explicitly a single-piece complete stream (countNum === 1).
      // For multi-piece or streaming replies (countNum === 0 or > 1), guard with the safe prebuffer
      // watermark so piece 1 does not flush early and underrun while piece 2 is still in Breeze TTFT.
      const safeWatermark = computeTargetPrebuffer();
      if (countNum === 1 || bufferedSec >= safeWatermark) {
        bufferedSecAtStart = bufferedSec;
        flushPending();
      }
    }
  }

  function markStreamEnded(generation) {
    if (generation !== activeGeneration) return;
    streamEndedForGen = true;
    if (!nextPlayTime && pendingSamples > 0) {
      bufferedSecAtStart = pendingSamples / SAMPLE_RATE;
    }
    flushPending();
    if (activeNodes.size === 0) {
      scheduledSegments = [];
      onPlaybackDrained?.(generation);
      return;
    }
    // Safety fallback if headless audio sink never fires AudioBufferSourceNode.onended
    if (!ctxClockAdvancing && lastWallEndMs > 0) {
      const waitMs = Math.max(30, lastWallEndMs - performance.now() + 60);
      if (drainFallbackTimer) clearTimeout(drainFallbackTimer);
      drainFallbackTimer = setTimeout(() => {
        drainFallbackTimer = null;
        if (generation === activeGeneration && streamEndedForGen && !ctxClockAdvancing) {
          scheduledSegments = [];
          activeNodes.clear();
          onPlaybackDrained?.(generation);
        }
      }, waitMs);
    }
  }

  /**
   * Sample real playback metrics synchronized to the exact playing audio buffer.
   * Returns strictly zero during waits, silent segments, or after stop().
   */
  function samplePlaybackMetrics() {
    if (!ctx || scheduledSegments.length === 0) {
      return { active: false, rms: 0, level: 0, db: -96, low: 0, mid: 0, high: 0, pitch_hz: 0, pitch_norm: 0, voiced: 0 };
    }

    const nowPerf = performance.now();
    const nowCtx = ctx.currentTime;
    if (nowCtx > lastObservedCtxTime + 0.0005) {
      lastObservedCtxTime = nowCtx;
      ctxClockAdvancing = true;
    }
    const useHwClock = ctx.state === 'running' && ctxClockAdvancing;

    // Prune completed segments
    while (scheduledSegments.length > 0) {
      const head = scheduledSegments[0];
      const expired = useHwClock ? (nowCtx > head.endTime + 0.05) : (nowPerf > head.wallEndMs + 50);
      if (expired) {
        scheduledSegments.shift();
      } else {
        break;
      }
    }

    if (scheduledSegments.length === 0) {
      return { active: false, rms: 0, level: 0, db: -96, low: 0, mid: 0, high: 0, pitch_hz: 0, pitch_norm: 0, voiced: 0 };
    }

    // Find segment actively playing at current playback time
    let currentSeg = null;
    let offsetSamples = 0;
    for (const seg of scheduledSegments) {
      if (useHwClock) {
        if (nowCtx >= seg.startTime && nowCtx <= seg.endTime) {
          currentSeg = seg;
          offsetSamples = Math.floor((nowCtx - seg.startTime) * SAMPLE_RATE);
          break;
        }
      } else {
        if (nowPerf >= seg.wallStartMs && nowPerf <= seg.wallEndMs) {
          currentSeg = seg;
          offsetSamples = Math.floor(((nowPerf - seg.wallStartMs) / 1000) * SAMPLE_RATE);
          break;
        }
      }
    }

    // In inter-segment silence gap or before startAt -> strictly quiet baseline (0)
    if (!currentSeg) {
      return { active: false, rms: 0, level: 0, db: -96, low: 0, mid: 0, high: 0, pitch_hz: 0, pitch_norm: 0, voiced: 0 };
    }

    // Analyze exact real PCM slice being output right now
    const winLen = 512;
    const startIdx = Math.max(0, Math.min(currentSeg.samples.length - 1, offsetSamples));
    const endIdx = Math.min(currentSeg.samples.length, startIdx + winLen);
    const slice = currentSeg.samples.subarray(startIdx, endIdx);
    const sliceMetrics = analyzeFloatSlice(slice, SAMPLE_RATE);

    // If the playing PCM slice itself is silent, never fabricate energy
    if (!sliceMetrics.active) {
      return sliceMetrics;
    }

    // Prefer real AnalyserNode time/frequency output when hardware/WebAudio sink is active
    if (useHwClock && analyser && tdBuf && fdBuf) {
      analyser.getFloatTimeDomainData(tdBuf);
      let sum = 0;
      for (let i = 0; i < tdBuf.length; i++) sum += tdBuf[i] * tdBuf[i];
      const analyserRms = Math.sqrt(sum / tdBuf.length);
      if (analyserRms >= 1e-4) {
        analyser.getByteFrequencyData(fdBuf);
        const binHz = SAMPLE_RATE / analyser.fftSize;
        const avgBand = (lo, hi) => {
          const i0 = Math.max(0, Math.floor(lo / binHz));
          const i1 = Math.min(fdBuf.length - 1, Math.ceil(hi / binHz));
          if (i1 < i0) return 0;
          let acc = 0;
          for (let i = i0; i <= i1; i++) acc += fdBuf[i];
          return Math.min(1, (acc / ((i1 - i0 + 1) * 255)) * 1.35);
        };
        if (!firstPlaybackCallbackMs) {
          firstPlaybackCallbackMs = nowPerf;
          onPlaybackStart?.(activeGeneration, nowPerf);
        }
        return {
          active: true,
          rms: Number(analyserRms.toFixed(5)),
          level: Number(Math.min(1, analyserRms * 3.4).toFixed(4)),
          db: Number(Math.max(-96, 20 * Math.log10(Math.max(analyserRms, 1e-6))).toFixed(1)),
          low: Number(avgBand(70, 320).toFixed(4)),
          mid: Number(avgBand(320, 2200).toFixed(4)),
          high: Number(avgBand(2200, 8000).toFixed(4)),
          pitch_hz: sliceMetrics.pitch_hz,
          pitch_norm: sliceMetrics.pitch_norm,
          voiced: sliceMetrics.voiced,
        };
      }
    }

    if (!firstPlaybackCallbackMs) {
      firstPlaybackCallbackMs = nowPerf;
      onPlaybackStart?.(activeGeneration, nowPerf);
    }
    return sliceMetrics;
  }

  return {
    unlock,
    setActiveGeneration,
    stop,
    stopFiller,
    enqueuePcmFrame,
    markPieceEnded,
    markStreamEnded,
    // UI transition only: observe the actual audio clock, even if the first PCM is silent.
    hasStartedPlayback: () => Boolean(ctx?.state === 'running' &&
      scheduledSegments.length && ctx.currentTime >= scheduledSegments[0].startTime),
    samplePlaybackMetrics,
    getStats: () => ({
      activeGeneration,
      acceptedChunks,
      liveChunksAccepted,
      droppedStaleChunks,
      droppedReceiptChunks,
      activeNodeCount: activeNodes.size,
      pendingSamples,
      prebufferSeconds: Number(prebufferSeconds.toFixed(3)),
      targetPrebufferSec: Number(lastTargetPrebufferSec.toFixed(3)),
      lastArrivalRatio: Number(smoothedArrivalRatio.toFixed(3)),
      rateReliable,
      bufferedSecAtStart: Number(bufferedSecAtStart.toFixed(3)),
      underrunCount,
      isPipelinedStream,
      completedPieces,
      scheduledGapCount,
      totalGapMs: Number(totalGapMs.toFixed(2)),
      maxGapMs: Number(maxGapMs.toFixed(2)),
      unityRate,
      scheduledSegmentCount: scheduledSegments.length,
      firstChunkQueuedMs: Number(firstChunkQueuedMs.toFixed(2)),
      firstAudioScheduledMs: Number(firstAudioScheduledMs.toFixed(2)),
      firstPlaybackCallbackMs: Number(firstPlaybackCallbackMs.toFixed(2)),
      lastClientPlaybackDelayMs: Number(lastClientPlaybackDelayMs.toFixed(1)),
      lastPrebufferWaitMs: Number(lastPrebufferWaitMs.toFixed(1)),
      lastStopMs: Number(lastStopMs.toFixed(2)),
      audioContextState: ctx ? ctx.state : 'uninitialized',
      fillerActive,
      fillerActiveNodeCount: fillerNodes.size,
      fillerPlayedCount,
      fillerStoppedCount,
      fillerChunksAccepted,
      fillerLastStopReason,
      fillerLastStopMs: Number(fillerLastStopMs.toFixed(2)),
      fillerFirstScheduledMs: Number(fillerFirstScheduledMs.toFixed(2)),
    }),
  };
}

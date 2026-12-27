/**
 * parasite v21 · Cinema-Grade 3-Mode Core Stage Engine (60fps, Zero Per-Frame GC)
 *
 * Modes (persisted in localStorage under 'parasite_orb_mode_v2'; default: 'face'):
 *  1. 'face'     : Compact Sculptural Soft-White Round Avatar with Dual Crisp Black Vertical Bar Eyes (| |)
 *                  + Exclusive Disconnected Counter-Rotating Dark Dizzy Spiral Eyes & 3 Glowing Orbiting Crown Stars
 *  2. 'particle' : Pure Restrained 1024-Particle (320 inner + 704 outer) 3D Fibonacci Cloud
 *  3. 'ring'     : Authentic Japlos Ring with 72-Channel Organic Multi-Band Radial Audio Spectrum
 *
 * Strict invariants preserved for real audio + automated regression suites:
 *  - ZERO fabricated audio waves on silent/non-reactive states (idle, transcribing, waiting, stopped, error).
 *  - `snapZero()` immediately zeroes live audio energy & radial spectrum (<16ms).
 *  - `triggerInterrupt()` plays crisp 1.15s recoil micro-reaction across all 3 modes.
 *  - `reducedMotion` freezes vortex motion completely so canvas bitmap stays bit-identical across frames.
 *  - Automatically pauses requestAnimationFrame when `document.visibilityState === 'hidden'`.
 */

const MOTION_STORAGE_KEY = 'orca-voice-motion-intensity';
const ORB_MODE_STORAGE_KEY = 'parasite_orb_mode_v2';

const PARTICLE_COUNT = 1024;
const INNER_COUNT = 320;
const SPOKE_COUNT = 72;
const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));
const WAIT_RADIUS = 0.95;

const clamp = (v, lo, hi) => (v < lo ? lo : v > hi ? hi : v);
const lerp = (a, b, t) => a + (b - a) * t;
const isSilentVortex = (st) => st === 'transcribing' || st === 'waiting';

const MOTION_PROFILES = {
  normal: {
    curveExp: 0.85,
    dispGain: 0.38,
    midGain: 0.18,
    lowScaleGain: 0.16,
    levelScaleGain: 0.10,
    haloGain: 0.22,
  },
  strong: {
    curveExp: 0.62,
    dispGain: 0.76,
    midGain: 0.36,
    lowScaleGain: 0.26,
    levelScaleGain: 0.26,
    haloGain: 0.38,
  },
};

export const SPHERE_STATES = {
  idle: {
    baseAmp: 0.004,
    outerScale: 0.95,
    innerScale: 0.98,
    audioReactive: false,
    rgb: [142, 164, 194],
    cDark: [68, 92, 128],
    cBright: [194, 218, 246],
    halo: [130, 160, 206, 0.17],
  },
  recording: {
    baseAmp: 0.012,
    outerScale: 1.03,
    innerScale: 0.98,
    audioReactive: true,
    rgb: [56, 217, 192],
    cDark: [26, 142, 136],
    cBright: [168, 255, 242],
    halo: [56, 217, 192, 0.25],
  },
  transcribing: {
    baseAmp: 0,
    outerScale: WAIT_RADIUS,
    innerScale: 0.98,
    audioReactive: false,
    rgb: [96, 158, 255],
    cDark: [58, 108, 214],
    cBright: [176, 232, 255],
    halo: [96, 158, 255, 0.23],
  },
  waiting: {
    baseAmp: 0,
    outerScale: WAIT_RADIUS,
    innerScale: 0.98,
    audioReactive: false,
    rgb: [96, 158, 255],
    cDark: [58, 108, 214],
    cBright: [176, 232, 255],
    halo: [96, 158, 255, 0.24],
  },
  speaking: {
    baseAmp: 0.010,
    outerScale: 1.03,
    innerScale: 0.99,
    audioReactive: true,
    rgb: [167, 139, 250],
    cDark: [112, 86, 214],
    cBright: [236, 228, 255],
    halo: [167, 139, 250, 0.27],
  },
  stopped: {
    baseAmp: 0.002,
    outerScale: 0.92,
    innerScale: 0.96,
    audioReactive: false,
    rgb: [116, 128, 148],
    cDark: [66, 76, 94],
    cBright: [162, 174, 196],
    halo: [110, 124, 148, 0.12],
  },
  error: {
    baseAmp: 0.006,
    outerScale: 0.93,
    innerScale: 0.96,
    audioReactive: false,
    rgb: [226, 168, 86],
    cDark: [150, 98, 38],
    cBright: [252, 216, 144],
    halo: [220, 162, 78, 0.17],
  },
};

export const SPHERE_STATES_LIGHT = {
  idle: {
    rgb: [51, 65, 85],
    cDark: [15, 21, 33],
    cBright: [68, 82, 106],
    halo: [30, 41, 59, 0.10],
  },
  recording: {
    rgb: [13, 148, 136],
    cDark: [10, 74, 70],
    cBright: [18, 152, 138],
    halo: [13, 148, 136, 0.16],
  },
  transcribing: {
    rgb: [37, 99, 235],
    cDark: [20, 50, 118],
    cBright: [46, 108, 228],
    halo: [37, 99, 235, 0.14],
  },
  waiting: {
    rgb: [37, 99, 235],
    cDark: [20, 50, 118],
    cBright: [46, 108, 228],
    halo: [37, 99, 235, 0.15],
  },
  speaking: {
    rgb: [124, 58, 237],
    cDark: [62, 34, 128],
    cBright: [124, 68, 232],
    halo: [124, 58, 237, 0.16],
  },
  stopped: {
    rgb: [75, 85, 99],
    cDark: [38, 45, 58],
    cBright: [92, 102, 120],
    halo: [55, 65, 81, 0.08],
  },
  error: {
    rgb: [180, 83, 9],
    cDark: [116, 56, 12],
    cBright: [192, 108, 24],
    halo: [180, 83, 9, 0.12],
  },
};

function makeFibPoints(count, radius) {
  const arr = new Array(count);
  for (let i = 0; i < count; i++) {
    const y = 1 - (i / Math.max(1, count - 1)) * 2;
    const r = Math.sqrt(Math.max(0, 1 - y * y));
    const theta = GOLDEN_ANGLE * i;
    arr[i] = { x: Math.cos(theta) * r * radius, y: y * radius, z: Math.sin(theta) * r * radius };
  }
  return arr;
}

function sineNoise3(x, y, z, t) {
  return (
    Math.sin(x * 2.4 + t * 1.15) * Math.cos(y * 2.0 + t * 0.85) * 0.40 +
    Math.sin(y * 3.1 + t * 1.45) * Math.cos(z * 2.6 + t * 0.65) * 0.32 +
    Math.sin(z * 1.8 + t * 0.95) * Math.cos(x * 3.2 + t * 1.25) * 0.28
  );
}

function stepSpring(val, vel, target, stiffness, damping, dt) {
  const acc = (target - val) * stiffness - vel * damping;
  const nv = vel + acc * dt;
  return [val + nv * dt, nv];
}

export function createDualLayerSphere(canvas, { getAudioMetrics, onModeChange } = {}) {
  const ctx = canvas.getContext('2d', { alpha: true });

  // Pre-allocate 1024 particles (320 inner + 704 outer) once — zero per-frame GC
  const fibInner = makeFibPoints(INNER_COUNT, 0.70);
  const fibOuter = makeFibPoints(PARTICLE_COUNT - INNER_COUNT, 1.0);
  const particles = new Array(PARTICLE_COUNT);
  const sortOrder = new Int32Array(PARTICLE_COUNT);
  for (let i = 0; i < PARTICLE_COUNT; i++) {
    sortOrder[i] = i;
    const isInner = i < INNER_COUNT;
    const base = isInner ? fibInner[i] : fibOuter[i - INNER_COUNT];
    const h1 = (Math.sin(i * 12.9898 + 0.17) * 43758.5453) % 1;
    const h2 = (Math.sin(i * 78.233 + 1.31) * 19341.127) % 1;
    const h3 = (Math.sin(i * 39.425 + 2.71) * 28411.733) % 1;
    particles[i] = {
      isInner,
      x: base.x, y: base.y, z: base.z,
      vx: 0, vy: 0, vz: 0,
      tx: base.x, ty: base.y, tz: base.z,
      r: 142, g: 164, b: 194,
      tr: 142, tg: 164, tb: 194,
      alpha: 0.65, tAlpha: 0.65,
      size: 1.3, tSize: 1.3,
      glow: 0, tGlow: 0,
      baseX: base.x, baseY: base.y, baseZ: base.z,
      h1: h1 < 0 ? h1 + 1 : h1,
      h2: h2 < 0 ? h2 + 1 : h2,
      h3: h3 < 0 ? h3 + 1 : h3,
      sx: 0, sy: 0, pz: 0, pScale: 1,
    };
  }

  // 72-Channel Organic Multi-Band Radial Audio Spectrum Engine
  const radialSpec = {
    vals: new Float32Array(SPOKE_COUNT),
    seedA: new Float32Array(SPOKE_COUNT),
    seedB: new Float32Array(SPOKE_COUNT),
    freqA: new Float32Array(SPOKE_COUNT),
    freqB: new Float32Array(SPOKE_COUNT),
    bandW: new Float32Array(SPOKE_COUNT),
    init() {
      for (let s = 0; s < SPOKE_COUNT; s++) {
        const h1 = Math.sin(s * 12.9898 + 0.37) * 43758.5453;
        const f1 = h1 - Math.floor(h1);
        const h2 = Math.sin(s * 78.233 + 1.91) * 19341.127;
        const f2 = h2 - Math.floor(h2);
        const h3 = Math.sin(s * 37.719 + 4.13) * 28411.733;
        const f3 = h3 - Math.floor(h3);
        this.seedA[s] = f1 * Math.PI * 2;
        this.seedB[s] = f2 * Math.PI * 2;
        this.freqA[s] = 4.2 + f1 * 6.8;
        this.freqB[s] = 7.5 + f2 * 10.5;
        this.bandW[s] = f3;
      }
    },
    snapZero() {
      this.vals.fill(0);
    },
    step(dt, reactive, motionMul, isStrong, lvl, low, mid, high, simT) {
      const atk = Math.min(1, dt * 26);
      const rel = Math.min(1, dt * 11);
      const gain = isStrong ? 1.0 : 0.66;
      const activeAudio = reactive && lvl > 0.002;
      for (let s = 0; s < SPOKE_COUNT; s++) {
        let target = 0;
        if (activeAudio) {
          const bw = this.bandW[s];
          const band = bw < 0.34 ? low : bw < 0.68 ? mid : high;
          const w1 = 0.5 + 0.5 * Math.sin(simT * this.freqA[s] * motionMul + this.seedA[s] + s * 0.42);
          const w2 = 0.5 + 0.5 * Math.cos(simT * this.freqB[s] * motionMul - this.seedB[s] + s * 1.13);
          const peak = Math.pow(0.5 + 0.5 * Math.sin(simT * (this.freqA[s] * 0.65) * motionMul + s * 0.77 + this.seedB[s]), 3.2);
          const cluster = 0.45 + 0.55 * Math.sin((s / SPOKE_COUNT) * Math.PI * 6 + simT * 1.9 * motionMul + this.seedA[s] * 0.35);
          target = clamp((band * 0.58 + lvl * 0.42) * (0.28 + w1 * 0.44 + w2 * 0.24 + peak * 0.62) * (0.6 + cluster * 0.55) * gain, 0, 1.15);
        }
        const cur = this.vals[s];
        const next = cur + (target - cur) * (target > cur ? atk : rel);
        this.vals[s] = (!activeAudio && next < 0.002) ? 0 : next;
      }
    },
  };
  radialSpec.init();

  // State & persisted preferences
  let currentState = 'idle';
  let currentPhase = '';
  let currentTheme = document.documentElement.dataset.theme === 'light' ? 'light' : 'dark';
  let bgTaskActive = false;
  let desktopActActive = false;
  let lastThinkingQuestionVisible = false;
  let lastThinkingQuestionPos = null;
  let reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches || false;
  let motionIntensity = 'strong';
  let orbMode = 'face';
  try {
    const savedMotion = localStorage.getItem(MOTION_STORAGE_KEY);
    if (savedMotion === 'normal' || savedMotion === 'strong') motionIntensity = savedMotion;
    const savedOrb = localStorage.getItem(ORB_MODE_STORAGE_KEY);
    if (savedOrb === 'face' || savedOrb === 'particle' || savedOrb === 'ring') orbMode = savedOrb;
  } catch {}

  let W = 340;
  let H = 340;
  let dpr = 1;
  let cssMin = 340;
  let lastOrbDiameterPx = 0;
  let rafId = null;
  let renderPaused = false;
  let lastDrawTs = 0;
  let frameCount = 0;

  // Audio telemetry (strictly 0 when silent or non-reactive)
  let smoothLevel = 0;
  let smoothLow = 0;
  let smoothMid = 0;
  let smoothHigh = 0;
  let smoothPitch = 0;
  let smoothVoiced = 0;
  let lastOuterDisplacement = 0;
  let lastInnerDisplacement = 0;
  let lastNonZeroAudioMs = 0;
  let lastZeroedMs = 0;

  // Motion & interaction state
  let simTime = 0;
  let rotY = 0;
  let innerY = 0;
  let rotX = 0.16;
  let vortexClock = 0;
  let vortexMix = 0;
  let outerScale = SPHERE_STATES.idle.outerScale;
  let animAmp = SPHERE_STATES.idle.baseAmp;
  let ringOuterRot = 0;
  let interruptTimer = 0;
  let pokePulse = 0;
  let ptrTargetX = 0;
  let ptrTargetY = 0;
  let ptrX = 0;
  let ptrY = 0;

  const curCol = { r: 142, g: 164, b: 194, hr: 130, hg: 160, hb: 206, ha: 0.17 };

  const faceAnim = {
    scaleX: 1, vScaleX: 0,
    scaleY: 1, vScaleY: 0,
    tilt: 0, vTilt: 0,
    bobY: 0, vBobY: 0,
    eyeLookX: 0, eyeLookY: 0,
    gazeTargetX: 0, gazeTargetY: 0,
    gazeTimer: 1.6,
    eyeHeightL: 0.426, eyeHeightR: 0.426,
    eyeW: 0.143, eyeAlpha: 0.90,
    blinkTimer: 2.6,
    blinkAmt: 0,
    doubleBlink: false,
    prevState: 'idle',
  };

  // v35 Minimalist Glasses Layer & Spring Physics (Continuous Watch + On-Demand Quick Peek)
  const glassesAnim = {
    mode: 'off', // 'off' | 'watching' | 'peek'
    continuousWatch: false,
    quickPeekTimer: 0,
    quickPeekDuration: 1.3,
    wantVisible: false,
    alpha: 0,
    offsetY: -0.54, // normalized to R (0 = seated on vertical bar eyes, negative = above eyes)
    vOffsetY: 0,
    scale: 1.06,
    vScale: 0,
    tilt: 0,
    vTilt: 0,
    followX: 0,
    followY: 0,
    focusBlinkArmed: false,
    focusBlinkCount: 0,
    sheenClock: 0,
    sheenBurst: 0,
    quickPeekCount: 0,
  };

  function resize() {
    const rect = canvas.getBoundingClientRect();
    const cssW = Math.max(80, Math.round(rect.width || 340));
    const cssH = Math.max(80, Math.round(rect.height || 340));
    cssMin = Math.min(cssW, cssH);
    dpr = Math.max(1, Math.min(window.devicePixelRatio || 1, 2));
    const nw = Math.round(cssW * dpr);
    const nh = Math.round(cssH * dpr);
    if (canvas.width !== nw || canvas.height !== nh) {
      canvas.width = nw;
      canvas.height = nh;
    }
    W = cssW;
    H = cssH;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function getInterruptEnvelope() {
    if (interruptTimer <= 0) return { active: false, scale: 1, shakeX: 0, flash: 0 };
    const elapsed = 1.15 - interruptTimer;
    let scale = 1;
    let shakeX = 0;
    if (elapsed < 0.14) {
      const k = elapsed / 0.14;
      scale = lerp(1.0, 0.79, 1 - Math.pow(1 - k, 3));
      shakeX = Math.sin(elapsed * 95) * 0.05 * (1 - k * 0.35);
    } else if (elapsed < 0.72) {
      const hold = (elapsed - 0.14) / 0.58;
      scale = 0.79 + Math.sin(hold * Math.PI) * 0.025;
      shakeX = Math.sin(elapsed * 58) * 0.012 * (1 - hold);
    } else {
      const rec = (elapsed - 0.72) / 0.43;
      scale = lerp(0.79, 1.0, rec) + Math.sin(rec * Math.PI) * 0.055;
    }
    const flash = clamp(interruptTimer / 1.15, 0, 1);
    return { active: true, scale, shakeX, flash };
  }

  function setState(nextState, nextPhase = '') {
    if (!SPHERE_STATES[nextState]) return;
    if (isSilentVortex(nextState)) {
      outerScale = WAIT_RADIUS;
      vortexMix = 1;
    } else if (nextState !== 'speaking') {
      vortexMix = 0;
    }
    currentState = nextState;
    currentPhase = nextPhase || '';
    if (!SPHERE_STATES[nextState].audioReactive) {
      snapZero();
    }
  }

  function setPhase(nextPhase = '') {
    currentPhase = nextPhase || '';
  }

  function setBgTaskActive(active) {
    bgTaskActive = Boolean(active);
    if (!renderPaused) drawFrame(performance.now(), 0, true);
  }

  function setDesktopActActive(active) {
    desktopActActive = Boolean(active);
    if (!renderPaused) drawFrame(performance.now(), 0, true);
  }

  function snapZero() {
    smoothLevel = 0;
    smoothLow = 0;
    smoothMid = 0;
    smoothHigh = 0;
    smoothPitch = 0;
    smoothVoiced = 0;
    radialSpec.snapZero();
    const cfg = SPHERE_STATES[currentState] || SPHERE_STATES.idle;
    animAmp = cfg.baseAmp;
    lastOuterDisplacement = 0;
    lastInnerDisplacement = 0;
    lastZeroedMs = performance.now();
  }

  function triggerInterrupt() {
    snapZero();
    interruptTimer = reducedMotion ? 0 : 1.15;
    if (!renderPaused) drawFrame(performance.now(), 0.016, true);
  }

  function setOrbMode(mode) {
    if (mode !== 'particle' && mode !== 'ring' && mode !== 'face') return;
    orbMode = mode;
    document.documentElement.dataset.orbMode = mode;
    try {
      localStorage.setItem(ORB_MODE_STORAGE_KEY, mode);
    } catch {}
    if (typeof onModeChange === 'function') onModeChange(mode);
    if (!renderPaused) drawFrame(performance.now(), 0.016, true);
  }

  function setTheme(theme) {
    const next = theme === 'light' ? 'light' : 'dark';
    const changed = next !== currentTheme;
    currentTheme = next;
    if (changed) {
      const palette = next === 'light'
        ? (SPHERE_STATES_LIGHT[currentState] || SPHERE_STATES_LIGHT.idle)
        : (SPHERE_STATES[currentState] || SPHERE_STATES.idle);
      curCol.r = palette.rgb[0];
      curCol.g = palette.rgb[1];
      curCol.b = palette.rgb[2];
      curCol.hr = palette.halo[0];
      curCol.hg = palette.halo[1];
      curCol.hb = palette.halo[2];
      curCol.ha = palette.halo[3];
      for (let i = 0; i < PARTICLE_COUNT; i++) {
        const p = particles[i];
        p.r = palette.cDark[0];
        p.g = palette.cDark[1];
        p.b = palette.cDark[2];
      }
    }
    if (!renderPaused) drawFrame(performance.now(), 0.016, true);
  }

  function setReducedMotion(enabled) {
    reducedMotion = Boolean(enabled);
    if (reducedMotion) {
      interruptTimer = 0;
      pokePulse = 0;
    }
    if (!renderPaused) {
      drawFrame(performance.now(), 0, true);
    }
  }

  function setMotionIntensity(mode) {
    if (mode !== 'normal' && mode !== 'strong') return;
    motionIntensity = mode;
    try {
      localStorage.setItem(MOTION_STORAGE_KEY, mode);
    } catch {}
    if (!renderPaused) {
      drawFrame(performance.now(), 0, true);
    }
  }

  function setPointer(nx, ny) {
    ptrTargetX = clamp(Number(nx) || 0, -1, 1);
    ptrTargetY = clamp(Number(ny) || 0, -1, 1);
  }

  function poke() {
    if (reducedMotion) return;
    pokePulse = 1.0;
    if (orbMode === 'face') faceAnim.blinkTimer = 0.01;
  }

  function setGlassesState(mode) {
    const raw = typeof mode === 'boolean' ? (mode ? 'watching' : 'off') : String(mode || 'off').trim().toLowerCase();
    if (raw === 'peek' || raw === 'quick_peek') {
      triggerQuickPeek(1300);
      return;
    }
    const nextWatch = raw === 'watching' || raw === 'on' || raw === 'continuous' || raw === 'true';
    const wasWatch = glassesAnim.continuousWatch;
    glassesAnim.continuousWatch = nextWatch;
    if (nextWatch) {
      glassesAnim.mode = 'watching';
      glassesAnim.quickPeekTimer = 0;
      if (!wasWatch && glassesAnim.alpha < 0.25) {
        glassesAnim.offsetY = -0.56;
        glassesAnim.vOffsetY = 0.68;
        glassesAnim.scale = 1.07;
        glassesAnim.vScale = 0;
        glassesAnim.tilt = -0.055;
        glassesAnim.vTilt = 0;
        glassesAnim.focusBlinkArmed = true;
      }
      if (!wasWatch) {
        glassesAnim.sheenBurst = 0.01;
      }
    } else {
      glassesAnim.quickPeekTimer = 0;
      glassesAnim.mode = 'off';
      glassesAnim.focusBlinkArmed = false;
    }
    if (!renderPaused) drawFrame(performance.now(), 0.016, true);
  }

  function triggerQuickPeek(durationMs = 1300) {
    const durSec = clamp((Number(durationMs) || 1300) / 1000, 0.55, 4.0);
    glassesAnim.quickPeekCount += 1;
    if (glassesAnim.continuousWatch) {
      // Already wearing glasses continuously: give a subtle focus-blink & glint acknowledgement
      glassesAnim.sheenBurst = 0.01;
      if (!reducedMotion) {
        glassesAnim.vOffsetY += 0.85;
        glassesAnim.focusBlinkCount += 1;
        faceAnim.blinkTimer = Math.min(faceAnim.blinkTimer, 0.008);
        faceAnim.doubleBlink = false;
      }
    } else {
      glassesAnim.quickPeekDuration = durSec;
      glassesAnim.quickPeekTimer = durSec;
      glassesAnim.mode = 'peek';
      if (glassesAnim.alpha < 0.25) {
        glassesAnim.offsetY = -0.54;
        glassesAnim.vOffsetY = 0.76;
        glassesAnim.scale = 1.07;
        glassesAnim.vScale = 0;
        glassesAnim.tilt = -0.045;
        glassesAnim.vTilt = 0;
        glassesAnim.focusBlinkArmed = true;
      }
      glassesAnim.sheenBurst = 0.01;
    }
    if (!renderPaused) drawFrame(performance.now(), 0.016, true);
  }

  function getGlassesState() {
    const gClamp = currentState === 'error' ? 0 : clamp(glassesAnim.alpha, 0, 1);
    return {
      mode: glassesAnim.continuousWatch ? 'watching' : (glassesAnim.quickPeekTimer > 0 ? 'peek' : 'off'),
      frameVariant: 'squircle',
      continuousWatch: glassesAnim.continuousWatch,
      wantVisible: glassesAnim.wantVisible,
      active: glassesAnim.alpha > 0.04,
      alpha: Number(glassesAnim.alpha.toFixed(4)),
      offsetY: Number(glassesAnim.offsetY.toFixed(4)),
      tilt: Number(glassesAnim.tilt.toFixed(4)),
      eyeHeightScale: Number((1 - gClamp * 0.42).toFixed(4)),
      eyeWidthScale: Number((1 - gClamp * 0.18).toFixed(4)),
      quickPeekRemainingMs: Math.round(glassesAnim.quickPeekTimer * 1000),
      quickPeekCount: glassesAnim.quickPeekCount,
      focusBlinkCount: glassesAnim.focusBlinkCount,
    };
  }

  function stepGlassesPhysics(dt, frozenStill, isErr, env) {
    const isDizzyError = isErr && !env.active;
    const peekLiftWindow = Math.min(0.30, glassesAnim.quickPeekDuration * 0.25);
    const peekVisible = !glassesAnim.continuousWatch && glassesAnim.quickPeekTimer > peekLiftWindow;
    const wantVisible = !isDizzyError && (glassesAnim.continuousWatch || peekVisible);
    glassesAnim.wantVisible = wantVisible;

    const breathY = (reducedMotion || frozenStill) ? 0 : Math.sin(simTime * 1.05) * 0.010;
    const tOffY = wantVisible ? breathY : (isDizzyError ? -0.22 : -0.50);
    const tScale = wantVisible ? 1.0 : (isDizzyError ? 0.96 : 1.05);
    const tTilt = wantVisible
      ? ((reducedMotion || frozenStill) ? 0 : (Math.sin(simTime * 0.55) * 0.010 + ptrX * 0.015))
      : (isDizzyError ? 0.19 : 0.032);
    const tAlpha = wantVisible ? 1.0 : 0.0;

    if (frozenStill || reducedMotion) {
      glassesAnim.offsetY = tOffY;
      glassesAnim.vOffsetY = 0;
      glassesAnim.scale = tScale;
      glassesAnim.vScale = 0;
      glassesAnim.tilt = tTilt;
      glassesAnim.vTilt = 0;
      glassesAnim.alpha = tAlpha;
      glassesAnim.followX = faceAnim.eyeLookX;
      glassesAnim.followY = faceAnim.eyeLookY;
      glassesAnim.focusBlinkArmed = false;
      return;
    }

    const stiffY = wantVisible ? 235 : 145;
    const dampY = wantVisible ? 14.2 : 18.5;
    [glassesAnim.offsetY, glassesAnim.vOffsetY] = stepSpring(glassesAnim.offsetY, glassesAnim.vOffsetY, tOffY, stiffY, dampY, dt);
    [glassesAnim.scale, glassesAnim.vScale] = stepSpring(glassesAnim.scale, glassesAnim.vScale, tScale, 190, 16.5, dt);
    [glassesAnim.tilt, glassesAnim.vTilt] = stepSpring(glassesAnim.tilt, glassesAnim.vTilt, tTilt, 150, 15.0, dt);

    const alphaRate = wantVisible ? 14.5 : (isDizzyError ? 13.5 : 10.5);
    glassesAnim.alpha = lerp(glassesAnim.alpha, tAlpha, Math.min(1, dt * alphaRate));
    if (!wantVisible && glassesAnim.alpha < 0.008) glassesAnim.alpha = 0;
    if (wantVisible && glassesAnim.alpha > 0.996) glassesAnim.alpha = 1;

    glassesAnim.followX = lerp(glassesAnim.followX, faceAnim.eyeLookX, Math.min(1, dt * 8.5));
    glassesAnim.followY = lerp(glassesAnim.followY, faceAnim.eyeLookY, Math.min(1, dt * 8.5));

    // Gentle focus-blink right as the glasses land onto the vertical bar eyes
    if (wantVisible && glassesAnim.focusBlinkArmed && glassesAnim.offsetY >= -0.045) {
      glassesAnim.focusBlinkArmed = false;
      glassesAnim.focusBlinkCount += 1;
      faceAnim.blinkTimer = 0.004;
      faceAnim.doubleBlink = false;
    }

    if (wantVisible) {
      glassesAnim.sheenClock = (glassesAnim.sheenClock + dt) % 4.2;
    }
    if (glassesAnim.sheenBurst > 0) {
      glassesAnim.sheenBurst += dt * 1.45;
      if (glassesAnim.sheenBurst >= 1) glassesAnim.sheenBurst = 0;
    }
  }

  function traceRoundedLens(x, y, w, h, r) {
    ctx.beginPath();
    if (typeof ctx.roundRect === 'function') {
      ctx.roundRect(x, y, w, h, r);
    } else {
      ctx.moveTo(x + r, y);
      ctx.arcTo(x + w, y, x + w, y + h, r);
      ctx.arcTo(x + w, y + h, x, y + h, r);
      ctx.arcTo(x, y + h, x, y, r);
      ctx.arcTo(x, y, x + w, y, r);
      ctx.closePath();
    }
  }

  function drawQuestionMark(x, y, scale, color, t, isMiniOrb, isLight, frozenStill) {
    // Crisp, friendly rounded geometric '?' (R2 design) legible at both main stage & 62px Mini Orb
    const effT = (frozenStill || reducedMotion) ? 0 : t;
    const bob = Math.sin(effT * 2.8) * (scale * 0.14);
    const sway = Math.sin(effT * 1.9) * 0.10;
    const pulse = 0.94 + 0.06 * Math.sin(effT * 3.2);

    ctx.save();
    ctx.translate(x, y + bob);

    if (isMiniOrb) {
      // Soft contrasting circular micro-bubble inside the combined Win32 HRGN so '?' stays razor-clear over any wallpaper
      const badgeR = Math.max(9.5, scale * 1.05);
      ctx.beginPath();
      ctx.arc(0, 0, badgeR, 0, Math.PI * 2);
      ctx.fillStyle = isLight ? 'rgba(20,23,31,0.92)' : 'rgba(244,246,250,0.95)';
      ctx.fill();
      ctx.strokeStyle = isLight ? 'rgba(255,255,255,0.28)' : 'rgba(15,23,42,0.18)';
      ctx.lineWidth = 1.0;
      ctx.stroke();
    }

    ctx.rotate(0.12 + sway);
    ctx.scale(pulse, pulse);

    const markColor = isMiniOrb ? (isLight ? '#f8fafc' : '#11141c') : color;
    ctx.strokeStyle = markColor;
    ctx.fillStyle = markColor;
    ctx.lineWidth = Math.max(isMiniOrb ? 2.0 : 2.4, scale * 0.24);
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    if (!isMiniOrb) {
      ctx.shadowColor = isLight ? 'rgba(255,255,255,0.45)' : 'rgba(0,0,0,0.45)';
      ctx.shadowBlur = Math.max(3, scale * 0.22);
    }

    // Top hook of '?'
    ctx.beginPath();
    ctx.arc(0, -scale * 0.30, scale * 0.32, Math.PI * 1.05, Math.PI * 0.35, false);
    ctx.quadraticCurveTo(scale * 0.02, scale * 0.04, 0, scale * 0.20);
    ctx.stroke();

    // Dot of '?'
    ctx.beginPath();
    ctx.arc(0, scale * 0.50, Math.max(1.3, scale * 0.135), 0, Math.PI * 2);
    ctx.fill();

    ctx.restore();
  }

  function drawMinimalistGlasses(R, isLight, isMiniOrb, env, frozenStill, gClamp) {
    if (glassesAnim.alpha <= 0.01) return;

    const jitX = env.active ? Math.sin(simTime * 76) * 1.2 * env.flash : 0;
    const jitY = env.active ? Math.cos(simTime * 68) * 0.85 * env.flash : 0;
    const gazeDamp = 1 - gClamp * 0.45;
    const gx = glassesAnim.followX * R * 0.80 * gazeDamp + jitX;
    const gy = -R * 0.03 + glassesAnim.followY * R * 0.72 * gazeDamp + glassesAnim.offsetY * R + jitY;

    // R2 Generous Squircle Frames: ample breathing room around shrunken centered vertical eyes
    const bridgeGap = R * 0.10;
    const lensW = R * 0.64;
    const lensH = R * 0.58;
    const lensR = R * 0.21;
    const leftX = -bridgeGap * 0.5 - lensW;
    const rightX = bridgeGap * 0.5;
    const topY = -lensH * 0.5;
    const strokeW = Math.max(1.75, R * 0.068);
    const frameStroke = isLight ? '#f5f7fb' : '#11141c';
    const glintColor = isLight ? 'rgba(255,255,255,0.55)' : 'rgba(255,255,255,0.85)';

    // Restrained 45-degree specular sheen sweep (burst on land/peek, smooth periodic glide during watch)
    let sweepT = -1;
    if (!frozenStill && !reducedMotion) {
      if (glassesAnim.sheenBurst > 0) {
        sweepT = glassesAnim.sheenBurst;
      } else if (glassesAnim.wantVisible && glassesAnim.sheenClock < 1.15) {
        sweepT = glassesAnim.sheenClock / 1.15;
      }
    }

    ctx.save();
    const alpha = clamp(glassesAnim.alpha, 0, 1);
    ctx.globalAlpha *= alpha;
    ctx.translate(gx, gy);
    ctx.rotate(glassesAnim.tilt);
    ctx.scale(glassesAnim.scale, glassesAnim.scale);

    // 1. Translucent lens tint + 45-degree diagonal specular reflections
    for (const lx of [leftX, rightX]) {
      ctx.save();
      traceRoundedLens(lx, topY, lensW, lensH, lensR);
      const tintGrad = ctx.createLinearGradient(lx, topY, lx + lensW, topY + lensH);
      if (isLight) {
        tintGrad.addColorStop(0, 'rgba(255,255,255,0.11)');
        tintGrad.addColorStop(0.55, 'rgba(225,236,255,0.065)');
        tintGrad.addColorStop(1, 'rgba(255,255,255,0.03)');
      } else {
        tintGrad.addColorStop(0, 'rgba(15,23,42,0.075)');
        tintGrad.addColorStop(0.55, 'rgba(48,74,116,0.048)');
        tintGrad.addColorStop(1, 'rgba(15,23,42,0.025)');
      }
      ctx.fillStyle = tintGrad;
      ctx.fill();

      // Clip specular highlights strictly inside each squircle lens
      ctx.clip();
      ctx.lineCap = 'round';

      // Subtle upper-left 45-degree reflection streak
      const sx0 = lx + lensW * 0.14;
      const sy0 = topY + lensH * 0.34;
      const sx1 = lx + lensW * 0.14 + lensH * 0.24;
      const sy1 = topY + lensH * 0.10;
      ctx.beginPath();
      ctx.moveTo(sx0, sy0);
      ctx.lineTo(sx1, sy1);
      ctx.strokeStyle = isLight ? 'rgba(255,255,255,0.28)' : 'rgba(255,255,255,0.58)';
      ctx.lineWidth = isMiniOrb ? 0.95 : Math.max(1.5, R * 0.018);
      ctx.stroke();

      // Dynamic 45-degree diagonal sheen band sweep (matching R2 geometry)
      if (sweepT >= 0 && sweepT <= 1) {
        const swFade = Math.sin(sweepT * Math.PI);
        const sweep = lerp(-0.45, 1.45, sweepT);
        const gx0 = lx + lensW * sweep;
        ctx.beginPath();
        ctx.moveTo(gx0, topY - 4);
        ctx.lineTo(gx0 + lensW * 0.22, topY - 4);
        ctx.lineTo(gx0 - lensW * 0.08, topY + lensH + 4);
        ctx.lineTo(gx0 - lensW * 0.30, topY + lensH + 4);
        ctx.closePath();
        ctx.fillStyle = glintColor;
        ctx.globalAlpha = alpha * 0.42 * swFade;
        ctx.fill();
      }
      ctx.restore();
    }

    // 2. Generous Squircle Frames + Curved Nose Bridge + Subtle Outer Temple Stubs
    ctx.save();
    ctx.strokeStyle = frameStroke;
    if (isLight) {
      ctx.shadowColor = 'rgba(255,255,255,0.20)';
      ctx.shadowBlur = isMiniOrb ? 1.4 : 2.8;
      ctx.shadowOffsetY = 0;
    } else {
      ctx.shadowColor = 'rgba(0,0,0,0.16)';
      ctx.shadowBlur = isMiniOrb ? 1.2 : 2.8;
      ctx.shadowOffsetY = isMiniOrb ? 0.4 : 1.0;
    }
    ctx.lineWidth = strokeW;
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';

    for (const lx of [leftX, rightX]) {
      traceRoundedLens(lx, topY, lensW, lensH, lensR);
      ctx.stroke();
    }

    // Curved nose bridge
    ctx.beginPath();
    ctx.moveTo(-bridgeGap * 0.5, -R * 0.03);
    ctx.quadraticCurveTo(0, -R * 0.11, bridgeGap * 0.5, -R * 0.03);
    ctx.lineWidth = strokeW * 0.92;
    ctx.stroke();

    // Outer temple stubs (cleanly inset inside orb face circle R)
    ctx.beginPath();
    ctx.moveTo(leftX, -R * 0.04);
    ctx.lineTo(leftX - R * 0.11, -R * 0.07);
    ctx.moveTo(rightX + lensW, -R * 0.04);
    ctx.lineTo(rightX + lensW + R * 0.11, -R * 0.07);
    ctx.lineWidth = strokeW * 0.85;
    ctx.stroke();
    ctx.restore();

    ctx.restore();
  }

  /* ----- MODE A: Pure Restrained 1024-Particle 3D Spherical Cloud ----- */
  function stepAndDrawParticles(dt, cx, cy, baseR, env, frozenStill) {
    const isLight = currentTheme === 'light';
    const meta = isLight
      ? (SPHERE_STATES_LIGHT[currentState] || SPHERE_STATES_LIGHT.idle)
      : (SPHERE_STATES[currentState] || SPHERE_STATES.idle);
    const lvl = smoothLevel;
    const low = smoothLow;
    const mid = smoothMid;
    const strong = motionIntensity === 'strong';
    const motionMul = reducedMotion ? 0.0 : 1.0;

    const isSleep = currentState === 'idle' || currentState === 'stopped';
    const isListen = currentState === 'recording';
    const isThink = isSilentVortex(currentState);
    const isSpeak = currentState === 'speaking';
    const isErr = currentState === 'error';
    const isDeepThinking = !isErr && !env.active && (isThink || desktopActActive || (bgTaskActive && isSleep));
    lastThinkingQuestionVisible = isDeepThinking;

    if (!frozenStill) {
      const spinSpd = env.active ? 0.05
        : isSleep ? 0.11
        : isListen ? 0.28 + lvl * 0.26
        : isThink ? 0.68
        : isSpeak ? 0.42 + lvl * 0.45
        : 0.06;
      rotY += dt * spinSpd * motionMul;
      if (!isThink) {
        innerY += dt * spinSpd * motionMul;
      }

      const targetRotX = isThink
        ? 0.34 + Math.sin(simTime * 0.65 * motionMul) * 0.08 + ptrY * 0.30
        : isSpeak
          ? 0.18 + (smoothPitch - 0.5) * 0.16 * smoothVoiced + ptrY * 0.28
          : isErr
            ? 0.08 + Math.sin(simTime * 0.3 * motionMul) * 0.04 + ptrY * 0.22
            : 0.16 + Math.sin(simTime * 0.32 * motionMul) * 0.05 + ptrY * 0.28;
      rotX += (targetRotX - rotX) * Math.min(1, dt * 4.2);
    }

    const viewY = rotY + (frozenStill ? 0 : ptrX * 0.50);
    const cY = Math.cos(viewY);
    const sY = Math.sin(viewY);
    const cX = Math.cos(rotX);
    const sX = Math.sin(rotX);
    const poke = (!frozenStill && pokePulse > 0) ? Math.sin(pokePulse * Math.PI) * 0.09 : 0;

    for (let i = 0; i < PARTICLE_COUNT; i++) {
      const p = particles[i];
      let bx = p.baseX;
      let by = p.baseY;
      let bz = p.baseZ;
      const az = Math.atan2(bz, bx);
      const specBin = ((Math.floor(((az + Math.PI) / (Math.PI * 2)) * SPOKE_COUNT) + (i % 5)) % SPOKE_COUNT + SPOKE_COUNT) % SPOKE_COUNT;
      const spE = radialSpec.vals[specBin];
      const latMask = Math.sqrt(Math.max(0.15, 1 - by * by));

      let scale = 1.0;
      let swirlAngle = 0;
      let energyHighlight = 0;
      let driftX = 0;
      let driftY = 0;
      let driftZ = 0;

      if (isListen) {
        const focus = 0.94 + low * 0.045;
        const noise = reducedMotion ? 0 : sineNoise3(bx, by, bz, simTime * 0.95) * (0.025 + lvl * 0.045);
        const rimPulse = (p.isInner ? 0.012 : 0.125) * spE * (strong ? 1.0 : 0.62);
        scale = focus + noise + rimPulse + poke;
        energyHighlight = clamp(spE * 0.65 + lvl * 0.38, 0, 1);
      } else if (isThink) {
        const breathe = reducedMotion ? WAIT_RADIUS : (WAIT_RADIUS + Math.sin(simTime * 2.2) * 0.015);
        const n = reducedMotion ? 0 : sineNoise3(bx, by, bz, simTime * 0.7) * 0.018;
        scale = p.isInner ? WAIT_RADIUS : (breathe + n + poke);
        swirlAngle = p.isInner ? 0 : (latMask * 0.62 + (reducedMotion ? 0 : Math.sin(simTime * 1.8 + by * 3.2) * 0.20));
        const sweep = Math.pow(0.5 + 0.5 * Math.cos(az + swirlAngle - (reducedMotion ? 0.7 : vortexClock * 2.4)), 2.4);
        energyHighlight = p.isInner ? 0 : sweep * (reducedMotion ? 0.45 : 0.85);
      } else if (isSpeak) {
        const harm = reducedMotion ? 0 : Math.sin(by * 4.5 - simTime * 5.2) * Math.cos(az * 2 + simTime * 2.1);
        const surge = 1.0 + low * 0.095 + harm * (0.025 + mid * 0.085) * latMask;
        const rimPulse = (p.isInner ? 0.015 : 0.15) * spE * (strong ? 1.0 : 0.62) * latMask;
        scale = clamp(surge + rimPulse + poke, 0.72, 1.34);
        energyHighlight = clamp(spE * 0.55 + lvl * 0.50 + Math.max(0, harm) * 0.25, 0, 1);
      } else if (isErr) {
        scale = 1.12 + p.h1 * 0.16;
        const driftAmt = reducedMotion ? 0 : 0.085;
        driftX = Math.sin(simTime * 0.42 + p.h1 * 6.28) * driftAmt;
        driftY = Math.cos(simTime * 0.36 + p.h2 * 6.28) * driftAmt;
        driftZ = Math.sin(simTime * 0.30 + p.h3 * 6.28) * driftAmt;
        energyHighlight = reducedMotion ? 0.12 : 0.25 * (0.5 + 0.5 * Math.sin(simTime * 1.3 + p.h1 * 12));
      } else {
        const breath = reducedMotion ? 0.97 : (0.97 + Math.sin(simTime * 0.95) * 0.032);
        const n = reducedMotion ? 0 : sineNoise3(bx, by, bz, simTime * 0.22) * 0.018;
        scale = breath + n + poke;
        energyHighlight = 0;
      }

      if (swirlAngle !== 0) {
        const cS = Math.cos(swirlAngle);
        const sS = Math.sin(swirlAngle);
        const sx = bx * cS + bz * sS;
        const sz = -bx * sS + bz * cS;
        bx = sx;
        bz = sz;
      }

      const disp = scale * env.scale;
      const x0 = bx * disp + driftX;
      const y0 = by * disp + driftY;
      const z0 = bz * disp + driftZ;

      const x1 = x0 * cY + z0 * sY;
      const z1 = -x0 * sY + z0 * cY;
      const tx = x1 + env.shakeX;
      const ty = y0 * cX - z1 * sX;
      const tz = y0 * sX + z1 * cX;

      const dN = clamp((tz + 1.25) / 2.5, 0, 1);
      const tone = isLight
        ? clamp((1 - dN) * 0.65 + energyHighlight * 0.45, 0, 1)
        : clamp(dN * 0.72 + energyHighlight * 0.42, 0, 1);
      let tr = lerp(meta.cDark[0], meta.cBright[0], tone);
      let tg = lerp(meta.cDark[1], meta.cBright[1], tone);
      let tb = lerp(meta.cDark[2], meta.cBright[2], tone);

      const stateDim = isErr ? (isLight ? 0.78 : 0.66) : currentState === 'stopped' ? 0.72 : isSleep ? 0.88 : 1.0;
      const tAlpha = isLight
        ? clamp(((p.isInner ? 0.28 + dN * 0.42 : 0.36 + dN * 0.58) + energyHighlight * 0.20) * stateDim, 0.14, 0.98)
        : clamp(((p.isInner ? 0.18 + dN * 0.38 : 0.26 + dN * 0.60) + energyHighlight * 0.22) * stateDim, 0.08, 0.98);
      const tSize = (p.isInner ? 0.82 : 1.02) + dN * 0.76 + energyHighlight * 0.54;
      const tGlow = isErr ? 0 : clamp((dN > 0.84 ? 0.22 : 0) + energyHighlight * 0.56, 0, 0.82);

      if (env.active) {
        tr = lerp(tr, isLight ? 220 : 255, (isLight ? 0.58 : 0.45) * env.flash);
        tg = lerp(tg, isLight ? 38 : 152, (isLight ? 0.58 : 0.45) * env.flash);
        tb = lerp(tb, isLight ? 38 : 152, (isLight ? 0.58 : 0.45) * env.flash);
      }

      p.tx = tx; p.ty = ty; p.tz = tz;
      p.tr = tr; p.tg = tg; p.tb = tb;
      p.tAlpha = tAlpha; p.tSize = tSize; p.tGlow = tGlow;
    }

    const fov = 4.4;
    if (frozenStill) {
      for (let i = 0; i < PARTICLE_COUNT; i++) {
        const p = particles[i];
        p.x = p.tx; p.y = p.ty; p.z = p.tz;
        p.vx = 0; p.vy = 0; p.vz = 0;
        p.r = p.tr; p.g = p.tg; p.b = p.tb;
        p.alpha = p.tAlpha; p.size = p.tSize; p.glow = p.tGlow;
        const persp = fov / (fov - p.z);
        p.sx = cx + p.x * baseR * persp;
        p.sy = cy - p.y * baseR * persp;
        p.pz = p.z;
        p.pScale = persp;
      }
    } else {
      const errDrift = isErr && !env.active;
      const stiff = env.active ? 160 : (errDrift ? 22 : 70);
      const dampRate = env.active ? 14.5 : (errDrift ? 4.8 : 9.6);
      const damp = Math.exp(-dampRate * dt);
      const cRate = Math.min(1, dt * 8.5);
      const sRate = Math.min(1, dt * 10.5);

      for (let i = 0; i < PARTICLE_COUNT; i++) {
        const p = particles[i];
        p.vx = (p.vx + (p.tx - p.x) * stiff * dt) * damp;
        p.vy = (p.vy + (p.ty - p.y) * stiff * dt) * damp;
        p.vz = (p.vz + (p.tz - p.z) * stiff * dt) * damp;
        p.x += p.vx * dt;
        p.y += p.vy * dt;
        p.z += p.vz * dt;

        p.r += (p.tr - p.r) * cRate;
        p.g += (p.tg - p.g) * cRate;
        p.b += (p.tb - p.b) * cRate;
        p.alpha += (p.tAlpha - p.alpha) * sRate;
        p.size += (p.tSize - p.size) * sRate;
        p.glow += (p.tGlow - p.glow) * sRate;

        const persp = fov / (fov - p.z);
        p.sx = cx + p.x * baseR * persp;
        p.sy = cy - p.y * baseR * persp;
        p.pz = p.z;
        p.pScale = persp;
      }
    }

    sortOrder.sort((a, b) => particles[a].pz - particles[b].pz);

    if (env.active) {
      const shockR = baseR * (0.95 + (1 - env.flash) * 0.40);
      ctx.beginPath();
      ctx.arc(cx, cy, shockR, 0, Math.PI * 2);
      ctx.strokeStyle = `rgba(244,114,114,${(env.flash * 0.48).toFixed(3)})`;
      ctx.lineWidth = 1.4;
      ctx.stroke();
    }

    ctx.save();
    ctx.globalCompositeOperation = isLight ? 'source-over' : 'lighter';
    for (let k = 0; k < PARTICLE_COUNT; k++) {
      const p = particles[sortOrder[k]];
      if (p.glow < 0.28) continue;
      const gr = p.size * p.pScale * (isLight ? 2.1 : 2.45);
      const ga = Math.min(isLight ? 0.16 : 0.22, p.glow * p.alpha * (isLight ? 0.16 : 0.22));
      ctx.beginPath();
      ctx.arc(p.sx, p.sy, gr, 0, Math.PI * 2);
      ctx.fillStyle = `rgba(${p.r | 0},${p.g | 0},${p.b | 0},${ga.toFixed(3)})`;
      ctx.fill();
    }
    ctx.restore();

    for (let k = 0; k < PARTICLE_COUNT; k++) {
      const p = particles[sortOrder[k]];
      const rad = Math.max(0.55, p.size * p.pScale);
      ctx.beginPath();
      ctx.arc(p.sx, p.sy, rad, 0, Math.PI * 2);
      ctx.fillStyle = `rgba(${p.r | 0},${p.g | 0},${p.b | 0},${clamp(p.alpha, 0.05, 1).toFixed(2)})`;
      ctx.fill();
    }
  }

  /* ----- MODE B: Authentic Japlos Ring + 72-Channel Organic Multi-Band Radial Audio Spectrum ----- */
  function drawJaplosRing(dt, cx, cy, baseR, env, frozenStill) {
    const isLight = currentTheme === 'light';
    const motionMul = reducedMotion ? 0.0 : 1.0;
    const lvl = smoothLevel;
    const strong = motionIntensity === 'strong';
    const isThink = isSilentVortex(currentState);
    const isActive = currentState === 'recording' || currentState === 'speaking';
    const isErr = currentState === 'error';

    if (!frozenStill) {
      const rotSpd = env.active ? 0.02 : isThink ? 0.32 : isActive ? 0.11 : isErr ? 0.02 : 0.055;
      ringOuterRot += dt * rotSpd * motionMul;
      if (isThink) rotY += dt * 0.42 * motionMul;
    }

    const breathe = reducedMotion ? 1 : (1 + Math.sin(simTime * 1.25) * 0.012);
    const voiceSwell = isActive ? 1 + lvl * (strong ? 0.048 : 0.028) : 1;
    const R = baseR * 1.14 * breathe * voiceSwell * env.scale;
    const ox = cx + env.shakeX * baseR + (frozenStill ? 0 : ptrX * 5);
    const oy = cy - 13 + (frozenStill ? 0 : ptrY * 4);

    ctx.save();
    ctx.globalCompositeOperation = isLight ? 'source-over' : 'lighter';
    const auraR = R * (1.28 + (isActive ? lvl * 0.14 : 0));
    const aura = ctx.createRadialGradient(ox, oy, R * 0.25, ox, oy, auraR);
    if (isLight) {
      if (env.active) {
        aura.addColorStop(0, `rgba(220,38,38,${(0.20 * env.flash).toFixed(3)})`);
        aura.addColorStop(0.55, `rgba(220,38,38,${(0.07 * env.flash).toFixed(3)})`);
      } else if (isErr) {
        aura.addColorStop(0, 'rgba(164,104,36,0.14)');
        aura.addColorStop(0.55, 'rgba(140,86,28,0.05)');
      } else {
        const aBoost = isActive ? 0.06 + lvl * 0.11 : isThink ? 0.07 : 0.03;
        aura.addColorStop(0, `rgba(168,110,42,${(0.14 + aBoost).toFixed(3)})`);
        aura.addColorStop(0.52, `rgba(138,88,32,${(0.06 + aBoost * 0.40).toFixed(3)})`);
      }
      aura.addColorStop(1, 'rgba(244,246,250,0)');
    } else {
      if (env.active) {
        aura.addColorStop(0, `rgba(244,128,128,${(0.28 * env.flash).toFixed(3)})`);
        aura.addColorStop(0.55, `rgba(244,114,114,${(0.10 * env.flash).toFixed(3)})`);
      } else if (isErr) {
        aura.addColorStop(0, 'rgba(218,158,76,0.16)');
        aura.addColorStop(0.55, 'rgba(186,124,52,0.06)');
      } else {
        const aBoost = isActive ? 0.08 + lvl * 0.14 : isThink ? 0.09 : 0.05;
        aura.addColorStop(0, `rgba(245,212,148,${(0.16 + aBoost).toFixed(3)})`);
        aura.addColorStop(0.52, `rgba(226,184,116,${(0.08 + aBoost * 0.45).toFixed(3)})`);
      }
      aura.addColorStop(1, 'rgba(8,10,16,0)');
    }
    ctx.fillStyle = aura;
    ctx.beginPath();
    ctx.arc(ox, oy, auraR, 0, Math.PI * 2);
    ctx.fill();
    ctx.restore();

    const moatGrad = ctx.createRadialGradient(ox, oy, R * 0.26, ox, oy, R * 0.56);
    if (isLight) {
      moatGrad.addColorStop(0, isErr ? 'rgba(82,66,48,0.92)' : 'rgba(72,54,34,0.95)');
      moatGrad.addColorStop(0.7, isErr ? 'rgba(64,50,36,0.90)' : 'rgba(52,39,24,0.94)');
      moatGrad.addColorStop(1, 'rgba(32,24,16,0.90)');
    } else {
      moatGrad.addColorStop(0, isErr ? 'rgba(74,60,44,0.92)' : 'rgba(104,88,68,0.94)');
      moatGrad.addColorStop(0.7, isErr ? 'rgba(62,49,36,0.90)' : 'rgba(88,73,54,0.92)');
      moatGrad.addColorStop(1, 'rgba(44,38,30,0.85)');
    }
    ctx.fillStyle = moatGrad;
    ctx.beginPath();
    ctx.arc(ox, oy, R * 0.555, 0, Math.PI * 2);
    ctx.fill();

    const discR = R * 0.285 * (1 + (isActive ? lvl * 0.032 : 0));
    const discGrad = ctx.createRadialGradient(ox - discR * 0.18, oy - discR * 0.18, discR * 0.05, ox, oy, discR);
    if (isLight) {
      if (isErr) {
        discGrad.addColorStop(0, 'rgba(110,98,84,0.94)');
        discGrad.addColorStop(1, 'rgba(78,68,56,0.96)');
      } else {
        discGrad.addColorStop(0, 'rgba(128,104,76,0.96)');
        discGrad.addColorStop(0.72, 'rgba(96,76,52,0.96)');
        discGrad.addColorStop(1, 'rgba(68,52,34,0.96)');
      }
    } else if (isErr) {
      discGrad.addColorStop(0, 'rgba(136,124,108,0.92)');
      discGrad.addColorStop(1, 'rgba(102,92,80,0.94)');
    } else {
      discGrad.addColorStop(0, 'rgba(168,158,144,0.96)');
      discGrad.addColorStop(0.75, 'rgba(146,136,122,0.96)');
      discGrad.addColorStop(1, 'rgba(128,118,104,0.96)');
    }
    ctx.fillStyle = discGrad;
    ctx.beginPath();
    ctx.arc(ox, oy, discR, 0, Math.PI * 2);
    ctx.fill();

    ctx.beginPath();
    ctx.arc(ox, oy, discR, 0, Math.PI * 2);
    ctx.strokeStyle = isLight ? 'rgba(222,182,118,0.34)' : 'rgba(245,228,196,0.16)';
    ctx.lineWidth = 1;
    ctx.stroke();

    const ringR = R * 0.482;
    const thickW = Math.max(5.5, R * 0.068);
    ctx.save();
    ctx.globalCompositeOperation = isLight ? 'source-over' : 'lighter';
    ctx.beginPath();
    ctx.arc(ox, oy, ringR, 0, Math.PI * 2);
    if (isLight) {
      ctx.strokeStyle = env.active
        ? `rgba(220,38,38,${(0.32 * env.flash).toFixed(2)})`
        : `rgba(164,108,36,${isErr ? 0.16 : (0.28 + (isActive ? lvl * 0.16 : 0)).toFixed(2)})`;
    } else {
      ctx.strokeStyle = env.active
        ? `rgba(244,124,124,${(0.45 * env.flash).toFixed(2)})`
        : `rgba(246,208,136,${isErr ? 0.18 : 0.34 + (isActive ? lvl * 0.18 : 0)})`;
    }
    ctx.lineWidth = thickW * 2.15;
    ctx.stroke();

    ctx.beginPath();
    ctx.arc(ox, oy, ringR, 0, Math.PI * 2);
    if (isLight) {
      ctx.strokeStyle = env.active
        ? `rgba(220,68,62,${(0.55 * env.flash).toFixed(2)})`
        : `rgba(148,94,26,${isErr ? 0.42 : 0.72})`;
    } else {
      ctx.strokeStyle = env.active
        ? `rgba(255,194,190,${(0.65 * env.flash).toFixed(2)})`
        : `rgba(255,232,182,${isErr ? 0.40 : 0.62})`;
    }
    ctx.lineWidth = thickW * 1.32;
    ctx.stroke();
    ctx.restore();

    ctx.beginPath();
    ctx.arc(ox, oy, ringR, 0, Math.PI * 2);
    if (isLight) {
      ctx.strokeStyle = env.active
        ? 'rgba(185,28,28,0.96)'
        : isErr
          ? 'rgba(116,84,48,0.88)'
          : 'rgba(62,40,16,0.96)';
    } else {
      ctx.strokeStyle = env.active
        ? 'rgba(255,235,232,0.96)'
        : isErr
          ? 'rgba(232,202,154,0.82)'
          : 'rgba(255,250,238,0.98)';
    }
    ctx.lineWidth = thickW;
    ctx.stroke();

    if (isLight && !env.active) {
      ctx.beginPath();
      ctx.arc(ox, oy, ringR, 0, Math.PI * 2);
      ctx.strokeStyle = isErr ? 'rgba(196,154,96,0.48)' : 'rgba(218,166,84,0.72)';
      ctx.lineWidth = Math.max(1.25, thickW * 0.24);
      ctx.stroke();
    }

    ctx.beginPath();
    ctx.arc(ox, oy, R * 0.568, 0, Math.PI * 2);
    ctx.strokeStyle = isLight
      ? (isErr ? 'rgba(128,88,40,0.26)' : 'rgba(118,78,28,0.44)')
      : (isErr ? 'rgba(226,184,116,0.16)' : 'rgba(250,234,200,0.34)');
    ctx.lineWidth = 1.05;
    ctx.stroke();

    const ringCount = 8;
    const rDotStart = R * 0.608;
    const rDotBaseEnd = R * 0.985;

    for (let s = 0; s < SPOKE_COUNT; s++) {
      const ang = (s / SPOKE_COUNT) * Math.PI * 2 + ringOuterRot;
      const cosA = Math.cos(ang);
      const sinA = Math.sin(ang);
      const spE = radialSpec.vals[s];
      const idleBreath = reducedMotion ? 0.5 : (0.5 + 0.5 * Math.sin(simTime * (1.2 + (s % 5) * 0.25) + radialSpec.seedA[s]));
      const activeReach = isActive && !env.active && lvl > 0.002 ? (3.3 + spE * 5.2) : 8.0;
      const spokeStretch = isActive && !env.active && lvl > 0.002 ? spE * (strong ? 13.5 : 8.0) : 0;

      for (let ringIdx = 0; ringIdx < ringCount; ringIdx++) {
        const rf = ringIdx / (ringCount - 1);
        const ringPos = ringIdx + 1;

        let alpha = lerp(0.90, 0.19, Math.pow(rf, 1.08));
        let dotR = lerp(1.70, 1.06, rf);
        let radialOff = 0;

        if (isActive && !env.active && lvl > 0.002) {
          const outWave = 0.5 + 0.5 * Math.sin(simTime * 8.4 * motionMul - ringIdx * 0.72 + radialSpec.seedA[s] * 0.4);
          const insidePeak = clamp((activeReach - ringPos + 1.2) / 1.8, 0, 1);
          radialOff = rf * spokeStretch + outWave * spE * 2.4 * rf;
          alpha = lerp(0.11, 0.96, insidePeak * (0.48 + 0.52 * spE * (0.65 + 0.35 * outWave))) * lerp(1.0, 0.72, rf * (1 - spE * 0.5));
          dotR = lerp(1.55, 0.92, rf) + insidePeak * spE * 0.62;
        } else if (isThink && !env.active) {
          const comet = Math.pow(0.5 + 0.5 * Math.cos(ang - (reducedMotion ? 0.7 : simTime * 2.5)), 2.8);
          const micro = reducedMotion ? 0.85 : (0.75 + 0.25 * Math.sin(simTime * 3.1 + radialSpec.seedB[s] - ringIdx * 0.5));
          alpha *= (0.52 + comet * 0.76) * micro;
          dotR *= 0.92 + comet * 0.25;
        } else if (isErr) {
          const flick = 0.28 + 0.52 * (0.5 + 0.5 * Math.sin(s * 1.9 + ringIdx * 2.3 + simTime * 1.5 * motionMul));
          alpha *= flick;
        } else {
          const wave = reducedMotion ? 0.5 : (0.5 + 0.5 * Math.sin(simTime * 1.45 - ringIdx * 0.5 + radialSpec.seedA[s] * 0.5));
          alpha *= 0.74 + 0.30 * (wave * 0.65 + idleBreath * 0.35);
          radialOff = rf * idleBreath * 1.4;
        }

        const rPos = lerp(rDotStart, rDotBaseEnd, rf) + radialOff;
        const dx = ox + cosA * rPos;
        const dy = oy + sinA * rPos;
        const finalAlpha = clamp(alpha, 0.06, 0.98);

        if (isActive && !env.active && spE > 0.58 && ringIdx >= 5 && ringPos <= activeReach + 0.6) {
          const tickLen = 1.6 + spE * 3.8 * rf;
          ctx.beginPath();
          ctx.moveTo(dx - cosA * tickLen * 0.35, dy - sinA * tickLen * 0.35);
          ctx.lineTo(dx + cosA * tickLen, dy + sinA * tickLen);
          const cr = Math.round(lerp(isLight ? 136 : 255, curCol.r, 0.28));
          const cg = Math.round(lerp(isLight ? 82 : 252, curCol.g, 0.28));
          const cb = Math.round(lerp(isLight ? 24 : 244, curCol.b, 0.28));
          ctx.strokeStyle = `rgba(${cr},${cg},${cb},${finalAlpha.toFixed(2)})`;
          ctx.lineWidth = Math.max(1.3, dotR * 1.15);
          ctx.lineCap = 'round';
          ctx.stroke();
        } else {
          ctx.beginPath();
          ctx.arc(dx, dy, dotR, 0, Math.PI * 2);
          if (env.active) {
            ctx.fillStyle = isLight
              ? `rgba(185,28,28,${(finalAlpha * 0.92).toFixed(2)})`
              : `rgba(255,200,196,${(finalAlpha * 0.9).toFixed(2)})`;
          } else if (isErr) {
            ctx.fillStyle = isLight
              ? `rgba(140,86,28,${(finalAlpha * 0.84).toFixed(2)})`
              : `rgba(242,204,136,${(finalAlpha * 0.78).toFixed(2)})`;
          } else if (isActive && spE > 0.52) {
            const cr = Math.round(lerp(isLight ? 148 : 255, curCol.r, 0.24));
            const cg = Math.round(lerp(isLight ? 92 : 252, curCol.g, 0.24));
            const cb = Math.round(lerp(isLight ? 26 : 244, curCol.b, 0.24));
            ctx.fillStyle = `rgba(${cr},${cg},${cb},${finalAlpha.toFixed(2)})`;
          } else if (isLight) {
            const brR = Math.round(lerp(56, 134, rf * 0.65));
            const brG = Math.round(lerp(38, 86, rf * 0.65));
            const brB = Math.round(lerp(18, 34, rf * 0.65));
            ctx.fillStyle = `rgba(${brR},${brG},${brB},${finalAlpha.toFixed(2)})`;
          } else {
            ctx.fillStyle = `rgba(255,252,244,${finalAlpha.toFixed(2)})`;
          }
          ctx.fill();
        }
      }
    }

    if (env.active) {
      ctx.beginPath();
      ctx.arc(ox, oy, R * (1.03 + (1 - env.flash) * 0.22), 0, Math.PI * 2);
      ctx.strokeStyle = `rgba(244,114,114,${(env.flash * 0.56).toFixed(3)})`;
      ctx.lineWidth = 1.6;
      ctx.stroke();
    }
  }

  /* ----- MODE C: High-Contrast Round Avatar (Dark: White Face + Black Eyes | Light: Pure-Black Face + White Eyes) ----- */
  function drawRoundFace(dt, cx, cy, baseR, env, frozenStill, { isMiniOrb = false } = {}) {
    const isLight = currentTheme === 'light';
    const motionMul = reducedMotion ? 0.0 : 1.0;
    const lvl = smoothLevel;
    const strong = motionIntensity === 'strong';
    const isSleep = currentState === 'idle' || currentState === 'stopped';
    const isListen = currentState === 'recording';
    const isThink = isSilentVortex(currentState);
    const isSpeak = currentState === 'speaking';
    const isErr = currentState === 'error';
    const isDeepThinking = !isErr && !env.active && (isThink || desktopActActive || (bgTaskActive && isSleep));
    lastThinkingQuestionVisible = isDeepThinking;

    if (!frozenStill && isThink) {
      rotY += dt * 0.42 * motionMul;
    }

    if (faceAnim.prevState !== currentState) {
      faceAnim.prevState = currentState;
      if (!reducedMotion) {
        faceAnim.vScaleX += 1.4;
        faceAnim.vScaleY -= 1.2;
        faceAnim.vBobY -= 26;
        faceAnim.gazeTimer = 0.12;
      }
    }

    if (!frozenStill && !reducedMotion) {
      faceAnim.blinkTimer -= dt;
      if (faceAnim.blinkTimer <= 0) {
        const dur = isSleep ? 0.24 : 0.145;
        const el = -faceAnim.blinkTimer;
        if (el < dur) {
          faceAnim.blinkAmt = Math.sin((el / dur) * Math.PI);
        } else {
          faceAnim.blinkAmt = 0;
          if (faceAnim.doubleBlink) {
            faceAnim.doubleBlink = false;
            faceAnim.blinkTimer = 2.6 + (Math.sin(simTime * 2.3) * 0.5 + 0.5) * 2.8;
          } else if (!isSleep && !isErr && Math.sin(simTime * 3.7) > 0.65) {
            faceAnim.doubleBlink = true;
            faceAnim.blinkTimer = 0.12;
          } else {
            faceAnim.blinkTimer = (isSleep ? 3.8 : 2.3) + (Math.sin(simTime * 1.7) * 0.5 + 0.5) * (isSleep ? 3.2 : 2.6);
          }
        }
      }

      faceAnim.gazeTimer -= dt;
      if (faceAnim.gazeTimer <= 0) {
        const hA = Math.sin(simTime * 12.7 + 0.9);
        const hB = Math.cos(simTime * 8.3 + 2.1);
        if (isSleep) {
          faceAnim.gazeTargetX = Math.abs(hA) > 0.45 ? hA * 0.14 : 0;
          faceAnim.gazeTargetY = hB * 0.04;
          faceAnim.gazeTimer = 2.6 + (hA * 0.5 + 0.5) * 2.8;
        } else if (isListen) {
          faceAnim.gazeTargetX = hA * 0.11;
          faceAnim.gazeTargetY = hB * 0.05 - 0.02;
          faceAnim.gazeTimer = 1.4 + (hA * 0.5 + 0.5) * 1.6;
        } else if (isThink) {
          faceAnim.gazeTargetX = hA > -0.2 ? (0.14 + Math.abs(hB) * 0.09) : -(0.13 + Math.abs(hB) * 0.08);
          faceAnim.gazeTargetY = -0.17 + hB * 0.045;
          faceAnim.gazeTimer = 1.15 + (hB * 0.5 + 0.5) * 1.25;
        } else if (isSpeak) {
          faceAnim.gazeTargetX = hA * 0.09;
          faceAnim.gazeTargetY = hB * 0.04 - 0.02;
          faceAnim.gazeTimer = 1.5 + (hA * 0.5 + 0.5) * 1.4;
        } else {
          faceAnim.gazeTargetX = 0;
          faceAnim.gazeTargetY = 0.04;
          faceAnim.gazeTimer = 2.4;
        }
      }
    } else if (reducedMotion) {
      faceAnim.blinkAmt = 0;
    }

    let tScaleX = 1;
    let tScaleY = 1;
    let tTilt = 0;
    let tBobY = 0;
    let tLookX = reducedMotion ? 0 : faceAnim.gazeTargetX;
    let tLookY = reducedMotion ? 0 : faceAnim.gazeTargetY;
    let tEyeHL = 0.438;
    let tEyeHR = 0.438;
    let tEyeW = 0.143;
    let tEyeAlpha = 0.95;
    const ptrActive = !frozenStill && (Math.abs(ptrX) > 0.04 || Math.abs(ptrY) > 0.04);

    if (env.active) {
      tScaleX = env.scale * 0.94;
      tScaleY = env.scale * 1.03;
      tTilt = -0.055 * env.flash;
      tBobY = 4 * env.flash;
      tLookX = 0;
      tLookY = -0.03;
      tEyeHL = 0.720;
      tEyeHR = 0.720;
      tEyeW = 0.165;
      tEyeAlpha = 1.0;
    } else if (isDeepThinking) {
      // Curious slight head tilt & puzzled top-right gaze toward floating '?' (R2 design)
      tScaleX = 0.996;
      tScaleY = 1.006;
      tTilt = reducedMotion ? -0.105 : (-0.105 + Math.sin(simTime * 1.7) * 0.032);
      tBobY = reducedMotion ? 0 : (Math.sin(simTime * 1.7) * 2.5);
      tLookX = reducedMotion ? 0.20 : (0.21 + Math.sin(simTime * 1.4) * 0.025);
      tLookY = reducedMotion ? -0.16 : (-0.17 + Math.cos(simTime * 1.6) * 0.02);
      tEyeHL = 0.465;
      tEyeHR = 0.465;
      tEyeW = 0.146;
      tEyeAlpha = 0.98;
    } else if (isSleep) {
      const br = Math.sin(simTime * 1.05 * motionMul);
      tScaleX = 1 + br * 0.016;
      tScaleY = 1 - br * 0.014;
      tTilt = Math.sin(simTime * 0.45 * motionMul) * 0.018;
      tBobY = br * 3.5;
      tEyeHL = 0.420 + br * 0.016;
      tEyeHR = 0.420 + br * 0.016;
      tEyeW = 0.141;
      tEyeAlpha = 0.90;
    } else if (isListen) {
      const micro = Math.sin(simTime * 2.0 * motionMul) * 0.010;
      tScaleX = 1.015 + lvl * 0.025 + micro;
      tScaleY = 1.02 + lvl * 0.032 - micro;
      tTilt = 0.045 + ptrX * 0.065 + Math.sin(simTime * 1.1 * motionMul) * 0.018;
      tBobY = -2 - lvl * 3.5 + Math.sin(simTime * 1.8 * motionMul) * 2.2;
      tLookX = ptrActive ? clamp(ptrX * 0.20, -0.22, 0.22) : faceAnim.gazeTargetX;
      tLookY = ptrActive ? clamp(ptrY * 0.15, -0.18, 0.16) : faceAnim.gazeTargetY;
      const listenH = 0.606 + lvl * (strong ? 0.075 : 0.042);
      tEyeHL = listenH;
      tEyeHR = listenH;
      tEyeW = 0.152 + lvl * 0.011;
      tEyeAlpha = 1.0;
    } else if (isThink) {
      tScaleX = 0.992;
      tScaleY = 1.012;
      tTilt = reducedMotion ? -0.10 : (-0.155 + Math.sin(simTime * 0.85) * 0.032);
      tBobY = reducedMotion ? 0 : (-3 + Math.sin(simTime * 1.4) * 2.8);
      tLookX = reducedMotion ? 0.12 : (faceAnim.gazeTargetX + Math.sin(simTime * 1.2) * 0.03);
      tLookY = reducedMotion ? -0.12 : (faceAnim.gazeTargetY + Math.cos(simTime * 1.1) * 0.02);
      tEyeHL = 0.534;
      tEyeHR = 0.480;
      tEyeW = 0.145;
      tEyeAlpha = 0.98;
    } else if (isSpeak) {
      const syllBeat = Math.abs(Math.sin(simTime * 10.6 * motionMul)) * lvl;
      const bounce = Math.sin(simTime * 9.8 * motionMul) * lvl;
      tScaleX = 1.005 + lvl * 0.028 - bounce * 0.028;
      tScaleY = 1.005 + lvl * 0.024 + bounce * 0.034;
      tTilt = Math.sin(simTime * 2.2 * motionMul) * (0.04 + lvl * 0.03) + ptrX * 0.035;
      tBobY = -Math.abs(Math.sin(simTime * 7.2 * motionMul)) * (2.5 + lvl * 7.5);
      tLookX = ptrActive ? clamp(ptrX * 0.14, -0.18, 0.18) : faceAnim.gazeTargetX;
      tLookY = ptrActive ? clamp(ptrY * 0.10, -0.14, 0.14) : faceAnim.gazeTargetY;
      const speakH = 0.486 + (lvl * 0.085 + syllBeat * 0.105) * (strong ? 1 : 0.65);
      tEyeHL = speakH;
      tEyeHR = speakH * (0.97 + 0.06 * Math.sin(simTime * 8.4 * motionMul));
      tEyeW = 0.152 + lvl * 0.015;
      tEyeAlpha = 1.0;
    } else {
      tScaleX = 0.98;
      tScaleY = 0.975;
      tTilt = 0.14 + Math.sin(simTime * 1.35 * motionMul) * 0.055;
      tBobY = 6 + Math.sin(simTime * 1.35 * motionMul + 0.8) * 3.0;
      tLookX = Math.sin(simTime * 1.35 * motionMul) * 0.04;
      tLookY = 0.02;
      tEyeHL = 0.396;
      tEyeHR = 0.396;
      tEyeW = 0.141;
      tEyeAlpha = 0.90;
    }

    if (frozenStill) {
      faceAnim.scaleX = tScaleX; faceAnim.vScaleX = 0;
      faceAnim.scaleY = tScaleY; faceAnim.vScaleY = 0;
      faceAnim.tilt = tTilt; faceAnim.vTilt = 0;
      faceAnim.bobY = tBobY; faceAnim.vBobY = 0;
      faceAnim.eyeLookX = tLookX; faceAnim.eyeLookY = tLookY;
      faceAnim.eyeHeightL = tEyeHL; faceAnim.eyeHeightR = tEyeHR;
      faceAnim.eyeW = tEyeW; faceAnim.eyeAlpha = tEyeAlpha;
    } else {
      const stiff = env.active ? 260 : 122;
      const damp = env.active ? 15.5 : 12.6;
      [faceAnim.scaleX, faceAnim.vScaleX] = stepSpring(faceAnim.scaleX, faceAnim.vScaleX, tScaleX, stiff, damp, dt);
      [faceAnim.scaleY, faceAnim.vScaleY] = stepSpring(faceAnim.scaleY, faceAnim.vScaleY, tScaleY, stiff, damp, dt);
      [faceAnim.tilt, faceAnim.vTilt] = stepSpring(faceAnim.tilt, faceAnim.vTilt, tTilt, 94, 12, dt);
      [faceAnim.bobY, faceAnim.vBobY] = stepSpring(faceAnim.bobY, faceAnim.vBobY, tBobY, 114, 11.5, dt);

      const eyeEase = Math.min(1, dt * (env.active ? 26 : 14));
      faceAnim.eyeLookX = lerp(faceAnim.eyeLookX, tLookX, Math.min(1, dt * 11));
      faceAnim.eyeLookY = lerp(faceAnim.eyeLookY, tLookY, Math.min(1, dt * 11));
      faceAnim.eyeHeightL = lerp(faceAnim.eyeHeightL, tEyeHL, eyeEase);
      faceAnim.eyeHeightR = lerp(faceAnim.eyeHeightR, tEyeHR, eyeEase);
      faceAnim.eyeW = lerp(faceAnim.eyeW, tEyeW, eyeEase);
      faceAnim.eyeAlpha = lerp(faceAnim.eyeAlpha, tEyeAlpha, Math.min(1, dt * 10));
    }

    const baseOrbR = isMiniOrb ? clamp(Math.min(W, H) * 0.298, 30, 32) : baseR * 0.82;
    // In Mini Orb disconnected state, keep sphere slightly inset so orbiting crown stars fit inside circular WindowRgn
    const R = (isMiniOrb && isErr && !env.active) ? baseOrbR * 0.86 : baseOrbR;
    lastOrbDiameterPx = baseOrbR * 2;
    const bobScale = isMiniOrb ? 0.10 : 1.0;
    const fx = cx + env.shakeX * baseR * (isMiniOrb ? 0.16 : 0.58) + (frozenStill ? 0 : ptrX * (isMiniOrb ? 0.5 : 6));
    const fy = cy + (isMiniOrb && isErr && !env.active ? 3.5 : 0) + faceAnim.bobY * bobScale + (frozenStill ? 0 : ptrY * (isMiniOrb ? 0.5 : 5));
    const pokeScale = (!frozenStill && pokePulse > 0) ? 1 + Math.sin(pokePulse * Math.PI) * (isMiniOrb ? 0.02 : 0.045) : 1;

    const ar = Math.round(env.active ? 244 : curCol.r);
    const ag = Math.round(env.active ? 114 : curCol.g);
    const ab = Math.round(env.active ? 114 : curCol.b);

    ctx.save();
    ctx.translate(fx, fy);
    ctx.rotate(faceAnim.tilt);
    const effScaleX = isMiniOrb ? lerp(1, faceAnim.scaleX, 0.35) : faceAnim.scaleX;
    const effScaleY = isMiniOrb ? lerp(1, faceAnim.scaleY, 0.35) : faceAnim.scaleY;
    ctx.scale(effScaleX * pokeScale, effScaleY * pokeScale);

    // 1. Subtle luminous soft outer halo behind the sphere (skip wide outer halo in Mini Orb so circular WindowRgn stays razor-clean)
    if (!isMiniOrb) {
      ctx.save();
      ctx.globalCompositeOperation = isLight ? 'source-over' : 'lighter';
      const auraR = R * (1.46 + (isListen || isSpeak ? lvl * 0.16 : 0));
      const aura = ctx.createRadialGradient(0, 0, R * 0.72, 0, 0, auraR);
      if (isLight) {
        if (env.active) {
          const baseHaloA = 0.20 * env.flash;
          aura.addColorStop(0, `rgba(220,38,38,${baseHaloA.toFixed(3)})`);
          aura.addColorStop(0.55, `rgba(220,38,38,${(baseHaloA * 0.35).toFixed(3)})`);
          aura.addColorStop(1, 'rgba(244,246,250,0)');
        } else if (isErr) {
          aura.addColorStop(0, 'rgba(75,85,99,0.10)');
          aura.addColorStop(0.55, 'rgba(75,85,99,0.03)');
          aura.addColorStop(1, 'rgba(244,246,250,0)');
        } else {
          const darkHaloA = isListen || isSpeak ? 0.14 + lvl * 0.10 : 0.09;
          aura.addColorStop(0, `rgba(${ar},${ag},${ab},${darkHaloA.toFixed(3)})`);
          aura.addColorStop(0.50, `rgba(15,23,42,${(darkHaloA * 0.35).toFixed(3)})`);
          aura.addColorStop(1, 'rgba(244,246,250,0)');
        }
      } else if (env.active) {
        const baseHaloA = 0.26 * env.flash;
        aura.addColorStop(0, `rgba(${ar},${ag},${ab},${baseHaloA.toFixed(3)})`);
        aura.addColorStop(0.55, `rgba(${ar},${ag},${ab},${(baseHaloA * 0.35).toFixed(3)})`);
        aura.addColorStop(1, 'rgba(6,8,13,0)');
      } else if (isErr) {
        aura.addColorStop(0, 'rgba(186,192,204,0.11)');
        aura.addColorStop(0.55, 'rgba(160,168,182,0.04)');
        aura.addColorStop(1, 'rgba(6,8,13,0)');
      } else {
        const whiteHaloA = isListen || isSpeak ? 0.22 + lvl * 0.12 : 0.16;
        aura.addColorStop(0, `rgba(255,252,246,${whiteHaloA.toFixed(3)})`);
        aura.addColorStop(0.45, `rgba(${Math.round((255 + ar) / 2)},${Math.round((252 + ag) / 2)},${Math.round((246 + ab) / 2)},${(whiteHaloA * 0.38).toFixed(3)})`);
        aura.addColorStop(1, 'rgba(6,8,13,0)');
      }
      ctx.fillStyle = aura;
      ctx.beginPath();
      ctx.arc(0, 0, auraR, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    }

    // 2. Listening soft breathing soundwave outer ring & Speaking rhythmic echo (drawn outside sphere in large layouts; drawn rim-hugging after body in Mini Orb)
    if (!isMiniOrb) {
      if (isListen && !env.active) {
        const listenPulse = reducedMotion ? 0.5 : (0.5 + 0.5 * Math.sin(simTime * 3.4));
        const outerBreathR = R * (1.09 + listenPulse * 0.045 + lvl * (strong ? 0.11 : 0.065));
        const innerBreathR = R * (1.045 + lvl * (strong ? 0.06 : 0.035));
        ctx.save();
        ctx.beginPath();
        ctx.arc(0, 0, outerBreathR, 0, Math.PI * 2);
        ctx.strokeStyle = isLight
          ? `rgba(13,148,136,${(0.32 + listenPulse * 0.20 + lvl * 0.36).toFixed(2)})`
          : `rgba(56,217,192,${(0.28 + listenPulse * 0.18 + lvl * 0.38).toFixed(2)})`;
        ctx.lineWidth = 1.8;
        ctx.stroke();
        ctx.beginPath();
        ctx.arc(0, 0, innerBreathR, 0, Math.PI * 2);
        ctx.strokeStyle = isLight
          ? `rgba(15,118,110,${(0.26 + lvl * 0.34).toFixed(2)})`
          : `rgba(218,255,248,${(0.24 + lvl * 0.32).toFixed(2)})`;
        ctx.lineWidth = 1.15;
        ctx.stroke();
        ctx.restore();
      } else if (isSpeak && !env.active && lvl > 0.002) {
        const echoR = R * (1.07 + lvl * (strong ? 0.085 : 0.048));
        ctx.beginPath();
        ctx.arc(0, 0, echoR, 0, Math.PI * 2);
        ctx.strokeStyle = isLight
          ? `rgba(124,58,237,${(0.30 + lvl * 0.36).toFixed(2)})`
          : `rgba(186,164,255,${(0.26 + lvl * 0.34).toFixed(2)})`;
        ctx.lineWidth = 1.35;
        ctx.stroke();
      }

      // 2b. Ultra-fine flowing luminous progress ring when Thinking or Background Task Active
      if ((isThink || bgTaskActive) && !isErr && !env.active) {
        const progR = R * 1.075;
        const startAng = reducedMotion ? -Math.PI * 0.5 : ((simTime * 2.55) % (Math.PI * 2));
        const sweep = isThink ? 1.55 : 1.25;
        ctx.save();
        ctx.beginPath();
        ctx.arc(0, 0, progR, 0, Math.PI * 2);
        ctx.strokeStyle = isLight ? 'rgba(15,23,42,0.12)' : 'rgba(255,255,255,0.13)';
        ctx.lineWidth = 1.5;
        ctx.stroke();

        const steps = 18;
        ctx.lineCap = 'round';
        for (let seg = 0; seg < steps; seg++) {
          const f0 = seg / steps;
          const f1 = (seg + 1) / steps;
          const a0 = startAng + f0 * sweep;
          const a1 = startAng + f1 * sweep;
          const tailA = Math.pow(f1, 1.55);
          const rC = isLight ? Math.round(lerp(37, 14, tailA)) : Math.round(lerp(52, 165, tailA));
          const gC = isLight ? Math.round(lerp(99, 165, tailA)) : Math.round(lerp(152, 232, tailA));
          const bC = isLight ? Math.round(lerp(235, 233, tailA)) : 255;
          ctx.beginPath();
          ctx.arc(0, 0, progR, a0, a1 + 0.025);
          ctx.strokeStyle = `rgba(${rC},${gC},${bC},${(0.18 + tailA * 0.80).toFixed(2)})`;
          ctx.lineWidth = 1.7 + tailA * 0.95;
          ctx.stroke();
        }
        ctx.restore();
      }
    }

    // 3. Soft grounding ambient shadow around the orb (skip in Mini Orb so zero dark halo exists outside the circle)
    if (!isMiniOrb) {
      const shadow = ctx.createRadialGradient(0, R * 0.08, R * 0.85, 0, R * 0.08, R * 1.20);
      shadow.addColorStop(0, isLight ? 'rgba(15,23,42,0.22)' : 'rgba(0,0,0,0.45)');
      shadow.addColorStop(1, isLight ? 'rgba(15,23,42,0)' : 'rgba(0,0,0,0)');
      ctx.fillStyle = shadow;
      ctx.beginPath();
      ctx.arc(0, R * 0.08, R * 1.20, 0, Math.PI * 2);
      ctx.fill();
    }

    // 4. SCULPTURAL 3D ROUND AVATAR BODY (Dark: Warm White | Light: Pure Satin Black)
    const bodyGrad = ctx.createRadialGradient(-R * 0.30, -R * 0.34, R * 0.06, 0, 0, R * 1.03);
    if (isLight) {
      if (isErr && !env.active) {
        bodyGrad.addColorStop(0, '#4d5463');
        bodyGrad.addColorStop(0.46, '#393f4c');
        bodyGrad.addColorStop(0.84, '#272c36');
        bodyGrad.addColorStop(1, '#1b1f27');
      } else {
        bodyGrad.addColorStop(0, '#2a2f3a');
        bodyGrad.addColorStop(0.42, '#14171f');
        bodyGrad.addColorStop(0.80, '#090b10');
        bodyGrad.addColorStop(1, '#030407');
      }
    } else if (isErr && !env.active) {
      bodyGrad.addColorStop(0, '#d8dadf');
      bodyGrad.addColorStop(0.46, '#c2c5cc');
      bodyGrad.addColorStop(0.84, '#a6aab4');
      bodyGrad.addColorStop(1, '#8d929d');
    } else {
      bodyGrad.addColorStop(0, '#ffffff');
      bodyGrad.addColorStop(0.44, '#faf8f4');
      bodyGrad.addColorStop(0.82, '#eae7e1');
      bodyGrad.addColorStop(1, '#d2cfc8');
    }
    ctx.fillStyle = bodyGrad;
    ctx.beginPath();
    ctx.arc(0, 0, R, 0, Math.PI * 2);
    ctx.fill();

    const rimGrad = ctx.createLinearGradient(-R, -R, R, R);
    if (env.active) {
      rimGrad.addColorStop(0, `rgba(244,132,132,${(0.55 * env.flash + 0.18).toFixed(2)})`);
      rimGrad.addColorStop(0.5, `rgba(244,114,114,${(0.28 * env.flash + 0.08).toFixed(2)})`);
      rimGrad.addColorStop(1, isLight ? 'rgba(220,38,38,0.28)' : 'rgba(255,255,255,0.22)');
    } else if (isLight) {
      if (isErr) {
        rimGrad.addColorStop(0, 'rgba(255,255,255,0.22)');
        rimGrad.addColorStop(0.5, 'rgba(148,163,184,0.14)');
        rimGrad.addColorStop(1, 'rgba(15,23,42,0.40)');
      } else {
        rimGrad.addColorStop(0, 'rgba(255,255,255,0.24)');
        rimGrad.addColorStop(0.5, 'rgba(148,163,184,0.12)');
        rimGrad.addColorStop(1, 'rgba(0,0,0,0.45)');
      }
    } else if (isErr) {
      rimGrad.addColorStop(0, 'rgba(232,236,244,0.42)');
      rimGrad.addColorStop(0.5, 'rgba(170,176,188,0.22)');
      rimGrad.addColorStop(1, 'rgba(92,98,110,0.26)');
    } else {
      const topRimA = isListen || isSpeak ? 0.85 : 0.72;
      rimGrad.addColorStop(0, `rgba(255,255,255,${topRimA.toFixed(2)})`);
      rimGrad.addColorStop(0.52, `rgba(242,239,233,0.34)`);
      rimGrad.addColorStop(1, 'rgba(162,158,150,0.32)');
    }
    ctx.beginPath();
    ctx.arc(0, 0, R - 0.8, 0, Math.PI * 2);
    ctx.strokeStyle = rimGrad;
    ctx.lineWidth = 1.35;
    ctx.stroke();

    // 4b. Mini Orb crisp rim-hugging state rings drawn inside the exact circular WindowRgn (zero outer square halo)
    if (isMiniOrb && !isErr && !env.active) {
      if (isListen) {
        const listenPulse = reducedMotion ? 0.5 : (0.5 + 0.5 * Math.sin(simTime * 3.4));
        ctx.save();
        ctx.beginPath();
        ctx.arc(0, 0, R - 1.4, 0, Math.PI * 2);
        ctx.strokeStyle = `rgba(38,205,178,${(0.45 + listenPulse * 0.28 + lvl * 0.25).toFixed(2)})`;
        ctx.lineWidth = 2.6;
        ctx.stroke();
        ctx.restore();
      } else if (isSpeak && lvl > 0.002) {
        ctx.save();
        ctx.beginPath();
        ctx.arc(0, 0, R - 1.4, 0, Math.PI * 2);
        ctx.strokeStyle = `rgba(148,120,248,${(0.42 + lvl * 0.45).toFixed(2)})`;
        ctx.lineWidth = 2.4;
        ctx.stroke();
        ctx.restore();
      }
      if (isThink || bgTaskActive) {
        const progR = R - 1.4;
        const startAng = reducedMotion ? -Math.PI * 0.5 : ((simTime * 2.55) % (Math.PI * 2));
        const sweep = isThink ? 1.65 : 1.30;
        const steps = 18;
        ctx.save();
        ctx.lineCap = 'round';
        for (let seg = 0; seg < steps; seg++) {
          const f0 = seg / steps;
          const f1 = (seg + 1) / steps;
          const a0 = startAng + f0 * sweep;
          const a1 = startAng + f1 * sweep;
          const tailA = Math.pow(f1, 1.5);
          const rC = Math.round(lerp(36, 120, tailA));
          const gC = Math.round(lerp(132, 206, tailA));
          const bC = 255;
          ctx.beginPath();
          ctx.arc(0, 0, progR, a0, a1 + 0.025);
          ctx.strokeStyle = `rgba(${rC},${gC},${bC},${(0.22 + tailA * 0.78).toFixed(2)})`;
          ctx.lineWidth = 2.1 + tailA * 0.9;
          ctx.stroke();
        }
        ctx.restore();
      }
    }

    // 5. EYES: Dual crisp bold vertical bars (| |) with R2 glasses breathing-room shrink + puzzled thinking gaze
    const gClamp = (isErr && !env.active) ? 0 : clamp(glassesAnim.alpha, 0, 1);
    const lensCenterOffset = R * (0.10 * 0.5 + 0.64 * 0.5); // 0.37R = exact squircle lens center
    const eyeGap = lerp(R * 0.246, lensCenterOffset, gClamp);
    const eyeHeightScale = 1 - gClamp * 0.42; // smoothly shrinks to ~58% height inside generous squircle lenses
    const eyeWidthScale = 1 - gClamp * 0.18;  // smoothly shrinks to ~82% width
    const gazeDamp = 1 - gClamp * 0.45;
    const jitX = env.active ? Math.sin(simTime * 76) * 1.4 * env.flash : 0;
    const jitY = env.active ? Math.cos(simTime * 68) * 1.0 * env.flash : 0;
    const exBase = faceAnim.eyeLookX * R * 0.86 * gazeDamp + jitX;
    const eyBase = -R * 0.03 + faceAnim.eyeLookY * R * 0.80 * gazeDamp + jitY;

    const eAlpha = clamp(faceAnim.eyeAlpha, 0.25, 1.0);
    const eW = Math.max(isMiniOrb ? 3.8 : 4.4, R * faceAnim.eyeW * eyeWidthScale);
    const blinkScale = env.active ? 1 : (1 - faceAnim.blinkAmt * 0.91);

    if (isErr && !env.active) {
      // Disconnected exclusive: counter-rotating dizzy spiral eyes (dark on white face in Night; pure white on black face in Day)
      ctx.save();
      ctx.shadowColor = isLight ? 'rgba(255,255,255,0.24)' : 'rgba(0,0,0,0.20)';
      ctx.shadowBlur = 3;
      ctx.strokeStyle = isLight ? 'rgba(255,255,255,0.95)' : 'rgba(14,16,22,0.94)';
      ctx.lineWidth = isMiniOrb ? 1.25 : Math.max(2.1, R * 0.025);
      ctx.lineCap = 'round';
      const maxSpiralR = R * (isMiniOrb ? 0.17 : 0.135);
      const turns = isMiniOrb ? 1.85 : 2.15;
      const steps = 42;
      for (const side of [-1, 1]) {
        const ex = side * eyeGap + exBase;
        const spin = simTime * 2.1 * motionMul * side;
        ctx.beginPath();
        for (let k = 0; k <= steps; k++) {
          const u = k / steps;
          const a = u * Math.PI * 2 * turns + spin;
          const sr = u * maxSpiralR;
          const px = ex + Math.cos(a) * sr;
          const py = eyBase + Math.sin(a) * sr;
          if (k === 0) ctx.moveTo(px, py);
          else ctx.lineTo(px, py);
        }
        ctx.stroke();
      }
      ctx.restore();

      // 3 delicate 4-point orbiting dizzy crown stars (warm glowing gold in Night; deep charcoal-bronze dark stars in Day)
      ctx.save();
      for (let s = 0; s < 3; s++) {
        const oa = simTime * 1.65 * motionMul + (s * Math.PI * 2) / 3;
        const sx = Math.cos(oa) * R * (isMiniOrb ? 0.50 : 0.56);
        const sy = -R * (isMiniOrb ? 1.06 : 1.15) + Math.sin(oa) * R * 0.10;
        const depth = 0.5 + 0.5 * Math.sin(oa);
        const sr = (3.4 + depth * 2.4) * (s === 0 ? 1.18 : 0.94) * (isMiniOrb ? 0.82 : 1.0);
        const sa = 0.55 + depth * 0.45;
        ctx.save();
        ctx.translate(sx, sy);
        ctx.rotate(simTime * 0.8 * motionMul + s);
        if (isLight) {
          ctx.fillStyle = `rgba(24,28,38,${sa.toFixed(2)})`;
          ctx.strokeStyle = `rgba(128,88,32,${(sa * 0.68).toFixed(2)})`;
          ctx.lineWidth = 0.8;
          ctx.shadowColor = `rgba(15,23,42,${(sa * 0.30).toFixed(2)})`;
          ctx.shadowBlur = 4;
        } else {
          ctx.fillStyle = `rgba(250,196,76,${sa.toFixed(2)})`;
          ctx.strokeStyle = `rgba(180,118,24,${(sa * 0.55).toFixed(2)})`;
          ctx.lineWidth = 0.7;
          ctx.shadowColor = `rgba(242,184,72,${(sa * 0.75).toFixed(2)})`;
          ctx.shadowBlur = 7;
        }
        ctx.beginPath();
        ctx.moveTo(0, -sr);
        ctx.quadraticCurveTo(0, 0, sr, 0);
        ctx.quadraticCurveTo(0, 0, 0, sr);
        ctx.quadraticCurveTo(0, 0, -sr, 0);
        ctx.quadraticCurveTo(0, 0, 0, -sr);
        ctx.closePath();
        ctx.fill();
        ctx.stroke();
        ctx.restore();
      }
      ctx.restore();
    } else {
      ctx.save();
      if (isLight) {
        ctx.shadowColor = `rgba(255,255,255,${(eAlpha * 0.24).toFixed(2)})`;
        ctx.shadowBlur = 3;
        ctx.fillStyle = `rgba(255,255,255,${Math.min(1.0, eAlpha + 0.08).toFixed(2)})`;
      } else {
        ctx.shadowColor = `rgba(0,0,0,${(eAlpha * 0.18).toFixed(2)})`;
        ctx.shadowBlur = 3;
        ctx.fillStyle = `rgba(10,12,16,${Math.min(1.0, eAlpha + 0.08).toFixed(2)})`;
      }

      for (const side of [-1, 1]) {
        const ex = side * eyeGap + exBase;
        const rawH = R * (side === -1 ? faceAnim.eyeHeightL : faceAnim.eyeHeightR) * eyeHeightScale;
        let localH = Math.max(2.8, Math.min(R * 0.76, rawH * blinkScale));
        let localYOffset = 0;
        if (isDeepThinking) {
          // R2 puzzled expression: left eye slightly squinting lower, right eye wider & slightly raised
          if (side === -1) {
            localH = Math.max(2.6, localH * 0.74);
            localYOffset = R * 0.045 * gazeDamp;
          } else {
            localH = Math.max(2.8, localH * 0.96);
            localYOffset = -R * 0.035 * gazeDamp;
          }
        }
        const radius = Math.min(eW / 2, localH / 2);
        ctx.beginPath();
        if (typeof ctx.roundRect === 'function') {
          ctx.roundRect(ex - eW / 2, eyBase + localYOffset - localH / 2, eW, localH, radius);
        } else {
          ctx.rect(ex - eW / 2, eyBase + localYOffset - localH / 2, eW, localH);
        }
        ctx.fill();
      }
      ctx.restore();
    }

    if (env.active) {
      ctx.beginPath();
      ctx.arc(0, 0, R * (1.04 + (1 - env.flash) * 0.22), 0, Math.PI * 2);
      ctx.strokeStyle = `rgba(244,114,114,${(env.flash * 0.45).toFixed(3)})`;
      ctx.lineWidth = 1.4;
      ctx.stroke();
    }

    // 6. v37 Generous Squircle Glasses Layer (auto-inverted for Dark/Light themes, crisp on 62px Mini Orb & full stage)
    drawMinimalistGlasses(R, isLight, isMiniOrb, env, frozenStill, gClamp);

    ctx.restore();

    // 7. v37 Top-Right Floating '?' for Deep Thinking / desktop_act / Background Orca Work
    if (isDeepThinking) {
      const qColor = isLight ? '#14171f' : '#f8fafc';
      const qx = fx + R * (isMiniOrb ? 0.84 : 0.92);
      const qy = fy - R * (isMiniOrb ? 0.84 : 0.88);
      const qScale = R * (isMiniOrb ? 0.34 : 0.36);
      lastThinkingQuestionPos = {
        x: Number(qx.toFixed(2)),
        y: Number(qy.toFixed(2)),
        radius: Number(Math.max(9.5, qScale * 1.05).toFixed(2)),
      };
      drawQuestionMark(qx, qy, qScale, qColor, simTime, isMiniOrb, isLight, frozenStill);
    } else {
      lastThinkingQuestionPos = null;
    }
  }

  function drawFrame(ts, dt = 0, singleShot = false) {
    resize();
    const cfg = SPHERE_STATES[currentState] || SPHERE_STATES.idle;
    const vortex = isSilentVortex(currentState);
    const frozenStill = reducedMotion && vortex;

    if (!frozenStill) {
      simTime += dt;
      if (interruptTimer > 0) interruptTimer = Math.max(0, interruptTimer - dt);
      if (pokePulse > 0) pokePulse = Math.max(0, pokePulse - dt * 2.5);
      if (glassesAnim.quickPeekTimer > 0) {
        glassesAnim.quickPeekTimer = Math.max(0, glassesAnim.quickPeekTimer - dt);
        if (glassesAnim.quickPeekTimer <= 0 && !glassesAnim.continuousWatch) {
          glassesAnim.mode = 'off';
        }
      }
      const pEase = Math.min(1, dt * 6.5);
      ptrX += (ptrTargetX - ptrX) * pEase;
      ptrY += (ptrTargetY - ptrY) * pEase;
    }

    // Fetch real audio metrics ONLY when current state is audio-reactive
    let raw = null;
    if (cfg.audioReactive && interruptTimer <= 0 && typeof getAudioMetrics === 'function') {
      raw = getAudioMetrics(currentState);
    }

    const targetLevel = raw && raw.level > 0.002 ? Math.min(1, raw.level) : 0;
    const targetLow = raw ? Math.min(1, raw.low || 0) : 0;
    const targetMid = raw ? Math.min(1, raw.mid || 0) : 0;
    const targetHigh = raw ? Math.min(1, raw.high || 0) : 0;
    const targetPitch = raw && raw.voiced > 0.15 ? Math.min(1, raw.pitch_norm || 0) : 0;
    const targetVoiced = raw ? Math.min(1, raw.voiced || 0) : 0;

    // Fast attack (~1 frame) + clean decay (~120ms to <0.01) for silent gaps
    const attack = 0.58;
    const decay = 0.34;
    smoothLevel = lerp(smoothLevel, targetLevel, targetLevel > smoothLevel ? attack : decay);
    if (smoothLevel < 0.004 && targetLevel === 0) smoothLevel = 0;
    smoothLow = lerp(smoothLow, targetLow, targetLow > smoothLow ? 0.52 : 0.32);
    smoothMid = lerp(smoothMid, targetMid, targetMid > smoothMid ? 0.52 : 0.32);
    smoothHigh = lerp(smoothHigh, targetHigh, targetHigh > smoothHigh ? 0.52 : 0.32);
    smoothPitch = lerp(smoothPitch, targetPitch, 0.25);
    smoothVoiced = lerp(smoothVoiced, targetVoiced, 0.28);

    if (!cfg.audioReactive) {
      smoothLevel = 0;
      smoothLow = 0;
      smoothMid = 0;
      smoothHigh = 0;
      smoothPitch = 0;
      smoothVoiced = 0;
    }

    if (smoothLevel > 0.01) {
      lastNonZeroAudioMs = ts;
    } else if (lastNonZeroAudioMs > lastZeroedMs) {
      lastZeroedMs = ts;
    }

    const profile = MOTION_PROFILES[motionIntensity] || MOTION_PROFILES.strong;
    const shaped = (cfg.audioReactive && smoothLevel > 0) ? Math.pow(smoothLevel, profile.curveExp) : 0;
    const audioDisp = cfg.audioReactive ? (shaped * profile.dispGain + smoothMid * profile.midGain) : 0;
    const targetAmp = cfg.baseAmp + audioDisp;
    animAmp = lerp(animAmp, targetAmp, targetAmp > animAmp ? 0.58 : 0.30);

    if (vortex) {
      outerScale = WAIT_RADIUS;
      if (!reducedMotion) {
        vortexClock = (vortexClock + dt * 0.55) % (2 * Math.PI);
      }
      lastOuterDisplacement = 0;
      lastInnerDisplacement = 0;
    } else {
      vortexMix *= reducedMotion ? 0 : Math.exp(-dt / 0.18);
      if (vortexMix < 0.005) vortexMix = 0;
      const lowBoost = cfg.audioReactive ? (smoothLow * profile.lowScaleGain + shaped * profile.levelScaleGain) : 0;
      outerScale = lerp(outerScale, cfg.outerScale + lowBoost, 0.26);
      lastOuterDisplacement = cfg.audioReactive && smoothLevel > 0 ? animAmp : 0;
      lastInnerDisplacement = cfg.audioReactive && smoothLevel > 0 ? Math.min(0.02, animAmp * 0.045) : 0;
    }

    const reactive = cfg.audioReactive && interruptTimer <= 0;
    radialSpec.step(dt, reactive, reducedMotion ? 0.0 : 1.0, motionIntensity === 'strong', smoothLevel, smoothLow, smoothMid, smoothHigh, simTime);

    const isLight = currentTheme === 'light';
    const pal = isLight
      ? (SPHERE_STATES_LIGHT[currentState] || SPHERE_STATES_LIGHT.idle)
      : cfg;
    const targetHalo = (currentState === 'waiting' && currentPhase === 'buffering')
      ? (isLight ? [37, 99, 235, 0.15] : [124, 156, 250, 0.22])
      : pal.halo;
    const cEase = frozenStill ? 1 : (singleShot ? 0.55 : Math.min(1, dt * 6.5));
    curCol.r = lerp(curCol.r, pal.rgb[0], cEase);
    curCol.g = lerp(curCol.g, pal.rgb[1], cEase);
    curCol.b = lerp(curCol.b, pal.rgb[2], cEase);
    curCol.hr = lerp(curCol.hr, interruptTimer > 0 ? (isLight ? 220 : 244) : targetHalo[0], cEase);
    curCol.hg = lerp(curCol.hg, interruptTimer > 0 ? (isLight ? 38 : 114) : targetHalo[1], cEase);
    curCol.hb = lerp(curCol.hb, interruptTimer > 0 ? (isLight ? 38 : 114) : targetHalo[2], cEase);
    curCol.ha = lerp(curCol.ha, interruptTimer > 0 ? (isLight ? 0.18 : 0.28) : targetHalo[3], cEase);

    ctx.clearRect(0, 0, W, H);
    const cx = W * 0.5;
    const cy = H * 0.5;
    const baseR = Math.min(W, H) * 0.345;

    const isMiniOrb = document.documentElement.dataset.layout === 'mini_orb';
    const effectiveOrbMode = isMiniOrb ? 'face' : orbMode;

    // Shared atmospheric core radial glow in particle mode
    if (effectiveOrbMode === 'particle') {
      const haloBreath = (reducedMotion || vortex) ? 1.0 : (0.94 + Math.sin(simTime * 1.4) * 0.06);
      const haloAlpha = clamp((curCol.ha + (reactive ? smoothLevel * (isLight ? 0.12 : 0.18) : 0)) * haloBreath, 0.04, isLight ? 0.28 : 0.48);
      const haloRad = baseR * (1.46 + (reactive ? smoothLevel * 0.22 : 0));
      const haloGrad = ctx.createRadialGradient(cx, cy, baseR * 0.06, cx, cy, haloRad);
      const hr = curCol.hr | 0;
      const hg = curCol.hg | 0;
      const hb = curCol.hb | 0;
      haloGrad.addColorStop(0, `rgba(${hr},${hg},${hb},${haloAlpha.toFixed(3)})`);
      haloGrad.addColorStop(0.5, `rgba(${hr},${hg},${hb},${(haloAlpha * 0.32).toFixed(3)})`);
      haloGrad.addColorStop(1, isLight ? 'rgba(244,246,250,0)' : 'rgba(7,9,14,0)');
      ctx.save();
      ctx.globalCompositeOperation = isLight ? 'source-over' : 'lighter';
      ctx.fillStyle = haloGrad;
      ctx.fillRect(0, 0, W, H);
      ctx.restore();
    }

    const env = getInterruptEnvelope();
    stepGlassesPhysics(dt, frozenStill, currentState === 'error', env);
    if (effectiveOrbMode === 'ring') {
      drawJaplosRing(dt, cx, cy, baseR, env, frozenStill);
    } else if (effectiveOrbMode === 'face') {
      drawRoundFace(dt, cx, cy, baseR, env, frozenStill, { isMiniOrb });
    } else {
      stepAndDrawParticles(dt, cx, cy, baseR, env, frozenStill);
    }

    frameCount++;
  }

  function loop(ts) {
    if (renderPaused) {
      rafId = null;
      return;
    }
    const glassesTransitioning = glassesAnim.quickPeekTimer > 0
      || glassesAnim.sheenBurst > 0
      || Math.abs(glassesAnim.vOffsetY) > 0.01
      || Math.abs(glassesAnim.alpha - (glassesAnim.wantVisible ? 1 : 0)) > 0.01;
    const calm = (currentState === 'idle' || currentState === 'stopped') && !bgTaskActive && !desktopActActive && !glassesTransitioning;
    const fpsLimit = reducedMotion ? 15 : (calm ? 30 : 60);
    if (!lastDrawTs || ts - lastDrawTs >= (1000 / fpsLimit) - 1) {
      const dt = lastDrawTs ? clamp((ts - lastDrawTs) / 1000, 0.001, 0.05) : 0.016;
      lastDrawTs = ts;
      drawFrame(ts, dt, false);
    }
    rafId = requestAnimationFrame(loop);
  }

  function pause() {
    renderPaused = true;
    if (rafId != null) {
      cancelAnimationFrame(rafId);
      rafId = null;
    }
  }

  function resume() {
    renderPaused = false;
    if (rafId == null) {
      lastDrawTs = 0;
      rafId = requestAnimationFrame(loop);
    }
  }

  function updateVisibility() {
    if (document.visibilityState === 'hidden') pause();
    else resume();
  }

  document.addEventListener('visibilitychange', updateVisibility);
  window.addEventListener('resize', () => {
    if (!renderPaused) drawFrame(performance.now(), 0, true);
  });

  const mq = window.matchMedia?.('(prefers-reduced-motion: reduce)');
  mq?.addEventListener?.('change', (e) => setReducedMotion(e.matches));

  document.documentElement.dataset.orbMode = orbMode;
  updateVisibility();

  return {
    setState,
    setPhase,
    setBgTaskActive,
    setDesktopActActive,
    snapZero,
    triggerInterrupt,
    setOrbMode,
    getOrbMode: () => orbMode,
    setTheme,
    getTheme: () => currentTheme,
    setPointer,
    poke,
    setGlassesState,
    triggerQuickPeek,
    getGlassesState,
    setReducedMotion,
    setMotionIntensity,
    resize,
    pause,
    resume,
    getReducedMotion: () => reducedMotion,
    getMotionIntensity: () => motionIntensity,
    getState: () => currentState,
    getDebugMetrics: () => ({
      state: currentState,
      phase: currentPhase,
      orbMode,
      theme: currentTheme,
      effectiveOrbMode: document.documentElement.dataset.layout === 'mini_orb' ? 'face' : orbMode,
      isMiniOrb: document.documentElement.dataset.layout === 'mini_orb',
      bgTaskActive,
      desktopActActive,
      thinkingQuestionVisible: lastThinkingQuestionVisible,
      thinkingQuestionPos: lastThinkingQuestionPos,
      glassesFrameVariant: 'squircle',
      glassesEyeHeightScale: Number((1 - (currentState === 'error' ? 0 : clamp(glassesAnim.alpha, 0, 1)) * 0.42).toFixed(4)),
      glassesEyeWidthScale: Number((1 - (currentState === 'error' ? 0 : clamp(glassesAnim.alpha, 0, 1)) * 0.18).toFixed(4)),
      particleCount: PARTICLE_COUNT,
      interruptActive: interruptTimer > 0,
      reducedMotion,
      motionIntensity,
      renderPaused,
      frameCount,
      vortex: isSilentVortex(currentState),
      vortexAngle: Number(rotY.toFixed(4)),
      vortexBand: Number(vortexClock.toFixed(4)),
      vortexMix: Number(vortexMix.toFixed(4)),
      innerAngle: Number(innerY.toFixed(4)),
      outerScale: Number(outerScale.toFixed(4)),
      smoothLevel: Number(smoothLevel.toFixed(4)),
      smoothLow: Number(smoothLow.toFixed(4)),
      smoothMid: Number(smoothMid.toFixed(4)),
      smoothHigh: Number(smoothHigh.toFixed(4)),
      smoothPitch: Number(smoothPitch.toFixed(4)),
      smoothVoiced: Number(smoothVoiced.toFixed(4)),
      outerDisplacement: Number(lastOuterDisplacement.toFixed(4)),
      innerDisplacement: Number(lastInnerDisplacement.toFixed(4)),
      lastNonZeroAudioMs: Number(lastNonZeroAudioMs.toFixed(2)),
      lastZeroedMs: Number(lastZeroedMs.toFixed(2)),
      cssMin: Math.round(cssMin),
      orbDiameterPx: Number(lastOrbDiameterPx.toFixed(2)),
      eyeWidthRatio: Number(faceAnim.eyeW.toFixed(4)),
      eyeHeightRatio: Number(((faceAnim.eyeHeightL + faceAnim.eyeHeightR) * 0.5).toFixed(4)),
      glassesMode: glassesAnim.continuousWatch ? 'watching' : (glassesAnim.quickPeekTimer > 0 ? 'peek' : 'off'),
      glassesContinuousWatch: glassesAnim.continuousWatch,
      glassesWantVisible: glassesAnim.wantVisible,
      glassesActive: glassesAnim.alpha > 0.04,
      glassesAlpha: Number(glassesAnim.alpha.toFixed(4)),
      glassesOffsetY: Number(glassesAnim.offsetY.toFixed(4)),
      glassesTilt: Number(glassesAnim.tilt.toFixed(4)),
      glassesQuickPeekRemainingMs: Math.round(glassesAnim.quickPeekTimer * 1000),
      glassesQuickPeekCount: glassesAnim.quickPeekCount,
      glassesFocusBlinkCount: glassesAnim.focusBlinkCount,
    }),
  };
}

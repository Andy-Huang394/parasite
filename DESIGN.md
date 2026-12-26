# DESIGN.md — Orca Voice Companion UI

Visual source of truth for the standalone Windows Orca Voice Companion window.
Combines **Orca's restrained, dark developer-tool precision** with a **dual-layer 3D Fibonacci sphere point-cloud orb**.

## 1. Visual Tone & Restraint
- Dark obsidian instrument aesthetic: calm, crisp, legible, low visual noise.
- No flashy neon blasts, no heavy frosted-glass cards, no stacked rainbow badges, no fake audio waveforms.
- Every state is communicated redundantly via **icon + concise Chinese label + orb geometry/motion + subtle accent tint** (never color alone).

## 2. Color System
- Canvas / App background: `#07090d` (subtle radial lift `#0d121b` behind orb center)
- Primary surface: `#0e1117`
- Elevated surface / drawer: `#131720`
- Control fill: `#181d28` (hover `#1f2634`)
- Hairline borders: `rgba(255, 255, 255, 0.08)` (strong `0.14`)
- Primary text: `#f3f5f8`
- Secondary text: `#9aa3b2`
- Muted / metadata text: `#6b7485`

### 6+1 State Semantic Palette (Orb + Badge + Icon)
| State | Badge | Primary RGB | Inner Shell Behavior | Outer Shell Behavior | Audio Driven? |
| --- | --- | --- | --- | --- | --- |
| `idle` | 待机 · 麦克风关闭 | `#7d8fa3` | Stable calm anchor, `r=0.78` | Tight gentle drift, `r=0.95` | No (`0.00`) |
| `recording` | 录音中 · 松手识别 | `#38d9c0` | Stable calm anchor | Real-time mic RMS + 3-band FFT + F0 pitch | **Yes (Mic PCM)** |
| `transcribing` | 识别中 · 离线转写 | `#4f9cf9` | Steady inner core | Ordered orbital scan ripple | No (`0.00`) |
| `waiting` | 等待回复 · 静音基线 | `#34d399` | Soft steady glow | Slow meditative drift, **zero wave** | **Strictly No (`0.00`)** |
| `speaking` | 播报中 · 可打断 | `#a78bfa` | Stable calm anchor | Real-time Breeze PCM RMS + bands + F0 | **Yes (TTS PCM)** |
| `stopped` | 已停播 · 未取消任务 | `#d6a354` | Still damped core | Immediately zeroed (`<=100ms`) | **Snapped `0.00`** |
| `error` | 异常 · 请查看提示 | `#f06565` | Still alert core | Slow damped alert ring | **Snapped `0.00`** |

## 3. Dual-Layer 3D Sphere Specification
- Outer shell: `3200` Fibonacci sphere points (`radius = 1.00`), stride-decimated to `1/2` at `<=180px` and `1/4` at `<=110px`.
- Inner shell: `1200` Fibonacci sphere points (`radius = 0.78`), visually stable anchor (displacement scaled to `<=12%` of outer shell).
- Depth sorting (`z` back-to-front) with depth-shaded alpha and radius.
- Center radial core glow: single lightweight radial gradient behind the point cloud (never per-particle `shadowBlur`).
- Reduced Motion (`prefers-reduced-motion` or explicit toggle): disables orbital spin and turbulence, keeps crisp dual-ring silhouette and clean numeric/bar level feedback.
- Hidden / minimized window (`document.visibilityState === 'hidden'`): pauses `requestAnimationFrame` immediately.

## 4. Layout & Responsive Geometry
- Default standalone desktop window: `460 × 740` (freely resizable & draggable).
- Narrow minimum layout: `320px` width and `200%` zoom — header collapses compactly, orb scales smoothly via `clamp(160px, 52vw, 270px)`, action buttons wrap cleanly with `>=36px` hit targets, zero horizontal scrollbar.
- Single-turn focused workspace:
  1. Compact top bar: app title, Breeze health dot, Reduced Motion toggle, Presets drawer toggle.
  2. Center hero stage: dual-layer particle orb canvas + state pill (icon + label + turn/gen tag) + real-time audio meter (source label + RMS + pitch/Hz when voiced).
  3. Current-turn card (NO chat history panel): 转写 / 回执与状态 / 结果 + inline error & recovery actions when needed.
  4. Explicit privacy & control footer: locally persisted 普通对话／仅本地指令 toggle and per-turn text review + Hold-to-Talk (`F8`) primary button + Stop Local Audio (`Esc`) secondary button.
- Slide-over Presets drawer (`max-width: 100%`, responsive): preset list, CRUD form exposing ONLY verified Breeze HTTP parameters (`instruction`, `voice_id`, `cfg_scale`, `seed`, plus collapsible advanced sampling `temperature`, `top_k`, `top_p`, `repetition_penalty`, `split_chars`, `max_new_tokens`), and one-click Audition (`试听`).

## 5. Typography & Accessibility
- UI font stack: `"Inter", "Segoe UI Variable", "Segoe UI", "Microsoft YaHei UI", system-ui, sans-serif`.
- Numeric / telemetry font: `"JetBrains Mono", "Cascadia Mono", Consolas, monospace` with `font-variant-numeric: tabular-nums`.
- Full keyboard accessibility (`Tab`, `Enter`, `Space`, `F8`, `Esc`) with high-contrast `:focus-visible` ring (`#60a5fa`).

import { createDualLayerSphere } from '/static/sphere.js';
import { createPcmAudioPlayer } from '/static/audio-player.js';
import { bindVisualMemory } from '/static/visual-memory.js';

const STATE_META = {
  idle: {
    label: '轻按 F8，随时交谈',
    sourceLabel: '静音基线',
    color: '#7d8fa3',
    rgb: '125, 143, 163',
    glow: 0.18,
    icon: '<svg class="ico" viewBox="0 0 16 16"><circle cx="8" cy="8" r="2.6" fill="currentColor"/><circle cx="8" cy="8" r="5.6" fill="none" stroke="currentColor" stroke-width="1.2" opacity="0.45"/></svg>',
  },
  recording: {
    label: '正在聆听…',
    sourceLabel: '麦克风输入',
    color: '#38d9c0',
    rgb: '56, 217, 192',
    glow: 0.34,
    icon: '<svg class="ico" viewBox="0 0 16 16"><rect x="5.5" y="2" width="5" height="8" rx="2.5" fill="currentColor"/><path d="M3.5 7.5a4.5 4.5 0 0 0 9 0M8 12v2" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
  },
  transcribing: {
    label: '正在识别语音…',
    sourceLabel: '静音基线',
    color: '#4f9cf9',
    rgb: '79, 156, 249',
    glow: 0.28,
    icon: '<svg class="ico" viewBox="0 0 16 16"><path d="M3 6V3h3m4 0h3v3m0 4v3h-3m-4 0H3v-3m2-2h6" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  },
  waiting: {
    label: '思绪思考中…',
    sourceLabel: '静音基线',
    color: '#34d399',
    rgb: '52, 211, 153',
    glow: 0.28,
    icon: '<svg class="ico" viewBox="0 0 16 16"><circle cx="4" cy="8" r="1.4" fill="currentColor"/><circle cx="8" cy="8" r="1.4" fill="currentColor"/><circle cx="12" cy="8" r="1.4" fill="currentColor"/></svg>',
  },
  speaking: {
    label: '正在回答',
    sourceLabel: 'Breeze 播报',
    color: '#a78bfa',
    rgb: '167, 139, 250',
    glow: 0.36,
    icon: '<svg class="ico" viewBox="0 0 16 16"><path d="M3 6.2h2.6L9 3.5v9L5.6 9.8H3z" fill="currentColor"/><path d="M11.2 5.4a3.6 3.6 0 0 1 0 5.2M13 3.8a5.8 5.8 0 0 1 0 8.4" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>',
  },
  stopped: {
    label: '已轻声暂停',
    sourceLabel: '静音基线',
    color: '#d6a354',
    rgb: '214, 163, 84',
    glow: 0.22,
    icon: '<svg class="ico" viewBox="0 0 16 16"><rect x="4" y="4" width="8" height="8" rx="1.5" fill="currentColor"/></svg>',
  },
  error: {
    label: '需要检查连接',
    sourceLabel: '静音基线',
    color: '#f06565',
    rgb: '240, 101, 101',
    glow: 0.28,
    icon: '<svg class="ico" viewBox="0 0 16 16"><path d="M8 2.4 14 13H2z" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><path d="M8 6.2v3.3M8 11.4v.3" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>',
  },
};

const BACKEND_SHORT_LABELS = {
  orca: 'Orca',
  gemini_native: 'Gemini 原生',
  openai_compat: 'OpenAI SSE',
  ollama: 'Ollama',
};

// DOM refs
const els = {
  breezeDot: document.getElementById('breeze-dot'),
  brandIcon: document.getElementById('brand-icon'),
  breezeStatus: document.getElementById('breeze-status'),
  btnMotionIntensity: document.getElementById('btn-motion-intensity'),
  motionIntensityLabel: document.getElementById('motion-intensity-label'),
  btnReducedMotion: document.getElementById('btn-reduced-motion'),
  btnDemoToggle: document.getElementById('btn-demo-toggle'),
  demoStrip: document.getElementById('demo-strip'),
  btnVortexDemo: document.getElementById('btn-vortex-demo'),
  btnQuickAudition: document.getElementById('btn-quick-audition'),
  btnPresets: document.getElementById('btn-presets'),
  btnThemeToggle: document.getElementById('btn-theme-toggle'),
  themeToggleIcon: document.getElementById('theme-toggle-icon'),
  themeModeCard: document.getElementById('theme-mode-card'),
  themeModeBadge: document.getElementById('theme-mode-badge'),
  themeModeSeg: document.getElementById('theme-mode-seg'),
  btnWhisperSettings: document.getElementById('btn-whisper-settings'),
  whisperMode: document.getElementById('whisper-mode'),
  whisperBackend: document.getElementById('whisper-backend'),
  targetBadge: document.getElementById('target-badge'),
  metaModelBadge: document.getElementById('meta-model-badge'),
  btnConnStatus: document.getElementById('btn-conn-status'),
  connLabel: document.getElementById('conn-label'),
  metaLatencyBadge: document.getElementById('meta-latency-badge'),
  btnGuiTokens: document.getElementById('btn-gui-tokens'),
  guiTokensVal: document.getElementById('gui-tokens-val'),
  taskPill: document.getElementById('task-pill'),
  taskPillText: document.getElementById('task-pill-text'),
  taskPillMeta: document.getElementById('task-pill-meta'),
  btnTaskJump: document.getElementById('btn-task-jump'),
  railLeft: document.getElementById('rail-left'),
  railRight: document.getElementById('rail-right'),
  taskList: document.getElementById('task-list'),
  taskCountBadge: document.getElementById('task-count-badge'),
  liveLog: document.getElementById('live-log'),
  logCountBadge: document.getElementById('log-count-badge'),
  botSwitcher: document.getElementById('bot-switcher'),
  botCountBadge: document.getElementById('bot-count-badge'),
  calMonth: document.getElementById('cal-month'),
  calToday: document.getElementById('cal-today'),
  calGrid: document.getElementById('cal-grid'),
  calSched: document.getElementById('cal-sched'),
  railWfTotal: document.getElementById('rail-wf-total'),
  wfSegEp: document.getElementById('wf-seg-ep'),
  wfSegAsr: document.getElementById('wf-seg-asr'),
  wfSegLlm: document.getElementById('wf-seg-llm'),
  wfSegTts: document.getElementById('wf-seg-tts'),
  wfBarEp: document.getElementById('wf-bar-ep'),
  wfBarAsr: document.getElementById('wf-bar-asr'),
  wfBarLlm: document.getElementById('wf-bar-llm'),
  wfBarTts: document.getElementById('wf-bar-tts'),
  wfValEp: document.getElementById('wf-val-ep'),
  wfValAsr: document.getElementById('wf-val-asr'),
  wfValLlm: document.getElementById('wf-val-llm'),
  wfValTts: document.getElementById('wf-val-tts'),
  engineStateBadge: document.getElementById('engine-state-badge'),
  engineVoiceVal: document.getElementById('engine-voice-val'),
  engineVadVal: document.getElementById('engine-vad-val'),
  railRmsFill: document.getElementById('rail-rms-fill'),
  railMicVal: document.getElementById('rail-mic-val'),
  railBtnFocusOrca: document.getElementById('rail-btn-focus-orca'),
  railBtnStop: document.getElementById('rail-btn-stop'),
  railBtnInterrupt: document.getElementById('rail-btn-interrupt'),
  orbModeToggle: document.getElementById('orb-mode-toggle'),
  orbWrap: document.getElementById('orb-wrap'),
  stageEventBadge: document.getElementById('stage-event-badge'),
  miniOrbBubble: document.getElementById('mini-orb-bubble'),
  miniOrbBubbleText: document.getElementById('mini-orb-bubble-text'),
  miniOrbMenu: document.getElementById('mini-orb-menu'),
  orbMenuRestore: document.getElementById('orb-menu-restore'),
  orbMenuWide: document.getElementById('orb-menu-wide'),
  orbMenuContinuous: document.getElementById('orb-menu-continuous'),
  orbMenuContBadge: document.getElementById('orb-menu-cont-badge'),
  orbMenuStop: document.getElementById('orb-menu-stop'),
  orbMenuExit: document.getElementById('orb-menu-exit'),
  dndPolicyCard: document.getElementById('dnd-policy-card'),
  dndModeBadge: document.getElementById('dnd-mode-badge'),
  drwChkDoNotDisturb: document.getElementById('drw-chk-do-not-disturb'),
  confirmStrip: document.getElementById('confirm-strip'),
  confirmText: document.getElementById('confirm-text'),
  btnCancelChat: document.getElementById('btn-cancel-chat'),
  windowDisambigCard: document.getElementById('window-disambig-card'),
  windowDisambigQuery: document.getElementById('window-disambig-query'),
  windowDisambigList: document.getElementById('window-disambig-list'),
  btnCloseDisambig: document.getElementById('btn-close-disambig'),
  quickTextForm: document.getElementById('quick-text-form'),
  quickTextInput: document.getElementById('quick-text-input'),
  btnSendText: document.getElementById('btn-send-text'),
  drawerTabs: document.getElementById('drawer-tabs'),
  ttsModeSeg: document.getElementById('tts-mode-seg'),
  canvas: document.getElementById('orb-canvas'),
  statePill: document.getElementById('state-pill'),
  stateIcon: document.getElementById('state-icon'),
  stateLabel: document.getElementById('state-label'),
  demoPill: document.getElementById('demo-pill'),
  eq1: document.getElementById('eq-1'),
  eq2: document.getElementById('eq-2'),
  eq3: document.getElementById('eq-3'),
  genTag: document.getElementById('gen-tag'),
  teleSource: document.getElementById('tele-source'),
  teleRmsBar: document.getElementById('tele-rms-bar'),
  teleRms: document.getElementById('tele-rms'),
  bandLow: document.getElementById('band-low'),
  bandMid: document.getElementById('band-mid'),
  bandHigh: document.getElementById('band-high'),
  telePitch: document.getElementById('tele-pitch'),
  turnZone: document.getElementById('turn-zone'),
  turnLines: document.getElementById('turn-lines'),
  statusDetail: document.getElementById('status-detail'),
  turnTranscript: document.getElementById('turn-transcript'),
  turnResult: document.getElementById('turn-result'),
  inlineAlert: document.getElementById('inline-alert'),
  alertText: document.getElementById('alert-text'),
  btnAlertFallbackNative: document.getElementById('btn-alert-fallback-native'),
  btnAlertPresets: document.getElementById('btn-alert-presets'),
  btnRecheckBreeze: document.getElementById('btn-recheck-breeze'),
  btnConfirmChat: document.getElementById('btn-confirm-chat'),
  btnRedetectMic: document.getElementById('btn-redetect-mic'),
  btnDismissAlert: document.getElementById('btn-dismiss-alert'),
  chatPolicyCard: document.getElementById('chat-policy-card'),
  chatModeBadge: document.getElementById('chat-mode-badge'),
  ordinarySendRule: document.getElementById('ordinary-send-rule'),
  chkAllowChat: document.getElementById('chk-allow-chat'),
  continuousPolicyRow: document.getElementById('continuous-policy-row'),
  chkContinuousMode: document.getElementById('chk-continuous-mode'),
  continuousModeBadge: document.getElementById('continuous-mode-badge'),
  selChatBackend: document.getElementById('sel-chat-backend'),
  btnBackendConfig: document.getElementById('btn-backend-config'),
  backendConfigPanel: document.getElementById('backend-config-panel'),
  fBackendBaseUrl: document.getElementById('f-backend-base-url'),
  fBackendModel: document.getElementById('f-backend-model'),
  wrapBackendApiKey: document.getElementById('wrap-backend-api-key'),
  fBackendApiKey: document.getElementById('f-backend-api-key'),
  backendConfigMsg: document.getElementById('backend-config-msg'),
  btnSaveBackendConfig: document.getElementById('btn-save-backend-config'),
  // Drawer Tab 2 & Tab 3 controls (bidirectionally synced)
  drwChkAllowChat: document.getElementById('drw-chk-allow-chat'),
  drwChatModeBadge: document.getElementById('drw-chat-mode-badge'),
  drwChkContinuousMode: document.getElementById('drw-chk-continuous-mode'),
  drwRngSilenceS: document.getElementById('drw-rng-silence-s'),
  pauseToleranceBadge: document.getElementById('pause-tolerance-badge'),
  smartTurnCard: document.getElementById('smart-turn-card'),
  smartTurnBadge: document.getElementById('smart-turn-badge'),
  smartTurnDesc: document.getElementById('smart-turn-desc'),
  drwChkSmartTurn: document.getElementById('drw-chk-smart-turn'),
  hotwordsCard: document.getElementById('hotwords-card'),
  hotwordsBadge: document.getElementById('hotwords-badge'),
  drwChkHotwords: document.getElementById('drw-chk-hotwords'),
  drwFHotwordsRules: document.getElementById('drw-f-hotwords-rules'),
  drwHotwordsMsg: document.getElementById('drw-hotwords-msg'),
  drwBtnSaveHotwords: document.getElementById('drw-btn-save-hotwords'),
  // v41 Audio Purifier & Owner Voiceprint Gate
  audioPurifierCard: document.getElementById('audio-purifier-card'),
  audioPurifierBadge: document.getElementById('audio-purifier-badge'),
  drwChkApAec: document.getElementById('drw-chk-ap-aec'),
  drwChkApNs: document.getElementById('drw-chk-ap-ns'),
  drwChkApVoiceprint: document.getElementById('drw-chk-ap-voiceprint'),
  apThresholdVal: document.getElementById('ap-threshold-val'),
  apThresholdSeg: document.getElementById('ap-threshold-seg'),
  apThresholdBtns: Array.from(document.querySelectorAll('.ap-thresh-btn[data-ap-threshold]')),
  apEnrollCountdown: document.getElementById('ap-enroll-countdown'),
  apEnrollCountdownText: document.getElementById('ap-enroll-countdown-text'),
  drwBtnApEnroll: document.getElementById('drw-btn-ap-enroll'),
  drwBtnApClear: document.getElementById('drw-btn-ap-clear'),
  audioPurifierStatusBar: document.getElementById('audio-purifier-status-bar'),
  audioPurifierStatusText: document.getElementById('audio-purifier-status-text'),
  latencyWindowBadge: document.getElementById('latency-window-badge'),
  latLastEndpoint: document.getElementById('lat-last-endpoint'),
  latAvgEndpoint: document.getElementById('lat-avg-endpoint'),
  latLastAsr: document.getElementById('lat-last-asr'),
  latAvgAsr: document.getElementById('lat-avg-asr'),
  latLastBackend: document.getElementById('lat-last-backend'),
  latAvgBackend: document.getElementById('lat-avg-backend'),
  latLastTts: document.getElementById('lat-last-tts'),
  latAvgTts: document.getElementById('lat-avg-tts'),
  latLastTotal: document.getElementById('lat-last-total'),
  latAvgTotal: document.getElementById('lat-avg-total'),
  latSmartTurnStatus: document.getElementById('lat-smart-turn-status'),
  thinkingFillerCard: document.getElementById('thinking-filler-card'),
  thinkingFillerBadge: document.getElementById('thinking-filler-badge'),
  thinkingFillerDesc: document.getElementById('thinking-filler-desc'),
  drwChkThinkingFiller: document.getElementById('drw-chk-thinking-filler'),
  drwSelChatBackend: document.getElementById('drw-sel-chat-backend'),
  drwBtnBackendConfig: document.getElementById('drw-btn-backend-config'),
  drwBackendConfigPanel: document.getElementById('drw-backend-config-panel'),
  drwFBackendBaseUrl: document.getElementById('drw-f-backend-base-url'),
  drwFBackendModel: document.getElementById('drw-f-backend-model'),
  drwWrapBackendApiKey: document.getElementById('drw-wrap-backend-api-key'),
  drwFBackendApiKey: document.getElementById('drw-f-backend-api-key'),
  drwBackendConfigMsg: document.getElementById('drw-backend-config-msg'),
  drwBtnSaveBackendConfig: document.getElementById('drw-btn-save-backend-config'),
  drwOrcaTargetCard: document.getElementById('drw-orca-target-card'),
  drwOrcaModeChip: document.getElementById('drw-orca-mode-chip'),
  drwBtnRefreshTargets: document.getElementById('drw-btn-refresh-targets'),
  drwSelOrcaTarget: document.getElementById('drw-sel-orca-target'),
  drwOrcaTargetHint: document.getElementById('drw-orca-target-hint'),
  dualBrainCard: document.getElementById('dual-brain-card'),
  dualBrainBadge: document.getElementById('dual-brain-badge'),
  dualBrainHint: document.getElementById('dual-brain-hint'),
  drwChkDualBrain: document.getElementById('drw-chk-dual-brain'),
  drwDualBrainConfig: document.getElementById('drw-dual-brain-config'),
  drwDecisionRouterBadge: document.getElementById('drw-decision-router-badge'),
  drwSelDecisionRouter: document.getElementById('drw-sel-decision-router'),
  drwFDecisionTimeout: document.getElementById('drw-f-decision-timeout'),
  drwWrapDecisionOllama: document.getElementById('drw-wrap-decision-ollama'),
  drwFDecisionOllamaUrl: document.getElementById('drw-f-decision-ollama-url'),
  drwFDecisionOllamaModel: document.getElementById('drw-f-decision-ollama-model'),
  drwWrapDecisionJev: document.getElementById('drw-wrap-decision-jev'),
  drwFDecisionJevUrl: document.getElementById('drw-f-decision-jev-url'),
  drwFDecisionJevKeyEnv: document.getElementById('drw-f-decision-jev-key-env'),
  drwBtnApplyRecommendedFast: document.getElementById('drw-btn-apply-recommended-fast'),
  drwSelFastBackend: document.getElementById('drw-sel-fast-backend'),
  drwFFastModel: document.getElementById('drw-f-fast-model'),
  drwFFastBaseUrl: document.getElementById('drw-f-fast-base-url'),
  drwWrapFastThinking: document.getElementById('drw-wrap-fast-thinking'),
  drwSelFastThinkingLevel: document.getElementById('drw-sel-fast-thinking-level'),
  drwFFastThinkingBudget: document.getElementById('drw-f-fast-thinking-budget'),
  drwWrapFastReasoning: document.getElementById('drw-wrap-fast-reasoning'),
  drwSelFastReasoningEffort: document.getElementById('drw-sel-fast-reasoning-effort'),
  drwSelFastEnableThinking: document.getElementById('drw-sel-fast-enable-thinking'),
  drwWrapFastApiKeyEnv: document.getElementById('drw-wrap-fast-api-key-env'),
  drwFFastApiKeyEnv: document.getElementById('drw-f-fast-api-key-env'),
  drwWrapFastApiKey: document.getElementById('drw-wrap-fast-api-key'),
  drwFFastApiKey: document.getElementById('drw-f-fast-api-key'),
  drwFallbackDetails: document.getElementById('drw-fallback-details'),
  drwFallbackBadge: document.getElementById('drw-fallback-badge'),
  drwSelFallbackBackend: document.getElementById('drw-sel-fallback-backend'),
  drwFFallbackModel: document.getElementById('drw-f-fallback-model'),
  drwFFallbackBaseUrl: document.getElementById('drw-f-fallback-base-url'),
  drwSelFallbackReasoningEffort: document.getElementById('drw-sel-fallback-reasoning-effort'),
  drwSelFallbackEnableThinking: document.getElementById('drw-sel-fallback-enable-thinking'),
  drwWrapFallbackApiKeyEnv: document.getElementById('drw-wrap-fallback-api-key-env'),
  drwFFallbackApiKeyEnv: document.getElementById('drw-f-fallback-api-key-env'),
  drwWrapFallbackApiKey: document.getElementById('drw-wrap-fallback-api-key'),
  drwFFallbackApiKey: document.getElementById('drw-f-fallback-api-key'),
  drwDualBrainMsg: document.getElementById('drw-dual-brain-msg'),
  drwBtnSaveDualBrain: document.getElementById('drw-btn-save-dual-brain'),
  drwBtnRedetectMic: document.getElementById('drw-btn-redetect-mic'),
  drwChkMotionStrong: document.getElementById('drw-chk-motion-strong'),
  drwChkReducedMotion: document.getElementById('drw-chk-reduced-motion'),
  drwBtnVortexDemo: document.getElementById('drw-btn-vortex-demo'),
  drwBtnQuickAudition: document.getElementById('drw-btn-quick-audition'),
  compatHooks: document.getElementById('compat-hooks'),
  // Dock controls
  btnPtt: document.getElementById('btn-ptt'),
  pttText: document.getElementById('ptt-text'),
  pttKbd: document.getElementById('ptt-kbd'),
  btnStop: document.getElementById('btn-stop'),
  activePresetPill: document.getElementById('active-preset-pill'),
  drawerBackdrop: document.getElementById('drawer-backdrop'),
  drawer: document.getElementById('presets-drawer'),
  btnCloseDrawer: document.getElementById('btn-close-drawer'),
  presetList: document.getElementById('preset-list'),
  btnNewPreset: document.getElementById('btn-new-preset'),
  presetForm: document.getElementById('preset-form'),
  fName: document.getElementById('f-name'),
  fInstruction: document.getElementById('f-instruction'),
  fVoiceId: document.getElementById('f-voice-id'),
  voiceIdStatus: document.getElementById('voice-id-status'),
  btnRefreshVoices: document.getElementById('btn-refresh-voices'),
  voiceLibraryError: document.getElementById('voice-library-error'),
  voiceLibraryErrorText: document.getElementById('voice-library-error-text'),
  btnRetryVoices: document.getElementById('btn-retry-voices'),
  voiceLibraryMeta: document.getElementById('voice-library-meta'),
  voiceLibraryList: document.getElementById('voice-library-list'),
  fCfg: document.getElementById('f-cfg'),
  fSeed: document.getElementById('f-seed'),
  fTemp: document.getElementById('f-temp'),
  fTopk: document.getElementById('f-topk'),
  fTopp: document.getElementById('f-topp'),
  fRep: document.getElementById('f-rep'),
  fSplit: document.getElementById('f-split'),
  fMaxtok: document.getElementById('f-maxtok'),
  fSample: document.getElementById('f-sample'),
  presetFormMsg: document.getElementById('preset-form-msg'),
  btnAudition: document.getElementById('btn-audition'),
  btnDeletePreset: document.getElementById('btn-delete-preset'),
  ttsModeCard: document.getElementById('tts-mode-card'),
  ttsModeBadge: document.getElementById('tts-mode-badge'),
  btnTtsModeFast: document.getElementById('btn-tts-mode-fast'),
  btnTtsModeExpressive: document.getElementById('btn-tts-mode-expressive'),
  voiceEngineCard: document.getElementById('voice-engine-card'),
  voiceEngineBadge: document.getElementById('voice-engine-badge'),
  voiceEngineSeg: document.getElementById('voice-engine-seg'),
  btnEngineLocal: document.getElementById('btn-engine-local'),
  btnEngineGeminiLive: document.getElementById('btn-engine-gemini-live'),
  voiceEngineHint: document.getElementById('voice-engine-hint'),
  drwGeminiLivePanel: document.getElementById('drw-gemini-live-panel'),
  drwLiveVoiceOutputBox: document.getElementById('drw-live-voice-output-box'),
  drwLiveVoiceOutputBadge: document.getElementById('drw-live-voice-output-badge'),
  liveVoiceOutputSeg: document.getElementById('live-voice-output-seg'),
  btnLiveOutputNative: document.getElementById('btn-live-output-native'),
  btnLiveOutputBreeze: document.getElementById('btn-live-output-breeze'),
  drwLiveNativeVoiceRow: document.getElementById('drw-live-native-voice-row'),
  drwLiveBreezeVoiceRow: document.getElementById('drw-live-breeze-voice-row'),
  drwLiveAdvDetails: document.getElementById('drw-live-adv-details'),
  drwVoiceAdvDetails: document.getElementById('drw-voice-adv-details'),
  drwControlAdvDetails: document.getElementById('drw-control-adv-details'),
  drwDevDiagDetails: document.getElementById('drw-dev-diag-details'),
  drwSelLiveBreezeVoice: document.getElementById('drw-sel-live-breeze-voice'),
  drwBtnLiveBreezeAudition: document.getElementById('drw-btn-live-breeze-audition'),
  drwLiveBreezeVoiceName: document.getElementById('drw-live-breeze-voice-name'),
  drwLiveBreezeFallbackBar: document.getElementById('drw-live-breeze-fallback-bar'),
  drwLiveBreezeFallbackText: document.getElementById('drw-live-breeze-fallback-text'),
  drwBtnLiveFallbackNative: document.getElementById('drw-btn-live-fallback-native'),
  drwLiveConnBadge: document.getElementById('drw-live-conn-badge'),
  userHabitsCard: document.getElementById('user-habits-card'),
  drwUserHabitsDetails: document.getElementById('drw-user-habits-details'),
  userHabitsBadge: document.getElementById('user-habits-badge'),
  drwHabitsIntentsList: document.getElementById('drw-habits-intents-list'),
  drwHabitsNotesList: document.getElementById('drw-habits-notes-list'),
  drwFHabitNoteApp: document.getElementById('drw-f-habit-note-app'),
  drwFHabitNoteText: document.getElementById('drw-f-habit-note-text'),
  drwChkAppNotes: document.getElementById('drw-chk-app-notes'),
  drwBtnAddHabitNote: document.getElementById('drw-btn-add-habit-note'),
  drwHabitsMsg: document.getElementById('drw-habits-msg'),
  drwBtnResetHabits: document.getElementById('drw-btn-reset-habits'),
  drwBtnClearHabits: document.getElementById('drw-btn-clear-habits'),
  drwBtnRefreshLiveModels: document.getElementById('drw-btn-refresh-live-models'),
  drwSelLiveModelPreset: document.getElementById('drw-sel-live-model-preset'),
  drwFLiveModel: document.getElementById('drw-f-live-model'),
  drwSelLiveVoice: document.getElementById('drw-sel-live-voice'),
  drwSelLiveThinking: document.getElementById('drw-sel-live-thinking'),
  drwFLiveApiKeyEnv: document.getElementById('drw-f-live-api-key-env'),
  drwFLiveApiKey: document.getElementById('drw-f-live-api-key'),
  drwLiveConfigMsg: document.getElementById('drw-live-config-msg'),
  drwBtnSaveGeminiLive: document.getElementById('drw-btn-save-gemini-live'),
  desktopControlCard: document.getElementById('desktop-control-card'),
  desktopControlBadge: document.getElementById('desktop-control-badge'),
  drwChkDesktopControl: document.getElementById('drw-chk-desktop-control'),
  drwChkDesktopConfirmHighRisk: document.getElementById('drw-chk-desktop-confirm-high-risk'),
  drwChkSpeculativeEarlyAct: document.getElementById('drw-chk-speculative-early-act'),
  drwSpeculativeHitsBadge: document.getElementById('drw-speculative-hits-badge'),
  drwGuiEngineBox: document.getElementById('drw-gui-engine-box'),
  drwGuiProviderBadge: document.getElementById('drw-gui-provider-badge'),
  drwSelGuiProvider: document.getElementById('drw-sel-gui-provider'),
  drwGuiGeminiPanel: document.getElementById('drw-gui-gemini-panel'),
  drwGuiOpenaiPanel: document.getElementById('drw-gui-openai-panel'),
  drwGuiOpenaiAdvPanel: document.getElementById('drw-gui-openai-adv-panel'),
  drwSelGuiModel: document.getElementById('drw-sel-gui-model'),
  drwFGuiOpenaiBaseUrl: document.getElementById('drw-f-gui-openai-base-url'),
  drwSelGuiOpenaiModelPreset: document.getElementById('drw-sel-gui-openai-model-preset'),
  drwFGuiOpenaiModel: document.getElementById('drw-f-gui-openai-model'),
  drwSelGuiEffort: document.getElementById('drw-sel-gui-effort'),
  drwSelGuiApiFormat: document.getElementById('drw-sel-gui-api-format'),
  drwSelGuiServiceTier: document.getElementById('drw-sel-gui-service-tier'),
  drwFGuiOpenaiKeyEnv: document.getElementById('drw-f-gui-openai-key-env'),
  drwFGuiOpenaiKey: document.getElementById('drw-f-gui-openai-key'),
  drwBtnSaveGuiEngine: document.getElementById('drw-btn-save-gui-engine'),
  drwBtnTestGuiModel: document.getElementById('drw-btn-test-gui-model'),
  drwGuiTestMsg: document.getElementById('drw-gui-test-msg'),
  drwBtnDesktopEmergencyStop: document.getElementById('drw-btn-desktop-emergency-stop'),
  desktopActionStatusBar: document.getElementById('desktop-action-status-bar'),
  desktopActionStatusText: document.getElementById('desktop-action-status-text'),
  drwGuiTokenBar: document.getElementById('drw-gui-token-bar'),
  drwGuiTokenSummary: document.getElementById('drw-gui-token-summary'),
  drwBtnResetGuiTokens: document.getElementById('drw-btn-reset-gui-tokens'),
  btnScreenVision: document.getElementById('btn-screen-vision'),
  orbVisionIndicator: document.getElementById('orb-vision-indicator'),
  orbMenuScreenWatch: document.getElementById('orb-menu-screen-watch'),
  orbMenuWatchLabel: document.getElementById('orb-menu-watch-label'),
  orbMenuWatchBadge: document.getElementById('orb-menu-watch-badge'),
  orbMenuLookOnce: document.getElementById('orb-menu-look-once'),
  orbMenuLookBadge: document.getElementById('orb-menu-look-badge'),
  screenVisionCard: document.getElementById('screen-vision-card'),
  screenVisionBadge: document.getElementById('screen-vision-badge'),
  drwChkScreenVision: document.getElementById('drw-chk-screen-vision'),
  drwChkScreenWatch: document.getElementById('drw-chk-screen-watch'),
  drwSelScreenScope: document.getElementById('drw-sel-screen-scope'),
  drwBtnCaptureScreenOnce: document.getElementById('drw-btn-capture-screen-once'),
  screenVisionFramesMeta: document.getElementById('screen-vision-frames-meta'),
  screenVisionStatusBar: document.getElementById('screen-vision-status-bar'),
  screenVisionStatusText: document.getElementById('screen-vision-status-text'),
};

// App state
let ws = null;
let currentGeneration = 0;
let currentState = 'idle';
let currentPhase = '';
let lastRoute = '';
let lastReasonCode = '';
let backendVersion = 0;
let voiceEngineMode = 'local_dual_brain';
let geminiLiveState = null;
let geminiLiveDirty = false;
let liveVoiceOutputMode = 'gemini_native';
let liveInterruptedCount = 0;
let liveBreezeDegradedCount = 0;
let userHabitsState = null;
let desktopControlState = null;
let guiEngineDirty = false;
let desktopActionEventsCount = 0;
let lastDesktopActionEvent = null;
let pendingWindowDisambiguation = null;
let windowDisambigExpireTimer = null;
let screenVisionState = null;
const visualMemory = bindVisualMemory(() => {
  openDrawer('chat');
  els.screenVisionCard?.scrollIntoView({ block: 'nearest' });
});
let screenVisionEventsCount = 0;
let lastScreenVisionEvent = null;
let audioPurifierState = null;
let audioPurifierEventsCount = 0;
let lastAudioPurifierEvent = null;
let lastGlassesWatching = null;
let lastQuickPeekTriggerMs = 0;
let sessionResumptionState = null;
let asrWarmedUp = false;
let asrWarmupMs = null;
let autoSendOnRelease = false;
let continuousMode = false;
let continuousState = 'off';
let continuousBargeInStage = '';
let continuousConfig = null;
let smartTurnState = null;
let hotwordsState = null;
let lastTurnLatency = null;
let latencyProfilerState = null;
let hotwordsDirty = false;
let windowHandoffState = {
  enabled: true,
  do_not_disturb: false,
  dnd_suppressed_switch_count: 0,
  real_os_switch_enabled: false,
  current_focus: 'parasite',
  switch_to_orca_count: 0,
  restore_parasite_count: 0,
  last_deliverable: null,
};
let doNotDisturb = false;
let lastDeliverableNotice = null;
let miniOrbBubbleVisible = false;
let miniOrbBubbleText = '';
let miniOrbBubbleFadeTimer = null;
const MINI_ORB_BUBBLE_FADE_MS = 2500;
let lastWindowHandoffEvent = null;
let thinkingFillerState = null;
let fillerEventsCount = 0;
let lastFillerPhrase = '';
let lastFillerIntent = '';
let ttsGenerationMode = { mode: 'fast', label: '流畅极速 (1.0)', cfg_scale: 1.0, voice_id: '' };
let progressCompanionConfig = null;
let taskProgressState = null;
let milestoneEventsCount = 0;
let lastMilestonePhrase = '';
let bargeInCount = 0;
let lastBargeInStage = '';
let abortedStreamCount = 0;
let chatBackend = 'orca';
let chatBackendsSupported = ['orca', 'openai_compat', 'ollama'];
let chatBackendConfig = null;
let dualBrainState = null;
let dualBrainBgEventsCount = 0;
let dualBrainDirty = false;
let orcaTarget = null;
let orcaTargets = [];
let orcaCommandMode = false;
let orcaTargetsDiscoveryOk = false;
let orcaTargetsError = '';
let targetsRefreshing = false;
let orcaAutomations = { ok: true, source: 'pending', items: [], count: 0, enabled_count: 0 };
let taskQueue = [];
let sessionLog = [];
let stageEventTimer = null;
const pttWaveBars = Array.from(document.querySelectorAll('.ptt-wave i'));
let pendingConfirmHighRisk = false;
let releasedCapture = false;
let heldBy = null; // 'f8' | 'global-f8' | 'pointer' | 'ptt-space' | 'ptt-enter' | null
let lastCaptureSource = null;
let activeHotkeySeq = null;
const completedHotkeySeqs = new Set();
let dedupedLocalF8Events = 0;
let demoActive = false;
let demoRecordingPhase = 0;
let demoTimer = null;
let demoStartedSpeakingMs = 0;
let pendingPlayback = null;
let latestMicMetrics = zeroMetrics();
let presetsSnapshot = { active_id: '', presets: [] };
let activeVoiceCheck = null;
let editingPresetId = null; // null => creating new
let desiredVoiceId = null; // null => not yet initialized from persisted preset; '' => explicitly cleared
let breezeVoices = [];
let voicesLoadedOnce = false;
let voicesFetchError = '';
let voicesLoading = false;
let activeAlertType = '';
let chatConfirmationTimer;
let drawerOpenerEl = null;
let auditionInFlight = false;
let sentWsCommands = [];
let sentWsSeq = 0;
let droppedStaleStateEvents = 0;
let lastStateTransitionMs = 0;
let firstVisualResponseMs = 0;
let lastAudioCallbackMs = 0;

function zeroMetrics() {
  return { active: false, rms: 0, level: 0, db: -96, low: 0, mid: 0, high: 0, pitch_hz: 0, pitch_norm: 0, voiced: 0 };
}

function isMeaningfulText(val) {
  const s = (val || '').trim();
  return Boolean(s && s !== '—');
}

function syncTurnVisibility() {
  const hasUser = isMeaningfulText(els.turnTranscript.textContent);
  const hasReply = isMeaningfulText(els.turnResult.textContent);
  els.turnTranscript.classList.toggle('is-empty', !hasUser);
  els.turnResult.classList.toggle('is-empty', !hasReply);
  const hasAny = hasUser || hasReply;
  if (els.turnLines) els.turnLines.hidden = !hasAny;
  els.turnZone?.classList.toggle('has-turn', hasAny || !els.inlineAlert.hidden);
}

// Visual-only synthetic signal: no PCM, AudioContext, or network request.
function sampleDemoSpeech() {
  const seconds = Math.max(0, (performance.now() - demoStartedSpeakingMs) / 1000);
  const gate = Math.min(1, seconds * 8, Math.max(0, (2.4 - seconds) * 8));
  const level = gate * (0.14 + 0.52 * Math.pow(Math.sin(seconds * 7.1), 2));
  return { level, low: level * 0.58, mid: level * 0.76, high: level * 0.28, pitch_hz: 0, voiced: 0 };
}

const player = createPcmAudioPlayer({
  onPlaybackStart: (_gen, nowMs) => {
    lastAudioCallbackMs = nowMs;
  },
  onFirstAudioScheduled: (gen, timing) => {
    sendWs({
      type: 'playback_first_audio',
      generation: gen,
      client_playback_delay_ms: timing?.clientPlaybackDelayMs ?? null,
      prebuffer_wait_ms: timing?.prebufferWaitMs ?? null,
    });
  },
  onPlaybackDrained: (gen) => {
    sendWs({ type: 'playback_finished', generation: gen });
  },
});

const sphere = createDualLayerSphere(els.canvas, {
  getAudioMetrics: (state) => {
    if (demoActive) {
      if (state === 'speaking') return sampleDemoSpeech();
      if (state === 'recording') {
        demoRecordingPhase += 0.08;
        const lv = 0.25 + Math.abs(Math.sin(demoRecordingPhase)) * 0.45;
        return {
          active: true,
          rms: lv * 0.25,
          level: lv,
          low: lv * 0.85,
          mid: lv * 0.72,
          high: lv * 0.45,
          pitch_hz: 185 + Math.sin(demoRecordingPhase * 0.7) * 35,
          pitch_norm: 0.42 + Math.sin(demoRecordingPhase * 0.7) * 0.14,
          voiced: 0.8,
        };
      }
      return zeroMetrics();
    }
    if (state === 'recording') {
      return latestMicMetrics;
    }
    if (state === 'speaking') {
      const m = player.samplePlaybackMetrics();
      if (m.active && !firstVisualResponseMs && lastAudioCallbackMs) {
        firstVisualResponseMs = performance.now();
      }
      return m;
    }
    return zeroMetrics();
  },
});

// ── Gooey Liquid Ink-Drop Segmented Slider Controller (SVG filter strictly isolated to .goo-layer) ──
function syncLiquidSlider(container, activeBtn, animate = true) {
  if (!container || !activeBtn) return;
  const layer = container.querySelector('.goo-layer');
  if (!layer) return;
  const lead = layer.querySelector('.goo-lead');
  const mid = layer.querySelector('.goo-mid');
  const trail = layer.querySelector('.goo-trail');
  if (!lead || !mid || !trail) return;

  const w = activeBtn.offsetWidth;
  const x = activeBtn.offsetLeft;
  if (!w) return;

  layer.classList.toggle('no-anim', !animate || sphere.getReducedMotion());
  for (const drop of [lead, mid, trail]) {
    drop.style.width = `${w}px`;
    drop.style.transform = `translate3d(${x}px, 0, 0)`;
  }
}

function syncOrbModeUi(mode, animate = true) {
  if (!els.orbModeToggle) return;
  els.orbModeToggle.dataset.mode = mode;
  document.documentElement.dataset.orbMode = mode;
  let activeBtn = null;
  for (const btn of els.orbModeToggle.querySelectorAll('[data-orb-mode]')) {
    const on = btn.dataset.orbMode === mode;
    btn.classList.toggle('on', on);
    btn.setAttribute('aria-selected', String(on));
    if (on) activeBtn = btn;
  }
  syncLiquidSlider(els.orbModeToggle, activeBtn, animate);
}

function flashStageEvent(msg) {
  if (!els.stageEventBadge || !msg) return;
  els.stageEventBadge.textContent = msg;
  els.stageEventBadge.classList.add('show');
  clearTimeout(stageEventTimer);
  stageEventTimer = setTimeout(() => els.stageEventBadge?.classList.remove('show'), 1280);
}

function triggerInterruptMicroReaction() {
  sphere.triggerInterrupt();
  const mode = sphere.getOrbMode();
  const note = mode === 'face'
    ? '⚡ 打断微反应 · 竖眼骤睁一缩'
    : mode === 'ring'
      ? '⚡ 打断微反应 · 光环急停收缩'
      : '⚡ 打断微反应 · 粒子向心归零';
  flashStageEvent(note);
}

function syncAllLiquidSliders(animate = false) {
  if (els.orbModeToggle) {
    const activeOrb = els.orbModeToggle.querySelector('[data-orb-mode].on');
    if (activeOrb) syncLiquidSlider(els.orbModeToggle, activeOrb, animate);
  }
  if (els.drawer && !els.drawer.hidden) {
    const activeTab = els.drawerTabs?.querySelector('.d-tab.active');
    if (activeTab) syncLiquidSlider(els.drawerTabs, activeTab, animate);
    const activeTts = els.ttsModeSeg?.querySelector('.tts-mode-btn.active');
    if (activeTts) syncLiquidSlider(els.ttsModeSeg, activeTts, animate);
    const activeEngine = els.voiceEngineSeg?.querySelector('.voice-engine-btn.active');
    if (activeEngine) syncLiquidSlider(els.voiceEngineSeg, activeEngine, animate);
    if (els.liveVoiceOutputSeg && els.drwGeminiLivePanel && !els.drwGeminiLivePanel.hidden) {
      const activeLiveOut = els.liveVoiceOutputSeg.querySelector('.live-voice-output-btn.active');
      if (activeLiveOut) syncLiquidSlider(els.liveVoiceOutputSeg, activeLiveOut, animate);
    }
    const activeTheme = els.themeModeSeg?.querySelector('.theme-mode-btn.active');
    if (activeTheme) syncLiquidSlider(els.themeModeSeg, activeTheme, animate);
  }
}

// ── Tri-State Theme Controller (light / dark / system + live prefers-color-scheme + localStorage) ──
const THEME_STORAGE_KEY = 'parasite_theme_v1';
const THEME_CYCLE_ORDER = ['dark', 'light', 'system'];
const THEME_ICONS = {
  light: '<circle cx="8" cy="8" r="3.1" /><path d="M8 1.6v1.6M8 12.8v1.6M1.6 8h1.6M12.8 8h1.6M3.5 3.5l1.1 1.1M11.4 11.4l1.1 1.1M12.5 3.5l-1.1 1.1M4.6 11.4l-1.1 1.1" />',
  dark: '<path d="M12.6 10.2A5.3 5.3 0 0 1 5.8 3.4a5.3 5.3 0 1 0 6.8 6.8z" />',
  system: '<circle cx="8" cy="8" r="5.4" /><path d="M8 2.6v10.8a5.4 5.4 0 0 1 0-10.8z" fill="currentColor" stroke="none" />',
};
const THEME_LABELS = {
  light: '白天',
  dark: '黑夜',
  system: '跟随系统',
};
const colorSchemeMq = window.matchMedia ? window.matchMedia('(prefers-color-scheme: light)') : null;

function normalizeThemePref(raw) {
  return raw === 'light' || raw === 'dark' || raw === 'system' ? raw : 'dark';
}

function resolveEffectiveTheme(pref) {
  if (pref === 'light') return 'light';
  if (pref === 'dark') return 'dark';
  return colorSchemeMq && colorSchemeMq.matches ? 'light' : 'dark';
}

let themePreference = 'dark';
try {
  themePreference = normalizeThemePref(localStorage.getItem(THEME_STORAGE_KEY));
} catch {}
let resolvedTheme = resolveEffectiveTheme(themePreference);

function applyThemePreference(pref, { persist = true, animate = true } = {}) {
  const nextPref = normalizeThemePref(pref);
  const nextResolved = resolveEffectiveTheme(nextPref);
  themePreference = nextPref;
  resolvedTheme = nextResolved;

  document.documentElement.dataset.themePref = nextPref;
  document.documentElement.dataset.theme = nextResolved;
  if (persist) {
    try {
      localStorage.setItem(THEME_STORAGE_KEY, nextPref);
    } catch {}
  }

  sphere.setTheme(nextResolved);

  const nextIdx = (THEME_CYCLE_ORDER.indexOf(nextPref) + 1) % THEME_CYCLE_ORDER.length;
  const nextCycleLabel = THEME_LABELS[THEME_CYCLE_ORDER[nextIdx]];
  const currentBadgeText = nextPref === 'system'
    ? `跟随系统 · ${THEME_LABELS[nextResolved]}`
    : THEME_LABELS[nextPref];

  if (els.btnThemeToggle) {
    els.btnThemeToggle.dataset.themePref = nextPref;
    els.btnThemeToggle.dataset.themeResolved = nextResolved;
    els.btnThemeToggle.setAttribute('aria-label', `切换外观主题（当前：${currentBadgeText}）`);
    els.btnThemeToggle.title = `外观主题：${currentBadgeText}（点击切换${nextCycleLabel}）`;
  }
  if (els.themeToggleIcon) {
    els.themeToggleIcon.innerHTML = THEME_ICONS[nextPref] || THEME_ICONS.dark;
  }
  if (els.themeModeBadge) {
    els.themeModeBadge.textContent = currentBadgeText;
  }
  if (els.themeModeSeg) {
    els.themeModeSeg.dataset.themePref = nextPref;
    let activeBtn = null;
    for (const btn of els.themeModeSeg.querySelectorAll('[data-theme-mode]')) {
      const on = btn.dataset.themeMode === nextPref;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-checked', String(on));
      if (on) activeBtn = btn;
    }
    if (activeBtn && els.drawer && !els.drawer.hidden) {
      syncLiquidSlider(els.themeModeSeg, activeBtn, animate);
    }
  }
}

function cycleThemePreference() {
  const idx = THEME_CYCLE_ORDER.indexOf(themePreference);
  const next = THEME_CYCLE_ORDER[(idx + 1) % THEME_CYCLE_ORDER.length];
  applyThemePreference(next, { persist: true, animate: true });
}

els.btnThemeToggle?.addEventListener('click', () => cycleThemePreference());
els.themeModeSeg?.querySelectorAll('[data-theme-mode]').forEach((btn) => {
  btn.addEventListener('click', () => {
    applyThemePreference(btn.dataset.themeMode, { persist: true, animate: true });
  });
});

if (colorSchemeMq) {
  const onSystemSchemeChange = () => {
    if (themePreference === 'system') {
      applyThemePreference('system', { persist: false, animate: false });
    }
  };
  if (typeof colorSchemeMq.addEventListener === 'function') {
    colorSchemeMq.addEventListener('change', onSystemSchemeChange);
  } else if (typeof colorSchemeMq.addListener === 'function') {
    colorSchemeMq.addListener(onSystemSchemeChange);
  }
}

applyThemePreference(themePreference, { persist: false, animate: false });

function renderTitlebarMeta() {
  if (els.targetBadge) {
    if (chatBackend === 'orca') {
      els.targetBadge.textContent = orcaTarget?.short_name || orcaTarget?.id || 'Orca';
    } else {
      els.targetBadge.textContent = BACKEND_SHORT_LABELS[chatBackend] || chatBackend;
    }
  }
  if (els.metaModelBadge) {
    if (voiceEngineMode === 'gemini_live') {
      els.metaModelBadge.textContent = liveVoiceOutputMode === 'local_breeze' ? 'live · breeze' : 'live';
    } else {
      const ttsTag = ttsGenerationMode?.mode === 'expressive' ? 'exp' : 'fast';
      const brainTag = dualBrainState?.effective_active
        ? ' · dual'
        : (chatBackend !== 'orca' ? ` · ${chatBackend}` : '');
      els.metaModelBadge.textContent = `${ttsTag}${brainTag}`;
    }
  }
}

function renderTaskQueue(items) {
  if (Array.isArray(items)) {
    taskQueue = items;
  }
  const running = taskQueue.filter((t) => t.status === 'running');
  const pending = taskQueue.filter((t) => t.status === 'pending_confirm');
  if (els.taskCountBadge) {
    if (running.length || pending.length) {
      const parts = [];
      if (running.length) parts.push(`${running.length} 运行`);
      if (pending.length) parts.push(`${pending.length} 待确认`);
      els.taskCountBadge.textContent = parts.join(' · ');
    } else if (taskQueue.length) {
      els.taskCountBadge.textContent = `${taskQueue.length} 历史`;
    } else {
      els.taskCountBadge.textContent = '空闲';
    }
  }
  if (els.taskList) {
    els.taskList.replaceChildren();
    if (!taskQueue.length) {
      const empty = document.createElement('div');
      empty.className = 'rail-empty';
      empty.textContent = '当前暂无后台任务';
      els.taskList.appendChild(empty);
    } else {
      for (const item of taskQueue) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'task-row' + (item.status === 'pending_confirm' ? ' is-warn' : '');
        const dot = document.createElement('span');
        dot.className = 't-dot ' + (
          item.status === 'running' ? 'live'
            : item.status === 'pending_confirm' ? 'warn'
              : item.status === 'done' ? 'done' : 'idle'
        );
        dot.setAttribute('aria-hidden', 'true');
        const name = document.createElement('span');
        name.className = 't-name';
        name.textContent = item.title || '后台任务';
        const meta = document.createElement('span');
        meta.className = 't-meta';
        meta.textContent = item.status === 'running' ? (item.stage || item.meta || '运行中') : (item.meta || item.stage || '');
        btn.append(dot, name, meta);
        btn.addEventListener('click', () => {
          if (item.status === 'pending_confirm') {
            els.btnConfirmChat?.focus();
          } else {
            focusOrcaNow();
          }
        });
        els.taskList.appendChild(btn);
      }
    }
  }
  // Sync floating task pill & orb background-working ring strictly to real active running task
  const hasRunningBg = running.length > 0 || Boolean(dualBrainState?.active_bg_task);
  sphere.setBgTaskActive?.(hasRunningBg);
  notifyHostOrbActivity();
  if (els.taskPill) {
    const activeRun = running[0] || null;
    if (activeRun) {
      if (els.taskPillText) els.taskPillText.textContent = `后台任务 · ${activeRun.stage || activeRun.title}`;
      if (els.taskPillMeta) els.taskPillMeta.textContent = activeRun.meta || '';
      els.taskPill.classList.add('show');
    } else {
      els.taskPill.classList.remove('show');
    }
  }
}

function createLogRow(entry) {
  const row = document.createElement('div');
  row.className = 'log-row';
  const tEl = document.createElement('time');
  tEl.textContent = entry.ts || '--:--';
  const tagEl = document.createElement('span');
  const kindCls = entry.kind === 'tool' ? ' tool' : entry.kind === 'ok' ? ' ok' : entry.kind === 'warn' ? ' warn' : '';
  tagEl.className = `log-tag${kindCls}`;
  tagEl.textContent = entry.tag || '事件';
  const msgEl = document.createElement('span');
  msgEl.className = 'log-msg';
  msgEl.textContent = entry.message || '';
  row.append(tEl, tagEl, msgEl);
  return row;
}

function renderSessionLog() {
  if (!els.liveLog) return;
  els.liveLog.replaceChildren();
  if (els.logCountBadge) {
    els.logCountBadge.textContent = `${sessionLog.length} 条`;
  }
  if (!sessionLog.length) {
    const empty = document.createElement('div');
    empty.className = 'rail-empty';
    empty.textContent = '本会话暂无对话记录';
    els.liveLog.appendChild(empty);
    return;
  }
  els.liveLog.append(...sessionLog.map(createLogRow));
  els.liveLog.scrollTop = els.liveLog.scrollHeight;
}

function appendSessionLogEntry(entry) {
  if (!entry || !entry.message) return;
  sessionLog.push(entry);
  if (sessionLog.length > 60) sessionLog.shift();
  const log = els.liveLog;
  if (!log) return;
  // Keep selection and scrollback intact; only the newest row should animate.
  const follow = log.scrollHeight - log.clientHeight - log.scrollTop <= 2;
  if (sessionLog.length === 1 || log.childElementCount >= 60) log.firstElementChild?.remove();
  log.appendChild(createLogRow(entry));
  if (els.logCountBadge) els.logCountBadge.textContent = `${sessionLog.length} 条`;
  if (follow) log.scrollTop = log.scrollHeight;
}

function renderBotSwitcher() {
  if (!els.botSwitcher) return;
  els.botSwitcher.replaceChildren();
  const activeId = orcaTarget?.id || 'isolated:dedicated';
  const candidates = orcaTargets.filter((t) => t.kind === 'bot' || t.kind === 'session');
  const displayList = candidates.length ? candidates : orcaTargets;
  if (els.botCountBadge) {
    els.botCountBadge.textContent = displayList.length ? `${displayList.length} 个目标` : '一键切换';
  }
  if (!displayList.length) {
    const empty = document.createElement('div');
    empty.className = 'rail-empty';
    empty.textContent = '暂无可用目标 Bot';
    els.botSwitcher.appendChild(empty);
    return;
  }
  for (const item of displayList.slice(0, 6)) {
    const btn = document.createElement('button');
    btn.type = 'button';
    const isActive = item.id === activeId;
    btn.className = 'bot-item' + (isActive ? ' active' : '');
    btn.dataset.botTarget = item.id;
    btn.setAttribute('role', 'radio');
    btn.setAttribute('aria-checked', String(isActive));
    const dot = document.createElement('span');
    dot.className = 'b-dot';
    dot.setAttribute('aria-hidden', 'true');
    const idEl = document.createElement('span');
    idEl.className = 'b-id';
    idEl.textContent = item.kind === 'bot' ? `bot:${item.short_name || item.bot_name || item.id}` : (item.short_name || item.id);
    const roleEl = document.createElement('span');
    roleEl.className = 'b-role';
    roleEl.textContent = item.kind === 'bot' ? (item.available === false ? '离线' : 'Bot') : (item.kind === 'isolated' ? '隔离纯聊' : '会话');
    btn.append(dot, idEl, roleEl);
    btn.addEventListener('click', () => handleOrcaTargetChange(item.id));
    els.botSwitcher.appendChild(btn);
  }
}

function renderCalendarAndAutomations(autoSnap = null) {
  if (autoSnap && typeof autoSnap === 'object') {
    orcaAutomations = autoSnap;
  }
  const now = new Date();
  const year = now.getFullYear();
  const month = now.getMonth();
  const todayDate = now.getDate();
  const weekdays = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
  if (els.calMonth) els.calMonth.textContent = `${year} 年 ${month + 1} 月`;
  if (els.calToday) els.calToday.textContent = `今天 · ${weekdays[now.getDay()]}`;

  const items = Array.isArray(orcaAutomations?.items) ? orcaAutomations.items : [];
  const scheduledDays = new Set();
  for (const it of items) {
    if (!it.enabled || !it.next_run_at) continue;
    const d = new Date(Number(it.next_run_at));
    if (d.getFullYear() === year && d.getMonth() === month) {
      scheduledDays.add(d.getDate());
    }
  }

  if (els.calGrid) {
    els.calGrid.replaceChildren();
    for (const wd of ['一', '二', '三', '四', '五', '六', '日']) {
      const s = document.createElement('span');
      s.className = 'cal-wd';
      s.textContent = wd;
      els.calGrid.appendChild(s);
    }
    const firstDow = (new Date(year, month, 1).getDay() + 6) % 7; // Mon=0..Sun=6
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    for (let i = 0; i < firstDow; i++) {
      const sp = document.createElement('span');
      sp.className = 'cal-day';
      els.calGrid.appendChild(sp);
    }
    for (let day = 1; day <= daysInMonth; day++) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'cal-day interactive' + (day === todayDate ? ' today' : '');
      btn.textContent = String(day);
      if (scheduledDays.has(day)) {
        const dot = document.createElement('span');
        dot.className = 'cal-dot';
        btn.appendChild(dot);
      }
      btn.addEventListener('click', () => {
        els.calGrid?.querySelectorAll('.cal-day.selected').forEach((d) => d.classList.remove('selected'));
        btn.classList.add('selected');
      });
      els.calGrid.appendChild(btn);
    }
  }

  if (els.calSched) {
    els.calSched.replaceChildren();
    if (!items.length) {
      const empty = document.createElement('div');
      empty.className = 'rail-empty';
      empty.textContent = orcaAutomations?.source === 'disabled_isolated'
        ? '隔离模式 · 未读取 Orca 定时任务'
        : '暂无已配置的 Orca 定时自动化';
      els.calSched.appendChild(empty);
      return;
    }
    for (const it of items.slice(0, 4)) {
      const row = document.createElement('div');
      row.className = 'task-row';
      const dot = document.createElement('span');
      dot.className = 't-dot ' + (it.enabled ? 'live' : 'idle');
      const name = document.createElement('span');
      name.className = 't-name';
      name.textContent = it.name || it.id;
      name.title = `${it.name || it.id} (${it.enabled ? '已启用' : '已暂停'})`;
      const meta = document.createElement('span');
      meta.className = 't-meta';
      meta.textContent = it.schedule_label || (it.enabled ? '已启用' : '已暂停');
      row.append(dot, name, meta);
      els.calSched.appendChild(row);
    }
  }
}

async function focusOrcaNow() {
  try {
    if (ws && ws.readyState === WebSocket.OPEN) {
      sendWs({ type: 'focus_orca' });
    } else {
      await fetch('/api/focus_orca', { method: 'POST' });
    }
  } catch {}
}

// Initial render of current real month calendar & orb mode pill
renderCalendarAndAutomations(orcaAutomations);
syncOrbModeUi(sphere.getOrbMode(), false);

els.orbModeToggle?.querySelectorAll('[data-orb-mode]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const nextMode = btn.dataset.orbMode;
    sphere.setOrbMode(nextMode);
    syncOrbModeUi(nextMode, true);
  });
});

els.orbWrap?.addEventListener('pointermove', (e) => {
  const rect = els.orbWrap.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const nx = ((e.clientX - rect.left) / rect.width) * 2 - 1;
  const ny = ((e.clientY - rect.top) / rect.height) * 2 - 1;
  sphere.setPointer(nx, ny);
});
els.orbWrap?.addEventListener('pointerleave', () => sphere.setPointer(0, 0));
els.orbWrap?.addEventListener('click', () => {
  if (window.__ORCA_LAYOUT_SHELL__?.wasOrbJustDragged?.()) return;
  closeMiniOrbMenu();
  sphere.poke();
});

// ── Mini Orb 2-Line Floating Subtitle Bubble (auto-fade 2.5s after speaking finishes) ──
function cleanBubbleText(text) {
  let s = String(text || '');
  s = s.replace(/```[\s\S]*?```/g, ' ');
  s = s.replace(/```[\s\S]*$/g, ' ');
  s = s.replace(/::orca-visual\{[^}]*\}/gi, ' ');
  s = s.replace(/\[\s*DISPATCH_ORCA\s*\]/gi, '');
  s = s.replace(/`([^`]+)`/g, '$1');
  s = s.replace(/[*#_~>]+/g, '');
  s = s.replace(/\s+/g, ' ').trim();
  return s;
}

function collectMiniOrbOverlayRects() {
  const rects = [];
  if (miniOrbBubbleVisible && els.miniOrbBubble) {
    const r = els.miniOrbBubble.getBoundingClientRect();
    if (r.width > 4 && r.height > 4) {
      rects.push({
        left: Math.floor(r.left),
        top: Math.floor(r.top),
        right: Math.ceil(r.right),
        bottom: Math.ceil(r.bottom),
        radius: 13,
      });
    }
  }
  if (els.miniOrbMenu && !els.miniOrbMenu.hidden) {
    const r = els.miniOrbMenu.getBoundingClientRect();
    if (r.width > 4 && r.height > 4) {
      rects.push({
        left: Math.floor(r.left),
        top: Math.floor(r.top),
        right: Math.ceil(r.right),
        bottom: Math.ceil(r.bottom),
        radius: 12,
      });
    }
  }
  return rects;
}

let orbOverlaySyncRaf = null;
function notifyHostOrbOverlay({ isFollowup = false } = {}) {
  const menuOpen = Boolean(els.miniOrbMenu && !els.miniOrbMenu.hidden);
  const expanded = Boolean(miniOrbBubbleVisible || menuOpen);
  window.__ORCA_LAYOUT_SHELL__?.setOrbDockState?.({ expanded });
  const wsShell = window.__ORCA_WINDOW_SHELL__;
  if (wsShell && wsShell.frameless) {
    const rects = expanded ? collectMiniOrbOverlayRects() : null;
    if (typeof wsShell.setOrbOverlay === 'function') {
      wsShell.setOrbOverlay(miniOrbBubbleVisible, menuOpen, rects);
    } else {
      wsShell.post?.('orb_overlay', {
        bubble_visible: miniOrbBubbleVisible,
        menu_open: menuOpen,
        overlay_rects: rects,
      });
    }
    if (expanded && !isFollowup) {
      if (orbOverlaySyncRaf) cancelAnimationFrame(orbOverlaySyncRaf);
      orbOverlaySyncRaf = requestAnimationFrame(() => {
        orbOverlaySyncRaf = requestAnimationFrame(() => {
          orbOverlaySyncRaf = null;
          notifyHostOrbOverlay({ isFollowup: true });
        });
      });
    }
  }
}

window.addEventListener('orca:window-state', (ev) => {
  const d = ev?.detail || {};
  if (d.layout_mode === 'mini_orb' && d.orb_expanded) {
    requestAnimationFrame(() => notifyHostOrbOverlay({ isFollowup: true }));
  }
});

let lastReportedOrbActivity = null;
let lastReportedOrbThinking = null;
function notifyHostOrbActivity() {
  const dbg = sphere.getDebugMetrics?.() || {};
  const bgActive = Boolean(dbg.bgTaskActive);
  const actActive = Boolean(dbg.desktopActActive);
  const isSleep = currentState === 'idle' || currentState === 'stopped';
  const isThink = currentState === 'transcribing' || currentState === 'waiting';
  const thinkingActive = Boolean(
    currentState !== 'error'
    && (isThink || actActive || (bgActive && isSleep))
  );
  const voiceActive = Boolean(
    currentState === 'recording'
    || currentState === 'speaking'
    || isThink
    || bgActive
    || actActive
  );
  if (voiceActive === lastReportedOrbActivity && thinkingActive === lastReportedOrbThinking) return;
  lastReportedOrbActivity = voiceActive;
  lastReportedOrbThinking = thinkingActive;
  const wsShell = window.__ORCA_WINDOW_SHELL__;
  if (wsShell && wsShell.frameless) {
    if (typeof wsShell.setOrbActivity === 'function') {
      wsShell.setOrbActivity(voiceActive, thinkingActive);
    } else {
      wsShell.post?.('orb_activity', { voice_active: voiceActive, thinking_active: thinkingActive });
    }
  }
}

function showMiniOrbBubble(text, { autoFadeMs = 0 } = {}) {
  const clean = cleanBubbleText(text);
  if (!clean || clean === '—') return;
  clearTimeout(miniOrbBubbleFadeTimer);
  miniOrbBubbleFadeTimer = null;
  miniOrbBubbleText = clean;
  miniOrbBubbleVisible = true;
  if (els.miniOrbBubbleText) els.miniOrbBubbleText.textContent = clean;
  if (els.miniOrbBubble) {
    els.miniOrbBubble.classList.add('show');
    els.miniOrbBubble.setAttribute('aria-hidden', 'false');
  }
  notifyHostOrbOverlay();
  if (autoFadeMs > 0) {
    miniOrbBubbleFadeTimer = setTimeout(() => {
      hideMiniOrbBubble();
    }, autoFadeMs);
  }
}

function scheduleMiniOrbBubbleFade(delayMs = MINI_ORB_BUBBLE_FADE_MS) {
  if (!miniOrbBubbleVisible) return;
  clearTimeout(miniOrbBubbleFadeTimer);
  miniOrbBubbleFadeTimer = setTimeout(() => {
    hideMiniOrbBubble();
  }, Math.max(200, Number(delayMs) || MINI_ORB_BUBBLE_FADE_MS));
}

function hideMiniOrbBubble() {
  clearTimeout(miniOrbBubbleFadeTimer);
  miniOrbBubbleFadeTimer = null;
  miniOrbBubbleVisible = false;
  if (els.miniOrbBubble) {
    els.miniOrbBubble.classList.remove('show');
    els.miniOrbBubble.setAttribute('aria-hidden', 'true');
  }
  notifyHostOrbOverlay();
}

// ── Mini Orb Right-Click Quick Context Menu (Restore / Wide / Continuous / Screen Vision / Stop / Exit) ──
function syncMiniOrbMenuBadges() {
  if (els.orbMenuContBadge) {
    els.orbMenuContBadge.textContent = continuousMode ? '开' : '关';
    els.orbMenuContBadge.classList.toggle('on', Boolean(continuousMode));
  }
  const enabled = screenVisionState ? Boolean(screenVisionState.screen_vision_enabled) : true;
  const watchOn = Boolean(screenVisionState?.continuous_watch_enabled || screenVisionState?.continuous_watch_running);
  if (els.orbMenuWatchLabel) {
    els.orbMenuWatchLabel.textContent = watchOn ? '关闭持续盯屏（摘下眼镜）' : '开启持续盯屏（戴上眼镜）';
  }
  if (els.orbMenuWatchBadge) {
    els.orbMenuWatchBadge.textContent = watchOn ? '开' : '关';
    els.orbMenuWatchBadge.classList.toggle('on', watchOn);
  }
  if (els.orbMenuLookOnce) {
    els.orbMenuLookOnce.disabled = !enabled;
  }
}

function openMiniOrbMenu() {
  if (!els.miniOrbMenu) return;
  syncMiniOrbMenuBadges();
  els.miniOrbMenu.hidden = false;
  notifyHostOrbOverlay();
}

function closeMiniOrbMenu() {
  if (!els.miniOrbMenu) return;
  const wasOpen = !els.miniOrbMenu.hidden;
  els.miniOrbMenu.hidden = true;
  if (wasOpen) notifyHostOrbOverlay();
}

els.orbWrap?.addEventListener('contextmenu', (e) => {
  if (document.documentElement.dataset.layout !== 'mini_orb') return;
  e.preventDefault();
  e.stopPropagation();
  openMiniOrbMenu();
});

document.addEventListener('pointerdown', (e) => {
  if (els.miniOrbMenu && !els.miniOrbMenu.hidden) {
    if (!els.miniOrbMenu.contains(e.target)) {
      closeMiniOrbMenu();
    }
  }
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && els.miniOrbMenu && !els.miniOrbMenu.hidden) {
    closeMiniOrbMenu();
  }
});

els.orbMenuRestore?.addEventListener('click', () => {
  closeMiniOrbMenu();
  window.__ORCA_LAYOUT_SHELL__?.setLayout?.('compact', { requestHostResize: true, source: 'orb_menu_restore' });
});
els.orbMenuWide?.addEventListener('click', () => {
  closeMiniOrbMenu();
  window.__ORCA_LAYOUT_SHELL__?.setLayout?.('wide', { requestHostResize: true, source: 'orb_menu_wide' });
});
els.orbMenuContinuous?.addEventListener('click', () => {
  closeMiniOrbMenu();
  handleContinuousToggle(!continuousMode);
});
els.orbMenuScreenWatch?.addEventListener('click', async () => {
  closeMiniOrbMenu();
  const nextWatch = !Boolean(screenVisionState?.continuous_watch_enabled || screenVisionState?.continuous_watch_running);
  const res = await applyScreenVisionUpdate({ continuous_watch_enabled: nextWatch });
  if (res && document.documentElement.dataset.layout === 'mini_orb') {
    const snap = res.screen_vision || res;
    if (nextWatch && !snap.live_connected) {
      showMiniOrbBubble('已开启持续盯屏，连接 Gemini Live 后自动戴上眼镜', { autoFadeMs: 2400 });
    } else {
      showMiniOrbBubble(nextWatch ? '已开启持续盯屏（戴上眼镜）' : '已关闭持续盯屏（摘下眼镜）', { autoFadeMs: 1800 });
    }
  }
});
els.orbMenuLookOnce?.addEventListener('click', () => {
  closeMiniOrbMenu();
  applyScreenVisionUpdate({ action: 'capture_once' });
});
els.orbVisionIndicator?.addEventListener('click', (e) => {
  e.preventDefault();
  e.stopPropagation();
  applyScreenVisionUpdate({ continuous_watch_enabled: false });
});
els.orbMenuStop?.addEventListener('click', () => {
  closeMiniOrbMenu();
  triggerStop();
});
els.orbMenuExit?.addEventListener('click', async () => {
  closeMiniOrbMenu();
  if (window.__ORCA_WINDOW_SHELL__?.frameless && typeof window.__ORCA_WINDOW_SHELL__.close === 'function') {
    window.__ORCA_WINDOW_SHELL__.close();
  } else {
    try {
      await fetch('/api/shutdown', { method: 'POST' });
    } catch {}
  }
});

// ── Persistent Do-Not-Disturb Toggle (Suppresses Auto Window Switch on Deliverable Delivery) ──
function syncDoNotDisturbUi(enabled) {
  doNotDisturb = Boolean(enabled);
  windowHandoffState = { ...windowHandoffState, do_not_disturb: doNotDisturb };
  if (els.drwChkDoNotDisturb) {
    els.drwChkDoNotDisturb.checked = doNotDisturb;
    els.drwChkDoNotDisturb.disabled = false;
  }
  if (els.dndModeBadge) {
    els.dndModeBadge.textContent = doNotDisturb ? '已开启 · 免切窗' : '已关闭';
    els.dndModeBadge.classList.toggle('is-cmd', doNotDisturb);
  }
  els.dndPolicyCard?.classList.toggle('enabled', doNotDisturb);
}

async function handleDoNotDisturbToggle(nextEnabled) {
  const on = Boolean(nextEnabled);
  if (els.drwChkDoNotDisturb) {
    els.drwChkDoNotDisturb.checked = on;
    els.drwChkDoNotDisturb.disabled = true;
  }
  try {
    const res = await fetch('/api/do_not_disturb', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: on }),
    });
    const data = await res.json();
    if (!res.ok) {
      showAlert(data.error || '更新专注防打扰开关失败');
      syncDoNotDisturbUi(doNotDisturb);
      return;
    }
    syncDoNotDisturbUi(Boolean(data.do_not_disturb));
    if (data.window_handoff) {
      windowHandoffState = { ...windowHandoffState, ...data.window_handoff };
    }
  } catch (err) {
    showAlert(`更新专注防打扰开关失败：${err?.message || err}`);
    syncDoNotDisturbUi(doNotDisturb);
  }
}

els.drwChkDoNotDisturb?.addEventListener('change', () => handleDoNotDisturbToggle(els.drwChkDoNotDisturb.checked));

els.btnConnStatus?.addEventListener('click', () => {
  openDrawer('diag');
  if (els.drwDevDiagDetails) {
    els.drwDevDiagDetails.open = true;
    requestAnimationFrame(() => {
      els.drwDevDiagDetails?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    });
  }
});
els.btnGuiTokens?.addEventListener('click', () => {
  openDrawer('chat');
});
els.btnTaskJump?.addEventListener('click', focusOrcaNow);
els.railBtnFocusOrca?.addEventListener('click', focusOrcaNow);
els.railBtnStop?.addEventListener('click', () => triggerStop());
els.railBtnInterrupt?.addEventListener('click', () => {
  triggerInterruptMicroReaction();
  triggerStop('已手动打断当前播报与思考', { withMicroReaction: false });
});

// The host can report maximization after the viewport resize. Measure the actual tracks.
const sliderResize = new ResizeObserver(() => syncAllLiquidSliders(false));
sliderResize.observe(els.orbModeToggle);
sliderResize.observe(els.drawerTabs);
window.addEventListener('orca:layout-changed', (ev) => {
  const nextLayout = ev?.detail?.layout || document.documentElement.dataset.layout || 'compact';
  if (nextLayout !== 'mini_orb') {
    closeMiniOrbMenu();
  } else {
    if (els.drawer && !els.drawer.hidden) closeDrawer();
    if (currentState === 'speaking') {
      const txt = isMeaningfulText(els.turnResult?.textContent) ? els.turnResult.textContent : els.statusDetail?.textContent;
      if (txt) showMiniOrbBubble(txt);
    }
  }
  setTimeout(() => {
    sphere.resize?.();
    syncAllLiquidSliders(false);
  }, 60);
});

// Telemetry HUD + Mini EQ refresh (lightweight 20 Hz UI sync)
setInterval(() => {
  if (pendingPlayback && player.hasStartedPlayback()) {
    const { detail, options } = pendingPlayback;
    if (options.generation === currentGeneration && !heldBy) applyUiState('speaking', detail, options);
    else pendingPlayback = null;
  }
  // Silent states reset once in applyUiState; don't rewrite unchanged labels at 20 Hz.
  if (currentState === 'recording' || currentState === 'speaking') updateTelemetry();
}, 50);

function updateTelemetry() {
  let m = zeroMetrics();
  if (currentState === 'recording') {
    m = demoActive
      ? { level: sphere.getDebugMetrics().smoothLevel, low: sphere.getDebugMetrics().smoothLow, mid: sphere.getDebugMetrics().smoothMid, high: sphere.getDebugMetrics().smoothHigh, pitch_hz: 190, voiced: 0.8 }
      : latestMicMetrics;
  } else if (currentState === 'speaking') {
    m = demoActive ? sampleDemoSpeech() : player.samplePlaybackMetrics();
  }

  const meta = STATE_META[currentState] || STATE_META.idle;
  const pct = Math.min(100, Math.round((m.level || 0) * 100));
  els.teleRmsBar.style.width = `${pct}%`;
  els.teleRmsBar.style.background = meta.color;
  els.teleRms.textContent = (m.level || 0).toFixed(2);
  els.bandLow.style.height = `${Math.min(100, Math.round((m.low || 0) * 100))}%`;
  els.bandMid.style.height = `${Math.min(100, Math.round((m.mid || 0) * 100))}%`;
  els.bandHigh.style.height = `${Math.min(100, Math.round((m.high || 0) * 100))}%`;
  els.bandLow.style.background = meta.color;
  els.bandMid.style.background = meta.color;
  els.bandHigh.style.background = meta.color;
  els.telePitch.textContent = (m.voiced > 0.15 && m.pitch_hz > 0) ? `F0 ${Math.round(m.pitch_hz)}Hz` : 'F0 —';
  els.teleSource.textContent = demoActive
    ? (currentState === 'speaking' || currentState === 'recording' ? '演示·合成信号' : '演示·静音基线')
    : meta.sourceLabel;

  // Live 3-bar mini EQ inside the ethereal state capsule + PTT wave + Right-rail mic meter
  if (currentState === 'recording' || currentState === 'speaking') {
    if (els.eq1) els.eq1.style.height = `${Math.max(22, Math.round((m.low || 0) * 100))}%`;
    if (els.eq2) els.eq2.style.height = `${Math.max(22, Math.round((m.mid || 0) * 100))}%`;
    if (els.eq3) els.eq3.style.height = `${Math.max(22, Math.round((m.high || 0) * 100))}%`;
    const nowPhase = performance.now() * 0.011;
    pttWaveBars.forEach((bar, idx) => {
      bar.style.height = `${3 + (m.level || 0) * 11 * Math.abs(Math.sin(nowPhase + idx * 1.1))}px`;
    });
  } else {
    if (els.eq1) els.eq1.style.height = '3px';
    if (els.eq2) els.eq2.style.height = '3px';
    if (els.eq3) els.eq3.style.height = '3px';
  }
  if (els.railRmsFill) {
    els.railRmsFill.style.width = `${pct}%`;
  }
  if (els.railMicVal) {
    els.railMicVal.textContent = (currentState === 'recording' || currentState === 'speaking') && pct > 0
      ? `${pct}%`
      : (currentState === 'error' ? '断联' : '静音');
  }
}

function applyBackendState(state, detail, options) {
  // The backend announces speaking before PCM arrives. Keep the quiet visual
  // until the audio clock reaches a scheduled PCM segment, including silence.
  if (state === 'speaking' && !player.hasStartedPlayback()) {
    if (heldBy) return;
    if (currentState !== 'waiting' || currentPhase !== 'buffering' || demoActive) {
      applyUiState('waiting', '准备播报：等待首段音频实际播放', { ...options, phase: 'buffering' });
    }
    pendingPlayback = { detail, options };
    return;
  }
  applyUiState(state, detail, options);
}

function updateAmbientTheme(safeState, phase) {
  const meta = STATE_META[safeState] || STATE_META.idle;
  const isBuffering = safeState === 'waiting' && phase === 'buffering';
  const rgb = isBuffering ? '124, 156, 250' : meta.rgb;
  const glow = isBuffering ? 0.30 : meta.glow;
  document.documentElement.dataset.state = safeState;
  document.documentElement.style.setProperty('--st-rgb', rgb);
  document.documentElement.style.setProperty('--st-glow-opacity', String(glow));
}

function computeStateLabel(safeState, phase, isDemo) {
  const meta = STATE_META[safeState] || STATE_META.idle;
  if (safeState === 'waiting' && phase === 'buffering') {
    return (!isDemo && continuousMode) ? '准备播报 · 开口可打断' : '准备播报 · 合成中…';
  }
  if (safeState === 'waiting' && !isDemo && continuousMode) {
    return '思考中 · 开口可打断';
  }
  if (isDemo && safeState === 'speaking') {
    return '模拟播报 · 合成信号';
  }
  if (!isDemo && continuousMode && safeState === 'idle') {
    return '连续聆听中，直接说话';
  }
  if (!isDemo && continuousMode && safeState === 'recording') {
    return '正在聆听 · 停顿发送';
  }
  if (!isDemo && continuousMode && safeState === 'speaking') {
    return '正在回答 · 开口可打断';
  }
  return meta.label;
}

function applyUiState(state, detail, { generation = currentGeneration, phase = '', isDemo = false, energyReset = false, error = '', errorCode = '' } = {}) {
  if (!isDemo) {
    clearTimeout(demoTimer);
    demoTimer = null;
    pendingPlayback = null;
  }
  const prevState = currentState;
  const safeState = STATE_META[state] ? state : 'idle';
  currentState = safeState;
  currentPhase = phase || '';
  demoActive = Boolean(isDemo);
  lastStateTransitionMs = performance.now();

  if (generation !== currentGeneration && !isDemo) {
    currentGeneration = generation;
    player.setActiveGeneration(generation);
  }

  if (energyReset || !['recording', 'speaking'].includes(safeState)) {
    latestMicMetrics = zeroMetrics();
    sphere.snapZero();
    firstVisualResponseMs = 0;
    lastAudioCallbackMs = 0;
  }

  if (['idle', 'stopped', 'error'].includes(safeState)) {
    if (!isDemo) releasedCapture = false;
    auditionInFlight = false;
  }

  sphere.setState(safeState, currentPhase);
  updateAmbientTheme(safeState, currentPhase);

  const meta = STATE_META[safeState];
  els.statePill.dataset.state = safeState;
  els.stateIcon.innerHTML = meta.icon;
  els.stateLabel.textContent = computeStateLabel(safeState, currentPhase, demoActive);
  els.demoPill.hidden = !demoActive;
  if (els.engineStateBadge) {
    const engineLabels = {
      idle: '本机就绪',
      recording: '实时收音',
      transcribing: '离线转写',
      waiting: '云端思考',
      speaking: '语音播报',
      stopped: '已暂停',
      error: '等待重连',
    };
    els.engineStateBadge.textContent = engineLabels[safeState] || '本机就绪';
  }
  if (els.connLabel) {
    const isErr = safeState === 'error';
    els.connLabel.hidden = !isErr;
    els.connLabel.textContent = isErr ? '已断联' : '';
  }
  if (!['recording', 'speaking'].includes(safeState)) updateTelemetry();
  els.genTag.textContent = `G${currentGeneration}`;

  if (detail) {
    els.statusDetail.textContent = detail;
  }

  if (error) {
    showAlert(error, {
      showPresetsBtn: errorCode === 'voice_invalid' || /voice_id|音色预设|有效音色/.test(error),
      breezeCheck: ['breeze_offline', 'voice_invalid'].includes(errorCode),
    });
  } else if (safeState !== 'error') {
    if (!(activeVoiceCheck && !activeVoiceCheck.valid && activeVoiceCheck.code !== 'breeze_offline')) {
      hideAlert();
    }
  }

  if (safeState !== 'idle' || demoActive) showChatConfirmation(false);

  // Sync primary dock button copy & stop button highlight
  els.btnStop.classList.toggle('stop-hot', safeState === 'recording' || safeState === 'speaking' || safeState === 'waiting');
  if (safeState !== 'recording') {
    els.btnPtt.classList.remove('holding');
    els.pttText.textContent = safeState === 'speaking' ? '打断并说话' : '按住说话';
    if (els.pttKbd) els.pttKbd.textContent = 'F8';
  }

  syncDemoControls();
  document.querySelectorAll('[data-demo-state]').forEach((btn) => {
    btn.classList.toggle('active', demoActive && btn.dataset.demoState === safeState);
  });
  document.querySelectorAll('[data-drw-demo-state]').forEach((btn) => {
    btn.classList.toggle('active', demoActive && btn.dataset.drwDemoState === safeState);
  });

  // Mini Orb 2-line floating subtitle lifecycle: show while speaking, auto-fade 2.5s after speaking finishes
  if (safeState === 'speaking') {
    const bubbleSrc = isMeaningfulText(els.turnResult?.textContent)
      ? els.turnResult.textContent
      : (detail || '');
    if (bubbleSrc) showMiniOrbBubble(bubbleSrc);
  } else if (prevState === 'speaking' && (safeState === 'idle' || safeState === 'stopped')) {
    scheduleMiniOrbBubbleFade(MINI_ORB_BUBBLE_FADE_MS);
  } else if (safeState === 'recording' || safeState === 'error') {
    hideMiniOrbBubble();
  }
  notifyHostOrbActivity();
}

function showAlert(msg, { showPresetsBtn = false, breezeCheck = false, showFallbackNativeBtn = false } = {}) {
  activeAlertType = breezeCheck ? 'breeze-check' : (showFallbackNativeBtn ? 'live-breeze-fallback' : 'other');
  els.btnRecheckBreeze.hidden = !breezeCheck;
  els.btnRecheckBreeze.disabled = voicesLoading;
  els.alertText.textContent = msg;
  if (els.btnAlertPresets) {
    els.btnAlertPresets.hidden = !showPresetsBtn;
  }
  if (els.btnAlertFallbackNative) {
    els.btnAlertFallbackNative.hidden = !showFallbackNativeBtn;
  }
  els.inlineAlert.hidden = false;
  syncTurnVisibility();
}

function hideAlert() {
  activeAlertType = '';
  els.btnRecheckBreeze.hidden = true;
  els.inlineAlert.hidden = true;
  els.alertText.textContent = '';
  if (els.btnAlertPresets) {
    els.btnAlertPresets.hidden = true;
  }
  if (els.btnAlertFallbackNative) {
    els.btnAlertFallbackNative.hidden = true;
  }
  syncTurnVisibility();
}

function sanitizeSafeSavedVoice(raw) {
  if (!raw || typeof raw !== 'object' || raw.saved !== true) return null;
  const voiceId = String(raw.voice_id || raw.id || '').trim();
  if (!voiceId || voiceId.length > 64 || !/^[A-Za-z0-9_-]+$/.test(voiceId)) return null;
  const secNum = typeof raw.seconds === 'number' && Number.isFinite(raw.seconds) && raw.seconds >= 0
    ? Math.round(raw.seconds * 100) / 100
    : 0;
  const name = String(raw.name || voiceId).trim() || voiceId;
  const label = String(raw.label || (secNum > 0 ? `${name} (${secNum.toFixed(1)}s)` : name));
  return {
    id: voiceId,
    voice_id: voiceId,
    name,
    label,
    saved: true,
    seconds: secNum,
  };
}

function renderVoiceLibraryList() {
  if (els.voiceLibraryError && els.voiceLibraryErrorText) {
    if (voicesFetchError) {
      els.voiceLibraryErrorText.textContent = voicesFetchError;
      els.voiceLibraryError.hidden = false;
    } else {
      els.voiceLibraryErrorText.textContent = '';
      els.voiceLibraryError.hidden = true;
    }
  }
  if (!els.voiceLibraryList || !els.voiceLibraryMeta) return;
  const selected = (els.fVoiceId.value || '').trim();

  els.voiceLibraryList.replaceChildren();
  if (voicesFetchError) {
    els.voiceLibraryMeta.textContent = 'Breeze 音色库暂不可用（已保留当前预设音色，绝不静默换声）';
    return;
  }
  if (voicesLoading && !voicesLoadedOnce) {
    els.voiceLibraryMeta.textContent = '正在读取本地 Breeze 已保存音色库…';
    return;
  }
  if (!breezeVoices.length) {
    els.voiceLibraryMeta.textContent = '当前暂无已保存持久音色；请在 Breeze 保存音色后点「刷新音色库」。';
    return;
  }

  els.voiceLibraryMeta.textContent = `已加载 ${breezeVoices.length} 个已保存持久音色，点击即可选用：`;
  for (const v of breezeVoices) {
    const li = document.createElement('li');
    const btn = document.createElement('button');
    btn.type = 'button';
    const isSelected = selected === v.voice_id;
    btn.className = 'voice-lib-item' + (isSelected ? ' selected' : '');
    btn.setAttribute('role', 'option');
    btn.setAttribute('aria-selected', String(isSelected));
    btn.dataset.voiceId = v.voice_id;

    const nameSpan = document.createElement('span');
    nameSpan.className = 'voice-lib-name';
    nameSpan.textContent = v.name;

    const tagsSpan = document.createElement('span');
    tagsSpan.className = 'voice-lib-tags';
    if (v.seconds > 0) {
      const durSpan = document.createElement('span');
      durSpan.className = 'voice-lib-dur';
      durSpan.textContent = `${v.seconds.toFixed(1)}s`;
      tagsSpan.appendChild(durSpan);
    }
    const badgeSpan = document.createElement('span');
    badgeSpan.className = 'voice-lib-badge';
    badgeSpan.textContent = isSelected ? '已选中' : '已保存';
    tagsSpan.appendChild(badgeSpan);

    btn.appendChild(nameSpan);
    btn.appendChild(tagsSpan);
    btn.addEventListener('click', () => {
      syncVoiceIdSelect(v.voice_id);
      setFormMsg(`已选中音色「${v.voice_id}」（语气指导独立保留）；可先试听或保存预设。`);
    });
    li.appendChild(btn);
    els.voiceLibraryList.appendChild(li);
  }
}

function updateVoiceStatusUi() {
  const active = presetsSnapshot.presets.find((p) => p.id === presetsSnapshot.active_id) || presetsSnapshot.presets[0];
  if (active) {
    const vid = (active.voice_id || '').trim();
    const isInvalid = activeVoiceCheck && activeVoiceCheck.voice_id === vid && !activeVoiceCheck.valid && activeVoiceCheck.code !== 'breeze_offline';
    const isOffline = activeVoiceCheck && activeVoiceCheck.code === 'breeze_offline';
    if (!vid) {
      els.activePresetPill.textContent = `预设：${active.name} · ⚠ 未绑定音色`;
      els.activePresetPill.classList.add('warn');
    } else if (isOffline) {
      els.activePresetPill.textContent = `预设：${active.name} · ⚠ 待校验(${vid})`;
      els.activePresetPill.classList.add('warn');
    } else if (isInvalid) {
      els.activePresetPill.textContent = `预设：${active.name} · ⚠ 音色失效(${vid})`;
      els.activePresetPill.classList.add('warn');
    } else {
      els.activePresetPill.textContent = `预设：${active.name} · 锁定音色：${vid}`;
      els.activePresetPill.classList.remove('warn');
    }
  } else {
    els.activePresetPill.textContent = '预设：—';
    els.activePresetPill.classList.remove('warn');
  }
  if (els.engineVoiceVal) {
    els.engineVoiceVal.textContent = active
      ? `Breeze · ${active.name}`
      : 'Breeze · 未选择预设';
  }

  if (!els.voiceIdStatus) return;
  const selected = (els.fVoiceId.value || '').trim();
  els.voiceIdStatus.classList.remove('ok', 'warn');
  if (voicesFetchError) {
    els.voiceIdStatus.classList.add('warn');
    els.voiceIdStatus.textContent = selected
      ? `Breeze 音色库刷新失败：已保留预设音色「${selected}」，未校验期间不播报、不换音色；可点击「重试」。`
      : 'Breeze 音色库未能校验；可点击「重试」。';
  } else if (!selected) {
    els.voiceIdStatus.classList.add('warn');
    els.voiceIdStatus.textContent = '未选择固定音色：为防止随机切换声线，播报将被拦截；请从上方 Breeze 音色库选择已保存持久音色。';
  } else if (voicesLoadedOnce && !breezeVoices.some((v) => v.voice_id === selected)) {
    els.voiceIdStatus.classList.add('warn');
    els.voiceIdStatus.textContent = `音色「${selected}」不在当前 Breeze 已保存音色库中：播报将被拦截，绝不静默换声。`;
  } else {
    els.voiceIdStatus.classList.add('ok');
    els.voiceIdStatus.textContent = `已锁定固定音色「${selected}」：连续问答与多分句将严格保持同一声线。`;
  }
  renderVoiceLibraryList();
}

function updateBreezeHealth(breeze) {
  if (!breeze) return;
  if (els.breezeDot) {
    els.breezeDot.classList.toggle('online', Boolean(breeze.online));
    els.breezeDot.classList.toggle('offline', !breeze.online);
  }
  if (els.brandIcon) {
    els.brandIcon.dataset.breezeOnline = breeze.online ? 'true' : 'false';
  }
  els.breezeStatus.textContent = breeze.online
    ? `Breeze 在线 · ${breeze.sample_rate || 24000}Hz`
    : ({
      read_timeout: 'Breeze 响应超时',
      service_busy: 'Breeze 暂忙',
      connection_failed: 'Breeze 未连接',
      connect_timeout: 'Breeze 连接超时',
    })[breeze.status] || 'Breeze 状态未确认';
  els.breezeStatus.title = breeze.error || '';
}

function syncChatPolicyUi(enabled) {
  const on = Boolean(enabled);
  els.chkAllowChat.checked = on;
  if (els.drwChkAllowChat) {
    els.drwChkAllowChat.checked = on;
    els.drwChkAllowChat.disabled = els.chkAllowChat.disabled;
  }
  els.chatPolicyCard?.classList.toggle('enabled', on);
  const badgeText = on ? (autoSendOnRelease ? '普通对话 · 松手发送' : '普通对话') : '仅本地指令';
  if (els.chatModeBadge) els.chatModeBadge.textContent = badgeText;
  if (els.drwChatModeBadge) els.drwChatModeBadge.textContent = badgeText;
  if (els.drwRngSilenceS) {
    const pct = ((Number(els.drwRngSilenceS.value) - 0.8) / (3.0 - 0.8)) * 100;
    els.drwRngSilenceS.style.setProperty('--fill', `${Math.max(0, Math.min(100, pct))}%`);
  }
  if (els.whisperMode) {
    els.whisperMode.textContent = continuousMode
      ? '连续对话 VAD'
      : (on ? '普通对话' : '仅本地指令');
  }
  if (!on) showChatConfirmation(false);
}

function syncContinuousModeUi(enabled, state = 'off', config = null, bargeInStage = '') {
  continuousMode = Boolean(enabled);
  continuousState = continuousMode ? (state || 'listening') : 'off';
  continuousBargeInStage = (continuousMode && continuousState === 'monitoring_barge_in')
    ? (bargeInStage || 'speaking')
    : '';
  if (config) continuousConfig = config;
  if (els.chkContinuousMode) {
    els.chkContinuousMode.checked = continuousMode;
    els.chkContinuousMode.disabled = false;
  }
  if (els.drwChkContinuousMode) {
    els.drwChkContinuousMode.checked = continuousMode;
    els.drwChkContinuousMode.disabled = false;
  }
  els.continuousPolicyRow?.classList.toggle('active', continuousMode);
  if (els.continuousModeBadge) {
    if (!continuousMode) {
      els.continuousModeBadge.textContent = '已关闭 · F8 按住';
    } else if (continuousState === 'capturing') {
      els.continuousModeBadge.textContent = '收录中 · VAD';
    } else if (continuousState === 'grace_waiting') {
      els.continuousModeBadge.textContent = '续说等待 · VAD';
    } else if (continuousState === 'monitoring_barge_in') {
      if (continuousBargeInStage === 'thinking') {
        els.continuousModeBadge.textContent = '思考中 · 开口可打断';
      } else if (continuousBargeInStage === 'synthesizing') {
        els.continuousModeBadge.textContent = '合成中 · 开口可打断';
      } else {
        els.continuousModeBadge.textContent = '防回声打断监听';
      }
    } else if (continuousState === 'paused_busy') {
      els.continuousModeBadge.textContent = '处理中 · VAD 暂歇';
    } else {
      const silSec = ((continuousConfig?.silence_ms || 1500) / 1000).toFixed(1);
      els.continuousModeBadge.textContent = `监听中 · ${silSec}s 切句`;
    }
  }
  const pauseSec = Number(
    continuousConfig?.pause_tolerance_s ?? ((continuousConfig?.silence_ms || 1500) / 1000),
  );
  if (Number.isFinite(pauseSec)) {
    const clampedSec = Math.max(0.8, Math.min(3.0, pauseSec));
    if (els.drwRngSilenceS) els.drwRngSilenceS.value = clampedSec.toFixed(1);
    if (els.pauseToleranceBadge) els.pauseToleranceBadge.textContent = `${pauseSec.toFixed(1)}s`;
  }
  if (els.drwRngSilenceS) {
    const pct = ((Number(els.drwRngSilenceS.value) - 0.8) / (3.0 - 0.8)) * 100;
    els.drwRngSilenceS.style.setProperty('--fill', `${Math.max(0, Math.min(100, pct))}%`);
  }
  if (els.whisperMode) {
    els.whisperMode.textContent = continuousMode
      ? '连续对话 VAD'
      : (els.chkAllowChat.checked ? '普通对话' : '仅本地指令');
  }
  if (!demoActive && currentState === 'idle') {
    els.stateLabel.textContent = computeStateLabel('idle', currentPhase, false);
  }
  syncDemoControls();
}

function formatLatencyMs(val) {
  if (val === null || val === undefined || !Number.isFinite(Number(val))) return '—';
  const n = Number(val);
  if (n >= 1000) return `${(n / 1000).toFixed(2)}s`;
  return `${Math.round(n)}ms`;
}

function syncSmartTurnUi(info) {
  if (!info || typeof info !== 'object') return;
  smartTurnState = info;
  const enabled = Boolean(info.enabled);
  const ready = Boolean(info.ready);
  const silMs = Number(info.silence_ms ?? 480);
  if (els.drwChkSmartTurn) {
    els.drwChkSmartTurn.checked = enabled;
    els.drwChkSmartTurn.disabled = false;
  }
  els.smartTurnCard?.classList.toggle('enabled', enabled && ready);
  let badgeText = '';
  if (!enabled) {
    badgeText = '已关闭 · VAD 兜底';
  } else if (ready) {
    const msPart = info.last_inference_ms != null
      ? `${Math.round(Number(info.last_inference_ms))}ms`
      : (info.avg_inference_ms != null ? `${Math.round(Number(info.avg_inference_ms))}ms` : `${silMs}ms`);
    badgeText = `CPU 就绪 · ${msPart}`;
  } else {
    badgeText = '回退 VAD';
  }
  if (els.smartTurnBadge) els.smartTurnBadge.textContent = badgeText;
  if (els.engineVadVal) {
    els.engineVadVal.textContent = enabled
      ? (ready ? 'Smart Turn v3 · CPU' : 'Silero VAD · 回退')
      : 'Silero VAD · 静音阈值';
  }
  if (els.latSmartTurnStatus) {
    if (!enabled) {
      els.latSmartTurnStatus.textContent = '已关闭';
    } else if (ready) {
      const avgTxt = info.avg_inference_ms != null ? `均 ${Math.round(Number(info.avg_inference_ms))}ms` : `预热 ${Math.round(Number(info.warmup_ms || 0))}ms`;
      els.latSmartTurnStatus.textContent = `CPU 就绪 · ${avgTxt} · 快切 ${info.fast_cuts || 0}`;
    } else {
      els.latSmartTurnStatus.textContent = '模型未就绪（已回退 VAD）';
    }
  }
}

function syncHotwordsUi(info, { forceTextarea = false } = {}) {
  if (!info || typeof info !== 'object') return;
  hotwordsState = info;
  const enabled = Boolean(info.enabled);
  if (els.drwChkHotwords) {
    els.drwChkHotwords.checked = enabled;
    els.drwChkHotwords.disabled = false;
  }
  if (els.hotwordsBadge) {
    const count = Number(info.native_hotword_count || info.builtin_term_count || 0);
    els.hotwordsBadge.textContent = enabled ? `已启用 · ${count} 词` : '已关闭';
  }
  if (els.drwFHotwordsRules && (forceTextarea || (!hotwordsDirty && document.activeElement !== els.drwFHotwordsRules))) {
    els.drwFHotwordsRules.value = String(info.custom_rules_text || '');
  }
}

function syncLatencyUi(profiler, lastTurn = null) {
  if (profiler && typeof profiler === 'object') {
    latencyProfilerState = profiler;
  }
  const latest = lastTurn || latencyProfilerState?.last_turn_latency || null;
  if (latest) lastTurnLatency = latest;
  const avg = latencyProfilerState?.recent_avg_ms || {};
  const recentCount = Number(latencyProfilerState?.recent_count || 0);
  const winSize = Number(latencyProfilerState?.window_size || 10);
  if (els.latencyWindowBadge) {
    els.latencyWindowBadge.textContent = `${recentCount}/${winSize} 轮`;
  }
  if (els.latLastEndpoint) els.latLastEndpoint.textContent = formatLatencyMs(latest?.endpoint_wait_ms);
  if (els.latAvgEndpoint) els.latAvgEndpoint.textContent = formatLatencyMs(avg.endpoint_wait_ms);
  if (els.latLastAsr) els.latLastAsr.textContent = formatLatencyMs(latest?.asr_ms);
  if (els.latAvgAsr) els.latAvgAsr.textContent = formatLatencyMs(avg.asr_ms);
  if (els.latLastBackend) els.latLastBackend.textContent = formatLatencyMs(latest?.backend_ms);
  if (els.latAvgBackend) els.latAvgBackend.textContent = formatLatencyMs(avg.backend_ms);
  if (els.latLastTts) els.latLastTts.textContent = formatLatencyMs(latest?.tts_first_audio_ms);
  if (els.latAvgTts) els.latAvgTts.textContent = formatLatencyMs(avg.tts_first_audio_ms);
  if (els.latLastTotal) els.latLastTotal.textContent = formatLatencyMs(latest?.total_turn_ms);
  if (els.latAvgTotal) els.latAvgTotal.textContent = formatLatencyMs(avg.total_turn_ms);

  // Sync Right-Rail Segmented Latency Waterfall + Titlebar Latency Badge strictly from real v19 TurnLatencyProfiler
  const epMs = Number(latest?.endpoint_wait_ms);
  const asrMs = Number(latest?.asr_ms);
  const llmMs = Number(latest?.backend_ms);
  const ttsMs = Number(latest?.tts_first_audio_ms);
  const totalMs = Number(latest?.total_turn_ms);
  const hasRealTurn = Number.isFinite(totalMs) && totalMs > 0;
  const totalFmt = hasRealTurn ? formatLatencyMs(totalMs) : '—';
  if (els.railWfTotal) els.railWfTotal.textContent = totalFmt;
  if (els.metaLatencyBadge) els.metaLatencyBadge.textContent = totalFmt;

  if (hasRealTurn) {
    const safeEp = Number.isFinite(epMs) && epMs >= 0 ? epMs : 0;
    const safeAsr = Number.isFinite(asrMs) && asrMs >= 0 ? asrMs : 0;
    const safeLlm = Number.isFinite(llmMs) && llmMs >= 0 ? llmMs : 0;
    const safeTts = Number.isFinite(ttsMs) && ttsMs >= 0 ? ttsMs : 0;
    const denom = Math.max(1, safeEp + safeAsr + safeLlm + safeTts);
    const pEp = Math.round((safeEp / denom) * 100);
    const pAsr = Math.round((safeAsr / denom) * 100);
    const pLlm = Math.round((safeLlm / denom) * 100);
    const pTts = Math.max(0, 100 - pEp - pAsr - pLlm);
    if (els.wfSegEp) els.wfSegEp.style.width = `${pEp}%`;
    if (els.wfSegAsr) els.wfSegAsr.style.width = `${pAsr}%`;
    if (els.wfSegLlm) els.wfSegLlm.style.width = `${pLlm}%`;
    if (els.wfSegTts) els.wfSegTts.style.width = `${pTts}%`;
    if (els.wfBarEp) els.wfBarEp.style.width = `${pEp}%`;
    if (els.wfBarAsr) els.wfBarAsr.style.width = `${pAsr}%`;
    if (els.wfBarLlm) els.wfBarLlm.style.width = `${pLlm}%`;
    if (els.wfBarTts) els.wfBarTts.style.width = `${pTts}%`;
    if (els.wfValEp) els.wfValEp.textContent = formatLatencyMs(latest?.endpoint_wait_ms);
    if (els.wfValAsr) els.wfValAsr.textContent = formatLatencyMs(latest?.asr_ms);
    if (els.wfValLlm) els.wfValLlm.textContent = formatLatencyMs(latest?.backend_ms);
    if (els.wfValTts) els.wfValTts.textContent = formatLatencyMs(latest?.tts_first_audio_ms);
  }
}

function syncThinkingFillerUi(info) {
  if (!info || typeof info !== 'object') return;
  thinkingFillerState = info;
  const enabled = Boolean(info.enabled);
  const cached = Number(info.cached_count || 0);
  const total = Number(info.total_phrases || 4);
  const delaySec = Number(info.delay_s ?? 2.2);
  if (els.drwChkThinkingFiller) {
    els.drwChkThinkingFiller.checked = enabled;
    els.drwChkThinkingFiller.disabled = false;
  }
  els.thinkingFillerCard?.classList.toggle('enabled', enabled);
  if (els.thinkingFillerBadge) {
    if (!enabled) {
      els.thinkingFillerBadge.textContent = '已关闭';
    } else if (info.fully_cached) {
      els.thinkingFillerBadge.textContent = `已就绪 · ${cached}/${total} 已缓存`;
    } else if (info.warming) {
      els.thinkingFillerBadge.textContent = `预热中 · ${cached}/${total}`;
    } else if (cached > 0) {
      els.thinkingFillerBadge.textContent = `已缓存 ${cached}/${total}`;
    } else if (info.state === 'voice_unconfigured') {
      els.thinkingFillerBadge.textContent = '待绑定音色';
    } else {
      els.thinkingFillerBadge.textContent = '已开启 · 待缓存';
    }
  }
  if (els.thinkingFillerDesc) {
    const vid = info.voice_id ? `（音色 ${info.voice_id}）` : '';
    els.thinkingFillerDesc.textContent = `思考超过 ${delaySec.toFixed(1)} 秒仍未出声时，自动播放当前音色缓存的简短自然过渡词${vid}；正文到达或打断立即切停。`;
  }
}

function setDualBrainMsg(text, isErr = false) {
  if (!els.drwDualBrainMsg) return;
  els.drwDualBrainMsg.textContent = text;
  els.drwDualBrainMsg.classList.toggle('err', isErr);
}

function updateDualBrainFieldVisibility() {
  const drVal = els.drwSelDecisionRouter?.value || 'rules';
  if (els.drwWrapDecisionOllama) els.drwWrapDecisionOllama.hidden = drVal !== 'ollama_d1_omni';
  if (els.drwWrapDecisionJev) els.drwWrapDecisionJev.hidden = drVal !== 'jev_compat';

  const fbVal = els.drwSelFastBackend?.value || 'openai_compat';
  const isOllama = fbVal === 'ollama';
  const isGemini = fbVal === 'gemini_native';
  const isOpenai = fbVal === 'openai_compat';
  if (els.drwWrapFastThinking) els.drwWrapFastThinking.hidden = !isGemini;
  if (els.drwWrapFastReasoning) els.drwWrapFastReasoning.hidden = !isOpenai;
  if (els.drwWrapFastApiKeyEnv) els.drwWrapFastApiKeyEnv.hidden = isOllama;
  if (els.drwWrapFastApiKey) els.drwWrapFastApiKey.hidden = isOllama;

  const fallbackVal = els.drwSelFallbackBackend?.value || 'openai_compat';
  const fbIsOllama = fallbackVal === 'ollama';
  if (els.drwWrapFallbackApiKeyEnv) els.drwWrapFallbackApiKeyEnv.hidden = fbIsOllama;
  if (els.drwWrapFallbackApiKey) els.drwWrapFallbackApiKey.hidden = fbIsOllama;
}

function syncDualBrainUi(dbObj, { forceInputs = false } = {}) {
  if (!dbObj || typeof dbObj !== 'object') return;
  dualBrainState = { ...dbObj };
  const enabled = Boolean(dbObj.enabled);
  const mode = String(dbObj.mode || 'off');
  const fastBackend = String(dbObj.fast_backend || 'openai_compat');
  const dr = dbObj.decision_router || {};
  const fb = dbObj.fallback || {};
  if (els.drwChkDualBrain) {
    els.drwChkDualBrain.checked = enabled;
    els.drwChkDualBrain.disabled = false;
  }
  if (els.dualBrainCard) {
    els.dualBrainCard.classList.toggle('enabled', Boolean(dbObj.effective_active));
    els.dualBrainCard.classList.toggle('is-fallback', mode === 'fallback_single_orca');
  }
  if (els.drwDecisionRouterBadge) {
    const drName = String(dr.backend || 'rules');
    els.drwDecisionRouterBadge.textContent = drName === 'ollama_d1_omni'
      ? 'd1-omni · CPU'
      : (drName === 'jev_compat' ? 'Jev 云端' : 'rules');
  }
  if (els.drwFallbackBadge) {
    if (fb.configured) {
      els.drwFallbackBadge.textContent = `${fb.effective_model || fb.fast_backend}`;
    } else {
      els.drwFallbackBadge.textContent = '未配置';
    }
  }
  if (els.dualBrainBadge) {
    const fbTag = fastBackend === 'gemini_native'
      ? 'Gemini'
      : (fastBackend === 'ollama' ? 'Ollama' : 'SSE');
    if (!enabled) {
      els.dualBrainBadge.textContent = '已关闭';
    } else if (mode === 'active') {
      const bg = dbObj.active_bg_task;
      els.dualBrainBadge.textContent = bg
        ? `双脑运行中 · 后台${bg.current_stage_label || '处理中'}`
        : `双脑就绪 · ${fbTag}${fb.configured ? '+备选' : ''}`;
    } else if (mode === 'fallback_single_orca') {
      els.dualBrainBadge.textContent = '回退单脑';
    } else {
      els.dualBrainBadge.textContent = '直连模式';
    }
  }
  if (els.dualBrainHint) {
    els.dualBrainHint.classList.toggle('warn', mode === 'fallback_single_orca');
    if (!enabled) {
      els.dualBrainHint.textContent = '前置决策层精准分流（提醒/实时/代码/画图并行派后台 Orca），快脑支持 Gemini 原生 Keep-Alive 主力与备选 429/5xx 自动切换，未配置时优雅回退单脑。';
    } else if (mode === 'fallback_single_orca') {
      els.dualBrainHint.textContent = dbObj.fallback_reason || '未配置快脑流式端点，已优雅回退现役 Orca 单脑模式（零报错）；填写端点后立即启用双脑。';
    } else if (mode === 'active') {
      const turnCnt = Number(dbObj.ledger?.turn_count || 0);
      const hasOc = Boolean(dbObj.ledger?.open_commitment && ['running', 'steered', 'waiting_idle'].includes(dbObj.ledger.open_commitment.status));
      const failoverTag = fb.configured ? ' · 备选就绪' : '';
      const warmTag = dbObj.primary_warmup?.warmed_up ? ' · Keep-Alive已预热' : '';
      els.dualBrainHint.textContent = `三层架构已激活（决策 ${dr.backend || 'rules'}${failoverTag}${warmTag} · 账本 ${turnCnt}/6 轮${hasOc ? ' · 后台执行中' : ''}）。`;
    } else {
      els.dualBrainHint.textContent = dbObj.fallback_reason || '当前使用直连对话后端。';
    }
  }
  if (forceInputs || !dualBrainDirty) {
    if (els.drwSelDecisionRouter) els.drwSelDecisionRouter.value = String(dr.backend || 'rules');
    if (els.drwFDecisionTimeout) els.drwFDecisionTimeout.value = String(dr.timeout_ms ?? 800);
    if (els.drwFDecisionOllamaUrl) els.drwFDecisionOllamaUrl.value = dr.ollama_base_url || 'http://127.0.0.1:11434';
    if (els.drwFDecisionOllamaModel) els.drwFDecisionOllamaModel.value = dr.ollama_model || 'd1-omni:600m';
    if (els.drwFDecisionJevUrl) els.drwFDecisionJevUrl.value = dr.jev_base_url || '';
    if (els.drwFDecisionJevKeyEnv) els.drwFDecisionJevKeyEnv.value = dr.jev_api_key_env || 'JEV_API_KEY';

    if (els.drwSelFastBackend) els.drwSelFastBackend.value = fastBackend;
    if (els.drwFFastBaseUrl) els.drwFFastBaseUrl.value = dbObj.base_url || '';
    if (els.drwFFastModel) els.drwFFastModel.value = dbObj.model || '';
    if (els.drwFFastApiKeyEnv) els.drwFFastApiKeyEnv.value = dbObj.api_key_env || 'OPENAI_API_KEY';
    if (els.drwSelFastThinkingLevel) els.drwSelFastThinkingLevel.value = String(dbObj.thinking_level ?? 'minimal');
    if (els.drwFFastThinkingBudget) {
      els.drwFFastThinkingBudget.value = (dbObj.thinking_budget === null || dbObj.thinking_budget === undefined) ? '' : String(dbObj.thinking_budget);
    }
    if (els.drwSelFastReasoningEffort) els.drwSelFastReasoningEffort.value = String(dbObj.reasoning_effort || '');
    if (els.drwSelFastEnableThinking) {
      els.drwSelFastEnableThinking.value = dbObj.enable_thinking === false ? 'false' : (dbObj.enable_thinking === true ? 'true' : '');
    }

    if (els.drwSelFallbackBackend) els.drwSelFallbackBackend.value = String(fb.fast_backend || 'openai_compat');
    if (els.drwFFallbackModel) els.drwFFallbackModel.value = fb.model || '';
    if (els.drwFFallbackBaseUrl) els.drwFFallbackBaseUrl.value = fb.base_url || '';
    if (els.drwSelFallbackReasoningEffort) els.drwSelFallbackReasoningEffort.value = String(fb.reasoning_effort ?? 'low');
    if (els.drwSelFallbackEnableThinking) {
      els.drwSelFallbackEnableThinking.value = fb.enable_thinking === false ? 'false' : (fb.enable_thinking === true ? 'true' : '');
    }
    if (els.drwFFallbackApiKeyEnv) els.drwFFallbackApiKeyEnv.value = fb.api_key_env || 'ZHIPU_API_KEY';
  }
  updateDualBrainFieldVisibility();
  if (els.drwFFastApiKey) {
    const src = String(dbObj.api_key_source || 'none');
    els.drwFFastApiKey.value = '';
    els.drwFFastApiKey.placeholder = src === 'runtime'
      ? '已设置内存密钥（留空保持）'
      : (src.startsWith('env:') ? `已读 ${src.slice(4)}` : '留空读环境变量');
  }
  if (els.drwFFallbackApiKey) {
    const fsrc = String(fb.api_key_source || 'none');
    els.drwFFallbackApiKey.value = '';
    els.drwFFallbackApiKey.placeholder = fsrc === 'runtime'
      ? '已设置备选内存密钥'
      : (fsrc.startsWith('env:') ? `已读 ${fsrc.slice(4)}` : '留空读环境变量');
  }
  renderTitlebarMeta();
}

function syncChatBackendUi(msg) {
  if (!msg) return;
  if (typeof msg.chat_backend === 'string' && msg.chat_backend) {
    chatBackend = msg.chat_backend;
  }
  if (Array.isArray(msg.chat_backends_supported) && msg.chat_backends_supported.length) {
    chatBackendsSupported = msg.chat_backends_supported;
  }
  if (msg.chat_backend_config && typeof msg.chat_backend_config === 'object') {
    chatBackendConfig = msg.chat_backend_config;
  }
  for (const sel of [els.selChatBackend, els.drwSelChatBackend]) {
    if (sel) {
      sel.value = chatBackend;
      sel.disabled = false;
    }
  }
  if (els.whisperBackend) {
    if (chatBackend === 'orca' && orcaTarget?.short_name) {
      els.whisperBackend.textContent = `Orca · ${orcaTarget.short_name}`;
      els.whisperBackend.title = orcaCommandMode
        ? `当前绑定：${orcaTarget.name || orcaTarget.short_name}（完整 Agent 命令模式 · 点击切换）`
        : `当前绑定：${orcaTarget.name || orcaTarget.short_name}（隔离纯聊模式 · 点击切换）`;
    } else {
      els.whisperBackend.textContent = BACKEND_SHORT_LABELS[chatBackend] || chatBackend;
      els.whisperBackend.title = '点击切换对话后端或 Orca 目标会话';
    }
  }
  if (els.drwOrcaTargetCard) {
    els.drwOrcaTargetCard.hidden = chatBackend !== 'orca';
  }
  const configurable = chatBackend === 'openai_compat' || chatBackend === 'ollama' || chatBackend === 'gemini_native';
  for (const btn of [els.btnBackendConfig, els.drwBtnBackendConfig]) {
    if (btn) btn.hidden = !configurable;
  }
  if (!configurable) {
    for (const panel of [els.backendConfigPanel, els.drwBackendConfigPanel]) {
      if (panel) panel.hidden = true;
    }
    els.btnBackendConfig?.setAttribute('aria-expanded', 'false');
    els.drwBtnBackendConfig?.setAttribute('aria-expanded', 'false');
  }
  if (configurable && chatBackendConfig) {
    const cfg = chatBackend === 'gemini_native'
      ? chatBackendConfig.gemini_native
      : (chatBackend === 'openai_compat' ? chatBackendConfig.openai_compat : chatBackendConfig.ollama);
    if (cfg) {
      if (els.fBackendBaseUrl) els.fBackendBaseUrl.value = cfg.base_url || '';
      if (els.drwFBackendBaseUrl) els.drwFBackendBaseUrl.value = cfg.base_url || '';
      if (els.fBackendModel) els.fBackendModel.value = cfg.model || '';
      if (els.drwFBackendModel) els.drwFBackendModel.value = cfg.model || '';
    }
    const hideKey = chatBackend === 'ollama';
    if (els.wrapBackendApiKey) els.wrapBackendApiKey.hidden = hideKey;
    if (els.drwWrapBackendApiKey) els.drwWrapBackendApiKey.hidden = hideKey;
    const src = (cfg?.api_key_source) || 'none';
    const placeholder = src === 'runtime'
      ? '已设置内存密钥（留空保持不变）'
      : (src.startsWith('env') ? '已读取环境变量密钥（可留空）' : (chatBackend === 'gemini_native' ? '留空读 GEMINI_API_KEY' : '留空读 OPENAI_API_KEY'));
      for (const inp of [els.fBackendApiKey, els.drwFBackendApiKey]) {
      if (inp) {
        inp.value = '';
        inp.placeholder = placeholder;
      }
    }
  }
  renderTitlebarMeta();
}

function syncOrcaTargetsUi(msg) {
  if (!msg) return;
  if (msg.orca_target && typeof msg.orca_target === 'object') {
    orcaTarget = msg.orca_target;
  }
  if (Array.isArray(msg.orca_targets)) {
    orcaTargets = msg.orca_targets;
  }
  if (typeof msg.orca_command_mode === 'boolean') {
    orcaCommandMode = msg.orca_command_mode;
  } else if (orcaTarget) {
    orcaCommandMode = Boolean(orcaTarget.command_mode);
  }
  if (typeof msg.orca_targets_discovery_ok === 'boolean') {
    orcaTargetsDiscoveryOk = msg.orca_targets_discovery_ok;
  }
  if (typeof msg.orca_targets_error === 'string') {
    orcaTargetsError = msg.orca_targets_error;
  }

  if (els.drwOrcaTargetCard) {
    els.drwOrcaTargetCard.hidden = chatBackend !== 'orca';
  }
  if (els.drwOrcaModeChip) {
    els.drwOrcaModeChip.textContent = orcaCommandMode ? '完整命令模式' : '隔离纯聊';
    els.drwOrcaModeChip.classList.toggle('is-cmd', orcaCommandMode);
  }
  if (els.drwSelOrcaTarget) {
    const selectedId = orcaTarget?.id || 'isolated:dedicated';
    const bots = orcaTargets.filter((t) => t.kind === 'bot');
    const sessions = orcaTargets.filter((t) => t.kind === 'session');
    const isolated = orcaTargets.filter((t) => t.kind === 'isolated');

    els.drwSelOrcaTarget.replaceChildren();
    const appendGroup = (label, items) => {
      if (!items.length) return;
      const grp = document.createElement('optgroup');
      grp.label = label;
      for (const item of items) {
        const opt = document.createElement('option');
        opt.value = item.id;
        opt.textContent = item.name || item.short_name || item.id;
        if (item.available === false) opt.textContent += '（暂不可用）';
        grp.appendChild(opt);
      }
      els.drwSelOrcaTarget.appendChild(grp);
    };

    appendGroup('Bot Home（完整 Agent 命令模式）', bots);
    appendGroup('活跃工作区会话（完整命令模式）', sessions);
    appendGroup('隔离测试会话', isolated);

    if (!els.drwSelOrcaTarget.options.length) {
      const opt = document.createElement('option');
      opt.value = selectedId;
      opt.textContent = orcaTarget?.name || orcaTarget?.short_name || selectedId;
      els.drwSelOrcaTarget.appendChild(opt);
    } else if (!Array.from(els.drwSelOrcaTarget.options).some((o) => o.value === selectedId)) {
      const opt = document.createElement('option');
      opt.value = selectedId;
      opt.textContent = orcaTarget?.name || orcaTarget?.short_name || selectedId;
      els.drwSelOrcaTarget.appendChild(opt);
    }
    els.drwSelOrcaTarget.value = selectedId;
  }

  if (els.drwOrcaTargetHint) {
    els.drwOrcaTargetHint.classList.remove('warn');
    if (orcaTargetsError && !orcaTarget?.available) {
      els.drwOrcaTargetHint.classList.add('warn');
      els.drwOrcaTargetHint.textContent = `目标列表发现异常：${orcaTargetsError}（可点击「刷新列表」重试）`;
    } else if (orcaCommandMode) {
      const name = orcaTarget?.short_name || orcaTarget?.name || '目标会话';
      els.drwOrcaTargetHint.textContent = `已绑定「${name}」：原文直发，联网/查文件/跑命令/派子 Agent 全开；仅高危删除/强推/外发弹出二次确认。`;
    } else {
      els.drwOrcaTargetHint.textContent = '当前为隔离纯聊测试会话（禁工具、禁联网）；可在上方切回「parasite」或「agent 开发」等 Bot。';
    }
  }

  if (els.whisperBackend && chatBackend === 'orca') {
    const shortName = orcaTarget?.short_name || '';
    els.whisperBackend.textContent = shortName ? `Orca · ${shortName}` : 'Orca';
    els.whisperBackend.title = orcaCommandMode
      ? `当前绑定：${orcaTarget?.name || shortName}（完整 Agent 命令模式 · 点击切换）`
      : `当前绑定：${orcaTarget?.name || shortName || '隔离纯聊'}（隔离纯聊模式 · 点击切换）`;
  }
  renderBotSwitcher();
  renderTitlebarMeta();
}

function setBackendConfigMsg(text, isErr = false) {
  for (const el of [els.backendConfigMsg, els.drwBackendConfigMsg]) {
    if (!el) continue;
    el.textContent = text;
    el.classList.toggle('err', isErr);
  }
}

function showChatConfirmation(show, { highRisk = false, riskReason = '', targetName = '' } = {}) {
  clearTimeout(chatConfirmationTimer);
  pendingConfirmHighRisk = Boolean(show && highRisk);
  if (els.confirmStrip) {
    els.confirmStrip.hidden = !show;
    els.confirmStrip.classList.toggle('is-high-risk', pendingConfirmHighRisk);
  }
  els.btnConfirmChat.hidden = !show;
  els.btnConfirmChat.classList.toggle('is-high-risk', pendingConfirmHighRisk);
  if (show) {
    const dest = targetName || (orcaCommandMode && orcaTarget?.short_name ? orcaTarget.short_name : '专用语音 Chat');
    if (highRisk) {
      if (els.confirmText) {
        els.confirmText.textContent = riskReason
          ? `⚠ 高危操作拦截（${riskReason}）→ ${dest}`
          : `⚠ 高危操作需确认 → ${dest}`;
      }
      els.btnConfirmChat.textContent = riskReason
        ? `⚠ 确认高危操作（${riskReason}）→ 发送至 ${dest}`
        : `⚠ 确认高危操作并发送至 ${dest}`;
    } else {
      if (els.confirmText) {
        els.confirmText.textContent = `确认发送本轮文字到 ${dest}`;
      }
      els.btnConfirmChat.textContent = `确认发送本轮文字到${dest}`;
    }
    chatConfirmationTimer = setTimeout(() => showChatConfirmation(false), 90000);
  }
}

function sendWs(obj) {
  sentWsSeq += 1;
  sentWsCommands.push({ seq: sentWsSeq, type: obj?.type || '', discard: Boolean(obj?.discard), monoMs: Number(performance.now().toFixed(2)) });
  if (sentWsCommands.length > 40) sentWsCommands.shift();
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(obj));
  }
}

// ── WebSocket Connection ──
function connectWs() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  ws = new WebSocket(`${proto}//${location.host}/ws`);
  ws.binaryType = 'arraybuffer';

  ws.onmessage = (ev) => {
    if (ev.data instanceof ArrayBuffer) {
      player.enqueuePcmFrame(ev.data);
      return;
    }
    let msg;
    try {
      msg = JSON.parse(ev.data);
    } catch {
      return;
    }

    if (msg.type === 'init') {
      currentGeneration = msg.generation || 0;
      backendVersion = Number(msg.backend_version || 1);
      if (typeof msg.asr_warmed_up === 'boolean') asrWarmedUp = msg.asr_warmed_up;
      if (msg.asr_warmup_ms != null) asrWarmupMs = Number(msg.asr_warmup_ms);
      autoSendOnRelease = msg.auto_send_on_release === true;
      if (els.ordinarySendRule) {
        els.ordinarySendRule.textContent = autoSendOnRelease
          ? '普通对话下松手识别后自动发送转写；录音与离线识别始终留在本机。'
          : '未为本机授权自动发送，普通对话需核对后确认发送。';
      }
      activeVoiceCheck = msg.active_voice_check || null;
      player.setActiveGeneration(currentGeneration);
      els.chkAllowChat.disabled = backendVersion < 5;
      if (els.drwChkAllowChat) els.drwChkAllowChat.disabled = backendVersion < 5;
      syncChatPolicyUi(backendVersion >= 5 && Boolean(msg.allow_chat));
      syncContinuousModeUi(
        Boolean(msg.continuous_mode),
        msg.continuous_state || 'off',
        msg.continuous_config || null,
        msg.continuous_barge_in_stage || '',
      );
      syncChatBackendUi(msg);
      syncOrcaTargetsUi(msg);
      if (msg.orca_automations) renderCalendarAndAutomations(msg.orca_automations);
      if (Array.isArray(msg.task_queue)) renderTaskQueue(msg.task_queue);
      if (Array.isArray(msg.session_log)) {
        sessionLog = msg.session_log.slice(-60);
        renderSessionLog();
      }
      if (msg.dual_brain) {
        syncDualBrainUi(msg.dual_brain, { forceInputs: true });
        sphere.setBgTaskActive?.(Boolean(msg.dual_brain.active_bg_task) || taskQueue.some((t) => t.status === 'running'));
      }
      if (msg.voice_engine_mode || msg.gemini_live) {
        syncVoiceEngineUi(msg.voice_engine_mode || msg.gemini_live?.voice_engine_mode, msg.gemini_live || null, { forceInputs: true });
      }
      if (msg.user_habits) {
        syncUserHabitsUi(msg.user_habits);
      }
      if (msg.desktop_control) {
        syncDesktopControlUi(msg.desktop_control);
      }
      if (msg.session_resumption) {
        sessionResumptionState = msg.session_resumption;
      } else if (msg.gemini_live?.session_resumption) {
        sessionResumptionState = msg.gemini_live.session_resumption;
      }
      if (msg.screen_vision) {
        syncScreenVisionUi(msg.screen_vision);
      }
      if (msg.audio_purifier) {
        syncAudioPurifierUi(msg.audio_purifier);
      }
      if (msg.window_handoff && typeof msg.window_handoff === 'object') {
        windowHandoffState = { ...windowHandoffState, ...msg.window_handoff };
      }
      syncDoNotDisturbUi(
        typeof msg.do_not_disturb === 'boolean'
          ? msg.do_not_disturb
          : Boolean(msg.window_handoff?.do_not_disturb),
      );
      if (msg.thinking_filler) syncThinkingFillerUi(msg.thinking_filler);
      if (msg.tts_generation_mode) syncTtsModeUi(msg.tts_generation_mode);
      if (msg.smart_turn) syncSmartTurnUi(msg.smart_turn);
      if (msg.hotwords) syncHotwordsUi(msg.hotwords, { forceTextarea: true });
      if (msg.latency_profiler || msg.last_turn_latency) {
        syncLatencyUi(msg.latency_profiler, msg.last_turn_latency || null);
      }
      if (msg.progress_companion) {
        progressCompanionConfig = msg.progress_companion;
        if (msg.progress_companion.active_task) {
          taskProgressState = msg.progress_companion.active_task;
        }
      }
      updateBreezeHealth(msg.breeze);
      if (msg.presets) renderPresets(msg.presets);
      els.turnTranscript.textContent = msg.transcript || '—';
      els.turnResult.textContent = msg.result || '—';
      syncTurnVisibility();
      lastRoute = msg.route || '';
      lastReasonCode = msg.reason_code || '';
      applyBackendState(msg.state || 'idle', msg.detail || '默认不开麦，录音与识别仅留本机', {
        generation: currentGeneration,
        phase: msg.phase || '',
        energyReset: true,
        error: msg.error || '',
        errorCode: msg.error_code || '',
      });
      if (backendVersion < 5) {
        showAlert('当前仍连接旧版语音后端。请在待机时关窗，再重新运行 start_voice_companion.cmd。');
      } else {
        const pendingRisk = msg.chat_confirmation_risk || null;
        showChatConfirmation(Boolean(msg.chat_confirmation) && els.chkAllowChat.checked, {
          highRisk: Boolean(pendingRisk),
          riskReason: pendingRisk?.reason || '',
          targetName: msg.orca_target?.short_name || '',
        });
        refreshBreezeVoices();
      }
      return;
    }

    if (msg.type === 'state') {
      if (typeof msg.asr_warmed_up === 'boolean') asrWarmedUp = msg.asr_warmed_up;
      if (msg.asr_warmup_ms != null) asrWarmupMs = Number(msg.asr_warmup_ms);
      const msgGen = Number(msg.generation ?? -1);
      if (msgGen < currentGeneration) {
        droppedStaleStateEvents++;
        return;
      }
      if (msgGen > currentGeneration) {
        currentGeneration = msgGen;
        player.setActiveGeneration(msgGen);
      }
      applyBackendState(msg.state, msg.detail, {
        generation: currentGeneration,
        phase: msg.phase || '',
        isDemo: false,
        energyReset: Boolean(msg.energy_reset),
        error: msg.error || '',
        errorCode: msg.error_code || '',
      });
      return;
    }

    if (msg.type === 'mic_metrics') {
      if (Number(msg.generation) !== currentGeneration || (currentState !== 'recording' && currentPhase !== 'live_duplex')) {
        return;
      }
      latestMicMetrics = {
        active: (msg.level || 0) > 0.002,
        rms: msg.rms || 0,
        level: msg.level || 0,
        db: msg.db ?? -96,
        low: msg.low || 0,
        mid: msg.mid || 0,
        high: msg.high || 0,
        pitch_hz: msg.pitch_hz || 0,
        pitch_norm: msg.pitch_norm || 0,
        voiced: msg.voiced || 0,
      };
      if (typeof msg.elapsed_s === 'number') {
        els.pttText.textContent = `聆听 ${msg.elapsed_s.toFixed(1)}s`;
        if (els.pttKbd) els.pttKbd.textContent = `${msg.max_s || 15}s`;
      }
      return;
    }

    if (msg.type === 'turn') {
      if (Number(msg.generation) < currentGeneration) return;
      if (typeof msg.transcript === 'string') {
        els.turnTranscript.textContent = msg.transcript || '—';
      }
      if (typeof msg.result === 'string') {
        els.turnResult.textContent = msg.result || '—';
        if (currentState === 'speaking' && isMeaningfulText(msg.result)) {
          showMiniOrbBubble(msg.result);
        }
      }
      syncTurnVisibility();
      if (typeof msg.route === 'string') {
        lastRoute = msg.route;
      }
      if (typeof msg.reason_code === 'string') {
        lastReasonCode = msg.reason_code;
      }
      return;
    }

    if (msg.type === 'piece_end') {
      player.markPieceEnded(Number(msg.generation), Number(msg.piece_index), Number(msg.piece_count));
      return;
    }

    if (msg.type === 'stream_end') {
      player.markStreamEnded(Number(msg.generation));
      return;
    }

    if (msg.type === 'continuous_mode') {
      syncContinuousModeUi(
        Boolean(msg.enabled),
        msg.state || 'off',
        msg.config || null,
        msg.barge_in_stage || '',
      );
      syncMiniOrbMenuBadges();
      if (msg.smart_turn) syncSmartTurnUi(msg.smart_turn);
      if (msg.error) showAlert(msg.error);
      return;
    }

    if (msg.type === 'smart_turn_updated') {
      if (msg.smart_turn) syncSmartTurnUi(msg.smart_turn);
      return;
    }

    if (msg.type === 'hotwords_updated') {
      if (msg.hotwords) syncHotwordsUi(msg.hotwords);
      return;
    }

    if (msg.type === 'hotwords_error') {
      if (els.drwHotwordsMsg) {
        els.drwHotwordsMsg.textContent = msg.error || '热词更新失败';
        els.drwHotwordsMsg.classList.add('err');
      }
      return;
    }

    if (msg.type === 'latency_updated') {
      syncLatencyUi(msg.latency_profiler || latencyProfilerState, msg.last_turn_latency || null);
      return;
    }

    if (msg.type === 'do_not_disturb_updated') {
      syncDoNotDisturbUi(Boolean(msg.do_not_disturb));
      if (msg.window_handoff && typeof msg.window_handoff === 'object') {
        windowHandoffState = { ...windowHandoffState, ...msg.window_handoff };
      }
      return;
    }

    if (msg.type === 'deliverable_notice') {
      lastDeliverableNotice = msg;
      if (typeof msg.dnd_suppressed_switch_count === 'number') {
        windowHandoffState = {
          ...windowHandoffState,
          dnd_suppressed_switch_count: msg.dnd_suppressed_switch_count,
        };
      }
      if (msg.message) {
        flashStageEvent(msg.message);
        if (currentState !== 'speaking') {
          showMiniOrbBubble(msg.message, { autoFadeMs: MINI_ORB_BUBBLE_FADE_MS });
        }
      }
      return;
    }

    if (msg.type === 'window_handoff') {
      if (msg.generation != null && Number(msg.generation) < currentGeneration) return;
      lastWindowHandoffEvent = msg;
      if (msg.action === 'switch_to_orca') {
        releasedCapture = false;
        windowHandoffState = {
          ...windowHandoffState,
          current_focus: 'orca',
          switch_to_orca_count: Number(windowHandoffState.switch_to_orca_count || 0) + 1,
          last_deliverable: msg.deliverable || windowHandoffState.last_deliverable,
        };
      } else if (msg.action === 'restore_parasite') {
        windowHandoffState = {
          ...windowHandoffState,
          current_focus: 'parasite',
          restore_parasite_count: Number(windowHandoffState.restore_parasite_count || 0) + 1,
        };
      }
      return;
    }

    if (msg.type === 'dual_brain_updated') {
      if (msg.dual_brain) syncDualBrainUi(msg.dual_brain);
      return;
    }

    if (msg.type === 'dual_brain_error') {
      setDualBrainMsg(msg.error || '双脑配置无效', true);
      showAlert(msg.error || '双脑配置保存失败');
      return;
    }

    if (msg.type === 'voice_engine_updated') {
      if (msg.gemini_live?.session_resumption) {
        sessionResumptionState = msg.gemini_live.session_resumption;
      }
      syncVoiceEngineUi(msg.voice_engine_mode, msg.gemini_live || null, { animate: true });
      if (screenVisionState) {
        const nextLiveActive = msg.voice_engine_mode === 'gemini_live';
        const nextLiveConnected = Boolean(msg.gemini_live?.connected);
        syncScreenVisionUi({
          ...screenVisionState,
          live_mode_active: nextLiveActive,
          live_connected: nextLiveConnected,
          continuous_watch_running: (nextLiveActive && nextLiveConnected)
            ? Boolean(screenVisionState.continuous_watch_running)
            : false,
        });
      }
      if (msg.error) {
        setGeminiLiveMsg(msg.error, true);
      }
      return;
    }

    if (msg.type === 'voice_engine_error') {
      setGeminiLiveMsg(msg.error || '语音引擎配置无效', true);
      showAlert(msg.error || '语音引擎配置保存失败');
      return;
    }

    if (msg.type === 'desktop_control_updated') {
      if (msg.desktop_control) {
        syncDesktopControlUi(msg.desktop_control);
        sphere.setDesktopActActive?.(Boolean(msg.desktop_control.desktop_act_active || msg.desktop_control.running_tool === 'desktop_act'));
        notifyHostOrbActivity();
      }
      if (msg.session_resumption) {
        sessionResumptionState = msg.session_resumption;
      } else if (msg.gemini_live?.session_resumption) {
        sessionResumptionState = msg.gemini_live.session_resumption;
      }
      if (msg.screen_vision) {
        syncScreenVisionUi(msg.screen_vision);
      }
      if (msg.audio_purifier) {
        syncAudioPurifierUi(msg.audio_purifier);
      }
      return;
    }

    if (msg.type === 'desktop_act_status') {
      sphere.setDesktopActActive?.(Boolean(msg.active));
      if (msg.gui_agent && typeof msg.gui_agent === 'object' && desktopControlState) {
        desktopControlState = {
          ...desktopControlState,
          desktop_act_active: Boolean(msg.active),
          gui_agent: {
            ...(desktopControlState.gui_agent || {}),
            active: Boolean(msg.active),
            current_round: Number(msg.gui_agent.round || 0),
            max_rounds: Number(msg.gui_agent.max_rounds || desktopControlState.gui_agent?.max_rounds || 6),
            current_model: msg.gui_agent.model || desktopControlState.gui_agent?.primary_model || '',
            current_goal: msg.gui_agent.goal || '',
            ...(msg.gui_agent.token_usage ? { token_usage: msg.gui_agent.token_usage } : {}),
          },
        };
        syncDesktopControlUi(desktopControlState);
      }
      notifyHostOrbActivity();
      return;
    }

    if (msg.type === 'desktop_window_disambiguation') {
      if (msg.active && Array.isArray(msg.candidates) && msg.candidates.length >= 2) {
        renderWindowDisambiguation(msg);
      } else {
        hideWindowDisambiguation();
      }
      return;
    }

    if (msg.type === 'desktop_action_event') {
      desktopActionEventsCount += 1;
      if (msg.event && typeof msg.event === 'object') {
        lastDesktopActionEvent = msg.event;
      }
      if (msg.desktop_control) {
        syncDesktopControlUi(msg.desktop_control, msg.event || null);
      }
      const ev = msg.event || {};
      if (ev.status === 'disambiguation_required') {
        const d = ev.detail || {};
        if (Array.isArray(d.candidates) && d.candidates.length >= 2 && d.selection_token) {
          renderWindowDisambiguation({
            query: d.query || '',
            tool: d.tool || ev.tool || 'desktop_focus_window',
            candidates: d.candidates,
            selection_token: d.selection_token,
            expires_in_s: d.expires_in_s || 30,
            message: ev.summary || '',
          });
        }
      } else if (ev.status === 'pending_confirmation' && ev.summary) {
        flashStageEvent(`高风险待确认：${ev.summary}`);
      } else if (ev.status === 'emergency_stopped') {
        hideWindowDisambiguation();
        const d = ev.detail || {};
        if (d.reason === 'manual_emergency_stop' || (d.cleared_tokens || 0) > 0 || (d.aborted_queued_actions || 0) > 0) {
          flashStageEvent(ev.summary || '桌面快手已急停');
        }
      }
      return;
    }

    if (msg.type === 'desktop_control_error') {
      showAlert(msg.error || '桌面快手配置保存失败');
      return;
    }

    if (msg.type === 'speculative_early_act_event') {
      const ev = msg.event && typeof msg.event === 'object' ? msg.event : {};
      if (msg.desktop_control) {
        syncDesktopControlUi(msg.desktop_control, ev.status === 'executed' ? { ...ev, status: 'speculative' } : null);
      } else if (msg.speculative_early_act && desktopControlState) {
        syncDesktopControlUi(
          {
            ...desktopControlState,
            speculative_early_act: msg.speculative_early_act,
            speculative_early_act_enabled: Boolean(msg.speculative_early_act.enabled),
          },
          ev.status === 'executed' ? { ...ev, status: 'speculative' } : null
        );
      }
      if (ev.status === 'executed' && ev.summary) {
        flashStageEvent(ev.summary);
        if (els.statusDetail) {
          els.statusDetail.textContent = ev.summary;
        }
      }
      return;
    }

    if (msg.type === 'screen_vision_updated') {
      if (msg.screen_vision) {
        syncScreenVisionUi(msg.screen_vision);
      }
      if (msg.audio_purifier) {
        syncAudioPurifierUi(msg.audio_purifier);
      }
      return;
    }

    if (msg.type === 'screen_vision_event') {
      screenVisionEventsCount += 1;
      if (msg.event && typeof msg.event === 'object') {
        lastScreenVisionEvent = msg.event;
      }
      if (msg.screen_vision) {
        syncScreenVisionUi(msg.screen_vision, msg.event || null);
      }
      const ev = msg.event || {};
      if (ev.status === 'blocked' && ev.summary) {
        flashStageEvent(ev.summary);
      } else if (ev.status === 'sent' && ev.trigger !== 'continuous_watch') {
        triggerQuickPeekDeduped(1300);
        if (ev.summary) {
          flashStageEvent(ev.summary);
          if (document.documentElement.dataset.layout === 'mini_orb') {
            showMiniOrbBubble(ev.summary, { autoFadeMs: 2000 });
          }
        }
      }
      return;
    }

    if (msg.type === 'screen_vision_error') {
      showAlert(msg.error || '屏幕视觉操作失败');
      return;
    }

    if (msg.type === 'audio_purifier_updated') {
      if (msg.audio_purifier) {
        syncAudioPurifierUi(msg.audio_purifier);
      }
      return;
    }

    if (msg.type === 'audio_purifier_event') {
      audioPurifierEventsCount += 1;
      if (msg.event && typeof msg.event === 'object') {
        lastAudioPurifierEvent = msg.event;
      }
      if (msg.audio_purifier) {
        syncAudioPurifierUi(msg.audio_purifier, msg.event || null);
      }
      const ev = msg.event || {};
      if (ev.kind === 'non_owner_blocked' && ev.summary) {
        flashStageEvent(ev.summary);
      } else if (ev.kind === 'enroll_completed' && ev.summary) {
        flashStageEvent('主人声纹录入完成，声纹门禁已开启');
      }
      return;
    }

    if (msg.type === 'audio_purifier_error') {
      showAlert(msg.error || '音频净化配置操作失败');
      return;
    }

    if (msg.type === 'live_interrupted') {
      const msgGen = Number(msg.generation ?? (currentGeneration + 1));
      if (msgGen >= currentGeneration) {
        currentGeneration = msgGen;
        player.stop(msgGen);
        liveInterruptedCount += 1;
        triggerInterruptMicroReaction();
      }
      return;
    }

    if (msg.type === 'live_breeze_degraded') {
      liveBreezeDegradedCount += 1;
      const errDetail = msg.error || '本地 Breeze 服务离线或音色不可用';
      if (els.drwLiveBreezeFallbackBar) {
        els.drwLiveBreezeFallbackBar.hidden = false;
      }
      if (els.drwLiveBreezeFallbackText) {
        els.drwLiveBreezeFallbackText.textContent = `本地 Breeze 暂不可用：${errDetail}`;
      }
      showAlert(`本地 Breeze 暂不可用，Live 会话仍在线：${errDetail}`, { showFallbackNativeBtn: true, breezeCheck: true });
      return;
    }

    if (msg.type === 'user_habits_updated') {
      if (msg.user_habits) {
        syncUserHabitsUi(msg.user_habits);
      }
      return;
    }

    if (msg.type === 'user_habits_error') {
      setUserHabitsMsg(msg.error || '更新个人习惯失败', true);
      return;
    }

    if (msg.type === 'dual_brain_bg_status') {
      dualBrainBgEventsCount += 1;
      if (msg.dual_brain) syncDualBrainUi(msg.dual_brain);
      if (Array.isArray(msg.task_queue)) renderTaskQueue(msg.task_queue);
      sphere.setBgTaskActive?.(Boolean(msg.active) || Boolean(msg.dual_brain?.active_bg_task));
      notifyHostOrbActivity();
      if (msg.active && currentState === 'idle' && msg.target_label) {
        els.statusDetail.textContent = `后台任务执行中（${msg.target_label}）：语音通道空闲，随时可闲聊、问进度、改需求或喊停`;
      }
      return;
    }

    if (msg.type === 'orca_automations_updated') {
      if (msg.orca_automations) renderCalendarAndAutomations(msg.orca_automations);
      return;
    }

    if (msg.type === 'session_log_entry') {
      if (msg.entry) appendSessionLogEntry(msg.entry);
      return;
    }

    if (msg.type === 'text_input_error') {
      showAlert(msg.error || '发送文本消息失败');
      return;
    }

    if (msg.type === 'chat_backend_updated') {
      syncChatBackendUi(msg);
      setBackendConfigMsg(`已切换：${msg.chat_backend_name || msg.chat_backend}`, false);
      return;
    }

    if (msg.type === 'chat_backend_error') {
      setBackendConfigMsg(msg.error || '后端配置无效', true);
      showAlert(msg.error || '对话后端配置失败');
      return;
    }

    if (msg.type === 'orca_targets_updated') {
      syncOrcaTargetsUi(msg);
      return;
    }

    if (msg.type === 'orca_target_error') {
      showAlert(msg.error || '切换 Orca 目标会话失败');
      return;
    }

    if (msg.type === 'thinking_filler_updated') {
      if (msg.thinking_filler) syncThinkingFillerUi(msg.thinking_filler);
      return;
    }

    if (msg.type === 'thinking_filler_error') {
      showAlert(msg.error || '更新思考过渡语气词设置失败');
      return;
    }

    if (msg.type === 'thinking_filler') {
      if (Number(msg.generation) !== currentGeneration) return;
      fillerEventsCount += 1;
      lastFillerPhrase = String(msg.phrase || '');
      lastFillerIntent = String(msg.intent || '');
      player.unlock();
      return;
    }

    if (msg.type === 'task_progress') {
      taskProgressState = msg.active === false ? null : msg;
      if (msg.active === false) {
        renderTaskQueue(taskQueue.filter((t) => t.id !== msg.task_id));
      } else if (msg.task_id) {
        const elapsed = Math.max(0, Math.round(Number(msg.elapsed_s || 0)));
        const mm = String(Math.floor(elapsed / 60)).padStart(2, '0');
        const ss = String(elapsed % 60).padStart(2, '0');
        const updated = {
          id: msg.task_id,
          title: msg.user_text || msg.current_stage_label || '后台任务',
          status: 'running',
          stage: msg.current_stage_label || '执行中',
          meta: `${mm}:${ss}`,
        };
        const rest = taskQueue.filter((t) => t.id !== msg.task_id);
        renderTaskQueue([updated, ...rest]);
      }
      if (msg.active !== false && currentState === 'waiting' && msg.current_stage_label) {
        const secs = Math.max(1, Math.round(Number(msg.elapsed_s || 0)));
        els.statusDetail.textContent = `后台执行中：正在${msg.current_stage_label}（已耗时 ${secs}s，可随时开口问进度或改需求）`;
      }
      return;
    }

    if (msg.type === 'progress_milestone') {
      if (Number(msg.generation) !== currentGeneration) return;
      milestoneEventsCount += 1;
      lastMilestonePhrase = String(msg.phrase || '');
      if (currentState === 'waiting' && lastMilestonePhrase) {
        els.statusDetail.textContent = `进度播报：${lastMilestonePhrase}`;
      }
      player.unlock();
      return;
    }

    if (msg.type === 'tts_mode_error') {
      showAlert(msg.error || '切换语音生成模式失败');
      return;
    }

    if (msg.type === 'filler_stop') {
      player.stopFiller(msg.reason || 'backend_stop');
      return;
    }

    if (msg.type === 'filler_stream_end') {
      return;
    }

    if (msg.type === 'barge_in') {
      const nextGen = Number(msg.generation ?? currentGeneration + 1);
      bargeInCount += 1;
      lastBargeInStage = String(msg.stage || 'speaking');
      abortedStreamCount += Number(msg.aborted_requests || 0);
      if (nextGen >= currentGeneration) {
        currentGeneration = nextGen;
      }
      pendingPlayback = null;
      player.stop(currentGeneration);
      triggerInterruptMicroReaction();
      return;
    }

    if (msg.type === 'presets_updated' && msg.presets) {
      if (msg.active_voice_check) {
        activeVoiceCheck = msg.active_voice_check;
      }
      if (msg.thinking_filler) {
        syncThinkingFillerUi(msg.thinking_filler);
      }
      if (msg.tts_generation_mode) {
        syncTtsModeUi(msg.tts_generation_mode);
      }
      if (msg.gemini_live && typeof msg.gemini_live === 'object') {
        geminiLiveState = msg.gemini_live;
      }
      renderPresets(msg.presets);
      if (activeVoiceCheck && !activeVoiceCheck.valid && activeVoiceCheck.code !== 'breeze_offline') {
        showAlert(activeVoiceCheck.message, { showPresetsBtn: true });
      } else if (currentState !== 'error' && backendVersion >= 4) {
        hideAlert();
      }
      return;
    }

    if (msg.type === 'chat_policy') {
      els.chkAllowChat.disabled = backendVersion < 5;
      if (els.drwChkAllowChat) els.drwChkAllowChat.disabled = backendVersion < 5;
      syncChatPolicyUi(Boolean(msg.allow_chat));
      if (msg.error) showAlert(msg.error);
      return;
    }

    if (msg.type === 'chat_confirmation' && Number(msg.generation) === currentGeneration) {
      showChatConfirmation(els.chkAllowChat.checked, {
        highRisk: Boolean(msg.high_risk),
        riskReason: msg.risk_reason || '',
        targetName: msg.target_name || '',
      });
      if (els.chkAllowChat.checked) {
        const item = {
          id: `confirm-${currentGeneration}`,
          title: els.turnTranscript.textContent || '待确认操作',
          status: 'pending_confirm',
          stage: msg.risk_reason || '待确认',
          meta: '待确认',
          high_risk: Boolean(msg.high_risk),
        };
        renderTaskQueue([item, ...taskQueue.filter((t) => t.id !== item.id)]);
      }
      return;
    }

    if (msg.type === 'mic_fault' && msg.fault) {
      showAlert(msg.fault.message || '麦克风不可用');
      return;
    }

    if (msg.type === 'mic_recovered') {
      hideAlert();
      els.statusDetail.textContent = msg.detail || '麦克风设备已恢复';
      return;
    }

    if (msg.type === 'breeze_autostart') {
      if (msg.breeze) updateBreezeHealth(msg.breeze);
      refreshBreezeVoices();
      return;
    }

    if (msg.type === 'audio_error' && (msg.generation == null || Number(msg.generation) === currentGeneration)) {
      if (msg.generation != null) {
        player.stop(currentGeneration);
        pendingPlayback = null;
        sphere.snapZero();
      }
      showAlert(`Breeze 合成/播报提示：${msg.detail || '未知错误'}`, {
        showPresetsBtn: msg.code === 'voice_invalid',
        breezeCheck: ['breeze_offline', 'voice_invalid'].includes(msg.code),
      });
    }
  };

  ws.onclose = () => {
    visualMemory.reset();
    releasedCapture = false;
    activeHotkeySeq = null;
    if (heldBy) {
      heldBy = null;
      els.btnPtt.classList.remove('holding');
      els.pttText.textContent = '按住说话';
      if (els.pttKbd) els.pttKbd.textContent = 'F8';
    }
    els.chkAllowChat.disabled = true;
    if (els.drwChkAllowChat) els.drwChkAllowChat.disabled = true;
    if (els.chkContinuousMode) els.chkContinuousMode.disabled = true;
    if (els.drwChkContinuousMode) els.drwChkContinuousMode.disabled = true;
    showChatConfirmation(false);
    syncDemoControls();
    setTimeout(connectWs, 1200);
  };
}

// ── Push-to-Talk & Stop Actions ──
function isNativeGlobalF8Active() {
  return Boolean(window.__ORCA_WINDOW_SHELL__?.frameless && window.__ORCA_WINDOW_SHELL__?.globalHotkeyActive);
}

function beginHold(source, opts = {}) {
  const isGlobal = source === 'global-f8';
  const seq = typeof opts.seq === 'number' ? opts.seq : null;
  if (seq !== null && (activeHotkeySeq === seq || completedHotkeySeqs.has(seq))) return;
  if (heldBy || ws?.readyState !== WebSocket.OPEN) return;
  if (!isGlobal && document.hidden) return;
  showChatConfirmation(false);
  player.unlock();
  exitDemo();
  pendingPlayback = null;
  heldBy = source;
  lastCaptureSource = source;
  activeHotkeySeq = seq;
  syncDemoControls();
  player.stop(currentGeneration + 1);
  sphere.snapZero();
  els.btnPtt.classList.add('holding');
  els.pttText.textContent = '松开结束说话';
  if (els.pttKbd) els.pttKbd.textContent = 'REC';
  sendWs({ type: 'mic_down', source, ...(seq !== null ? { hotkey_seq: seq } : {}) });
}

function endHold(source, discard = false, reason = '', opts = {}) {
  if (heldBy !== source) return;
  const seq = typeof opts.seq === 'number' ? opts.seq : activeHotkeySeq;
  if (seq !== null && completedHotkeySeqs.has(seq)) return;
  if (seq !== null) {
    completedHotkeySeqs.add(seq);
    if (completedHotkeySeqs.size > 32) {
      const oldest = completedHotkeySeqs.values().next().value;
      completedHotkeySeqs.delete(oldest);
    }
  }
  heldBy = null;
  activeHotkeySeq = null;
  syncDemoControls();
  els.btnPtt.classList.remove('holding');
  els.pttText.textContent = '按住说话';
  if (els.pttKbd) els.pttKbd.textContent = 'F8';
  releasedCapture = !discard;
  sendWs({ type: 'mic_up', discard, reason, source, ...(seq !== null ? { hotkey_seq: seq } : {}) });
}

function isLocalAudioBusy() {
  const pStats = player.getStats();
  return Boolean(
    heldBy ||
    auditionInFlight ||
    pendingPlayback ||
    currentState === 'recording' ||
    currentState === 'speaking' ||
    pStats.pendingSamples > 0 ||
    pStats.activeNodeCount > 0 ||
    pStats.scheduledSegmentCount > 0
  );
}

function triggerStop(reason = '已停止本地录播（不取消已交给 Orca 的任务）', { withMicroReaction = true } = {}) {
  if (demoActive) {
    exitDemo();
    return;
  }
  const wasBusy = isLocalAudioBusy() || currentState === 'waiting' || currentState === 'transcribing';
  heldBy = null;
  activeHotkeySeq = null;
  auditionInFlight = false;
  currentGeneration += 1;
  player.stop(currentGeneration);
  latestMicMetrics = zeroMetrics();
  if (withMicroReaction && wasBusy) {
    triggerInterruptMicroReaction();
  } else {
    sphere.snapZero();
  }
  applyUiState('stopped', reason, { generation: currentGeneration, energyReset: true });
  visualMemory.reset();
  sendWs({ type: 'stop', reason });
}

// ── Quick Text Input Bar (Voice + Typing Unified -> Real Backend Route) ──
async function submitQuickText(rawText) {
  const text = String(rawText || '').trim();
  if (!text) return;
  showChatConfirmation(false);
  player.unlock();
  exitDemo();
  pendingPlayback = null;
  if (ws && ws.readyState === WebSocket.OPEN) {
    sendWs({ type: 'text_input', text, source: 'text_input' });
    return;
  }
  try {
    const res = await fetch('/api/text_input', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text, source: 'text_input' }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      showAlert(data.error || '发送文本消息失败');
    }
  } catch (err) {
    showAlert(`发送文本消息失败：${err?.message || err}`);
  }
}

els.quickTextForm?.addEventListener('submit', (e) => {
  e.preventDefault();
  if (!els.quickTextInput) return;
  const val = els.quickTextInput.value.trim();
  if (!val) return;
  if (visualMemory.followUp(e, val)) {
    els.quickTextInput.value = '';
    return;
  }
  // Local form only: never parse model output, transcription, or GUI tool arguments.
  if (/^\/take_note/i.test(val)) {
    const match = /^\/take_note\s+([^:：]+)[:：](.+)$/i.exec(val);
    if (!match) return showAlert('格式：/take_note Chrome：按 Ctrl+L 聚焦地址栏');
    const app = match[1].trim();
    const note = match[2].trim();
    if (!e.isTrusted || !window.confirm(`追加到「${app}」经验笔记？匹配时会发给 GUI 模型。\n${note}`)) return;
    postUserHabitsUpdate({ action: 'take_note', app_name: app, note, confirmed: true }).then((res) => {
      if (!res) showAlert(els.drwHabitsMsg?.textContent || '经验笔记保存失败');
      else if (els.quickTextInput.value.trim() === val) els.quickTextInput.value = '';
    });
    return;
  }
  els.quickTextInput.value = '';
  submitQuickText(val);
});

els.btnPtt.addEventListener('pointerdown', (e) => {
  e.preventDefault();
  els.btnPtt.setPointerCapture?.(e.pointerId);
  beginHold('pointer');
});

els.btnPtt.addEventListener('pointerup', () => endHold('pointer', false));
els.btnPtt.addEventListener('pointercancel', () => endHold('pointer', true, '触控中断，本次录音已丢弃'));

// Keyboard PTT support when focused on PTT button (Space / Enter)
els.btnPtt.addEventListener('keydown', (e) => {
  const isSpace = e.key === ' ' || e.key === 'Spacebar' || e.code === 'Space';
  const isEnter = e.key === 'Enter';
  if (isSpace || isEnter) {
    e.preventDefault();
    if (!e.repeat) {
      beginHold(isEnter ? 'ptt-enter' : 'ptt-space');
    }
  }
});

els.btnPtt.addEventListener('keyup', (e) => {
  const isSpace = e.key === ' ' || e.key === 'Spacebar' || e.code === 'Space';
  const isEnter = e.key === 'Enter';
  if (isSpace) {
    e.preventDefault();
    endHold('ptt-space', false);
  } else if (isEnter) {
    e.preventDefault();
    endHold('ptt-enter', false);
  }
});

els.btnPtt.addEventListener('blur', () => {
  if (heldBy === 'ptt-space' || heldBy === 'ptt-enter') {
    endHold(heldBy, true, '按钮失焦，本次录音已自动丢弃');
  }
});

els.btnStop.addEventListener('click', () => triggerStop());

function getDrawerFocusable() {
  const selector = [
    'button:not([disabled])',
    '[href]',
    'input:not([disabled]):not([type="hidden"])',
    'select:not([disabled])',
    'textarea:not([disabled])',
    'summary',
    '[tabindex]:not([tabindex="-1"])',
  ].join(', ');
  return Array.from(els.drawer.querySelectorAll(selector)).filter((el) => {
    if (el.hidden || el.closest('[hidden]')) return false;
    const details = el.closest('details');
    if (details && !details.open && el.tagName !== 'SUMMARY') return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  });
}

window.addEventListener('keydown', (e) => {
  if (!els.drawer.hidden && e.key === 'Tab') {
    const focusables = getDrawerFocusable();
    if (focusables.length > 0) {
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement;
      if (e.shiftKey) {
        if (!els.drawer.contains(active) || active === first) {
          e.preventDefault();
          last.focus();
        }
      } else {
        if (!els.drawer.contains(active) || active === last) {
          e.preventDefault();
          first.focus();
        }
      }
    } else {
      e.preventDefault();
    }
    return;
  }

  if (e.key === 'F8') {
    e.preventDefault();
    if (isNativeGlobalF8Active()) {
      dedupedLocalF8Events += 1;
      return;
    }
    if (!e.repeat) beginHold('f8');
  } else if (e.key === 'Escape') {
    e.preventDefault();
    if (e.repeat) return;
    if (demoActive || continuousMode || isLocalAudioBusy() || currentState === 'transcribing' || currentState === 'waiting') {
      triggerStop(continuousMode ? '已按 Esc 停止并退出连续对话，麦克风已释放（回到 F8 待命）' : undefined);
    } else if (!els.drawer.hidden) {
      closeDrawer();
    } else {
      triggerStop();
    }
  }
});

window.addEventListener('keyup', (e) => {
  if (e.key === 'F8') {
    e.preventDefault();
    if (isNativeGlobalF8Active()) {
      dedupedLocalF8Events += 1;
      return;
    }
    endHold('f8', false);
  } else if ((e.key === ' ' || e.key === 'Spacebar' || e.code === 'Space') && heldBy === 'ptt-space') {
    e.preventDefault();
    endHold('ptt-space', false);
  } else if (e.key === 'Enter' && heldBy === 'ptt-enter') {
    e.preventDefault();
    endHold('ptt-enter', false);
  }
});

// Native Win32 global hotkey bridge from frameless_host.py (single-source F8 ownership)
window.addEventListener('orca:global-hotkey', (ev) => {
  const detail = ev.detail || {};
  const action = detail.action;
  const seq = typeof detail.seq === 'number' ? detail.seq : null;
  if (action === 'ptt_down') {
    beginHold('global-f8', { seq });
  } else if (action === 'ptt_up') {
    endHold('global-f8', Boolean(detail.discard), detail.reason || '', { seq });
  } else if (action === 'stop') {
    triggerStop(detail.reason || '已停止本地录播（不取消已交给 Orca 的任务）');
  }
});

// Window blur / hidden discards active local-focus recording immediately (safety boundary).
window.addEventListener('blur', () => {
  if (heldBy === 'global-f8') return;
  if (heldBy) {
    endHold(heldBy, true, '窗口失焦，本次录音已自动丢弃');
  } else if (lastCaptureSource !== 'global-f8') {
    sendWs({ type: 'capture_cancel' });
  }
});

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'hidden') return;
  if (heldBy === 'global-f8') return;
  if (heldBy) endHold(heldBy, true, '窗口隐藏，本次录音已自动丢弃');
  else if (releasedCapture && lastCaptureSource !== 'global-f8') {
    releasedCapture = false;
    sendWs({ type: 'capture_cancel' });
  }
});

// ── Ordinary Chat / Continuous Mode / Chat Backend (Synced across main + drawer) ──
function handleAllowChatToggle(nextChecked) {
  const on = Boolean(nextChecked);
  els.chkAllowChat.checked = on;
  els.chkAllowChat.disabled = true;
  if (els.drwChkAllowChat) {
    els.drwChkAllowChat.checked = on;
    els.drwChkAllowChat.disabled = true;
  }
  if (!on) showChatConfirmation(false);
  sendWs({ type: 'set_allow_chat', enabled: on });
}

els.chkAllowChat.addEventListener('change', () => handleAllowChatToggle(els.chkAllowChat.checked));
els.drwChkAllowChat?.addEventListener('change', () => handleAllowChatToggle(els.drwChkAllowChat.checked));

function handleContinuousToggle(nextEnabled) {
  const on = Boolean(nextEnabled);
  if (els.chkContinuousMode) {
    els.chkContinuousMode.checked = on;
    els.chkContinuousMode.disabled = true;
  }
  if (els.drwChkContinuousMode) {
    els.drwChkContinuousMode.checked = on;
    els.drwChkContinuousMode.disabled = true;
  }
  if (on) {
    player.unlock();
    exitDemo();
  }
  sendWs({ type: 'set_continuous_mode', enabled: on });
}

els.chkContinuousMode?.addEventListener('change', () => handleContinuousToggle(els.chkContinuousMode.checked));
els.drwChkContinuousMode?.addEventListener('change', () => handleContinuousToggle(els.drwChkContinuousMode.checked));

async function handlePauseToleranceChange(secValue) {
  const num = Number(secValue);
  if (!Number.isFinite(num)) return;
  const clamped = Math.max(0.8, Math.min(3.0, Math.round(num * 10) / 10));
  if (els.pauseToleranceBadge) els.pauseToleranceBadge.textContent = `${clamped.toFixed(1)}s`;
  try {
    const res = await fetch('/api/continuous_config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ pause_tolerance_s: clamped }),
    });
    const data = await res.json();
    if (!res.ok) {
      showAlert(data.error || '更新停顿容忍时长失败');
      return;
    }
    syncContinuousModeUi(
      Boolean(data.continuous_mode),
      data.continuous_state || continuousState,
      data.continuous_config || continuousConfig,
      continuousBargeInStage,
    );
  } catch (err) {
    showAlert(`更新停顿容忍时长失败：${err?.message || err}`);
  }
}

els.drwRngSilenceS?.addEventListener('input', () => {
  const num = Number(els.drwRngSilenceS.value);
  if (Number.isFinite(num)) {
    const pct = ((num - 0.8) / (3.0 - 0.8)) * 100;
    els.drwRngSilenceS.style.setProperty('--fill', `${Math.max(0, Math.min(100, pct))}%`);
    if (els.pauseToleranceBadge) els.pauseToleranceBadge.textContent = `${num.toFixed(1)}s`;
  }
});
els.drwRngSilenceS?.addEventListener('change', () => handlePauseToleranceChange(els.drwRngSilenceS.value));

async function handleSmartTurnToggle(nextEnabled) {
  const on = Boolean(nextEnabled);
  if (els.drwChkSmartTurn) {
    els.drwChkSmartTurn.checked = on;
    els.drwChkSmartTurn.disabled = true;
  }
  try {
    const res = await fetch('/api/continuous_config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ smart_turn_enabled: on }),
    });
    const data = await res.json();
    if (!res.ok) {
      showAlert(data.error || '更新 Smart Turn 开关失败');
      if (smartTurnState) syncSmartTurnUi(smartTurnState);
      return;
    }
    if (data.continuous_config) {
      syncContinuousModeUi(
        Boolean(data.continuous_mode),
        data.continuous_state || continuousState,
        data.continuous_config,
        continuousBargeInStage,
      );
    }
    if (data.smart_turn) syncSmartTurnUi(data.smart_turn);
  } catch (err) {
    showAlert(`更新 Smart Turn 开关失败：${err?.message || err}`);
    if (smartTurnState) syncSmartTurnUi(smartTurnState);
  } finally {
    if (els.drwChkSmartTurn) els.drwChkSmartTurn.disabled = false;
  }
}

els.drwChkSmartTurn?.addEventListener('change', () => handleSmartTurnToggle(els.drwChkSmartTurn.checked));

function setHotwordsMsg(text, isErr = false) {
  if (!els.drwHotwordsMsg) return;
  els.drwHotwordsMsg.textContent = text;
  els.drwHotwordsMsg.classList.toggle('err', isErr);
}

async function saveHotwordsConfig({ enabledOverride = null, saveRules = true } = {}) {
  const payload = {};
  if (enabledOverride !== null) {
    payload.enabled = Boolean(enabledOverride);
  } else if (els.drwChkHotwords) {
    payload.enabled = Boolean(els.drwChkHotwords.checked);
  }
  if (saveRules && els.drwFHotwordsRules) {
    payload.custom_rules_text = els.drwFHotwordsRules.value;
  }
  if (els.drwBtnSaveHotwords) els.drwBtnSaveHotwords.disabled = true;
  try {
    const res = await fetch('/api/hotwords', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      setHotwordsMsg(data.error || '热词保存失败', true);
      if (hotwordsState) syncHotwordsUi(hotwordsState);
      return;
    }
    hotwordsDirty = false;
    syncHotwordsUi(data, { forceTextarea: saveRules });
    setHotwordsMsg(saveRules ? '热词与纠错规则已保存' : (data.enabled ? '已启用热词纠错' : '已关闭热词纠错'), false);
  } catch (err) {
    setHotwordsMsg(`热词保存失败：${err?.message || err}`, true);
  } finally {
    if (els.drwBtnSaveHotwords) els.drwBtnSaveHotwords.disabled = false;
  }
}

els.drwFHotwordsRules?.addEventListener('input', () => {
  hotwordsDirty = true;
});
els.drwChkHotwords?.addEventListener('change', () => saveHotwordsConfig({ enabledOverride: els.drwChkHotwords.checked, saveRules: false }));
els.drwBtnSaveHotwords?.addEventListener('click', () => saveHotwordsConfig({ saveRules: true }));

async function handleThinkingFillerToggle(nextEnabled) {
  const on = Boolean(nextEnabled);
  if (els.drwChkThinkingFiller) {
    els.drwChkThinkingFiller.checked = on;
    els.drwChkThinkingFiller.disabled = true;
  }
  try {
    const res = await fetch('/api/thinking_filler', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: on }),
    });
    const data = await res.json();
    if (!res.ok) {
      showAlert(data.error || '更新思考过渡语气词开关失败');
      if (thinkingFillerState) syncThinkingFillerUi(thinkingFillerState);
      return;
    }
    syncThinkingFillerUi(data);
  } catch (err) {
    showAlert(`更新思考过渡语气词开关失败：${err?.message || err}`);
    if (thinkingFillerState) syncThinkingFillerUi(thinkingFillerState);
  } finally {
    if (els.drwChkThinkingFiller) els.drwChkThinkingFiller.disabled = false;
  }
}

els.drwChkThinkingFiller?.addEventListener('change', () => handleThinkingFillerToggle(els.drwChkThinkingFiller.checked));

// ── v41 Audio Purifier & Owner Voiceprint Gate UI ──
const AP_THRESHOLD_LABELS = {
  strict: '严格 · 0.72',
  balanced: '均衡 · 0.60',
  relaxed: '宽松 · 0.48',
};

function syncAudioPurifierUi(info, evt = null) {
  if (!info || typeof info !== 'object') return;
  audioPurifierState = info;

  const aecOn = Boolean(info.aec_enabled);
  const nsOn = Boolean(info.ns_enabled);
  const vpOn = Boolean(info.voiceprint_enabled);
  const enrolled = Boolean(info.voiceprint_enrolled);
  const aecActive = Boolean(info.aec_active);
  const erleDb = Number(info.aec_erle_db || 0);
  const blockedCount = Number(info.blocked_non_owner_count || 0);
  const level = String(info.voiceprint_threshold_level || 'balanced');
  const enroll = info.enrollment && typeof info.enrollment === 'object' ? info.enrollment : {};
  const enrolling = Boolean(enroll.active);

  if (els.audioPurifierCard) {
    els.audioPurifierCard.dataset.aec = String(aecOn);
    els.audioPurifierCard.dataset.ns = String(nsOn);
    els.audioPurifierCard.dataset.voiceprint = String(vpOn);
    els.audioPurifierCard.dataset.enrolled = String(enrolled);
    els.audioPurifierCard.dataset.enrolling = String(enrolling);
  }
  if (els.drwChkApAec) {
    els.drwChkApAec.checked = aecOn;
    els.drwChkApAec.disabled = false;
  }
  if (els.drwChkApNs) {
    els.drwChkApNs.checked = nsOn;
    els.drwChkApNs.disabled = false;
  }
  if (els.drwChkApVoiceprint) {
    els.drwChkApVoiceprint.checked = vpOn;
    els.drwChkApVoiceprint.disabled = false;
  }
  if (els.apThresholdVal) {
    els.apThresholdVal.textContent = AP_THRESHOLD_LABELS[level] || `均衡 · ${Number(info.voiceprint_threshold || 0.6).toFixed(2)}`;
  }
  if (Array.isArray(els.apThresholdBtns)) {
    els.apThresholdBtns.forEach((btn) => {
      const isMatch = btn.dataset.apThreshold === level;
      btn.classList.toggle('active', isMatch);
      btn.setAttribute('aria-checked', String(isMatch));
    });
  }
  if (els.audioPurifierBadge) {
    let badgeText = '';
    if (enrolling) {
      const rem = Number(enroll.remaining_s || 0);
      badgeText = enroll.status === 'processing' ? '提取声纹中…' : `录制声纹 ${rem.toFixed(1)}s`;
    } else if (aecActive) {
      badgeText = `回声抑制活跃 · -${erleDb.toFixed(0)}dB`;
    } else if (enrolled && vpOn) {
      badgeText = aecOn || nsOn ? '三层防护已启' : '仅认主人声纹';
    } else if (enrolled) {
      badgeText = '声纹已录 · 未启用';
    } else if (aecOn && nsOn) {
      badgeText = 'AEC + NS · 声纹未录';
    } else if (aecOn) {
      badgeText = 'AEC 已开 · 声纹未录';
    } else if (nsOn) {
      badgeText = 'NS 已开 · 声纹未录';
    } else {
      badgeText = '净化已关闭';
    }
    els.audioPurifierBadge.textContent = badgeText;
    els.audioPurifierBadge.classList.toggle('is-cmd', (enrolled && vpOn) || aecActive);
  }
  if (els.apEnrollCountdown) {
    els.apEnrollCountdown.hidden = !enrolling;
    if (enrolling && els.apEnrollCountdownText) {
      const rem = Number(enroll.remaining_s || 0);
      els.apEnrollCountdownText.textContent =
        enroll.message || `正在录制主人声纹… 请自然说出 3 句话（剩余 ${rem.toFixed(1)}s）`;
    }
  }
  if (els.drwBtnApEnroll) {
    els.drwBtnApEnroll.classList.toggle('is-enrolling', enrolling);
    els.drwBtnApEnroll.disabled = false;
    if (enrolling) {
      els.drwBtnApEnroll.textContent = '取消声纹录入';
    } else if (enrolled) {
      els.drwBtnApEnroll.textContent = '重新录入主人声纹（约 8 秒）';
    } else {
      els.drwBtnApEnroll.textContent = '录入主人声纹（说 3 句话，约 8 秒）';
    }
  }
  if (els.drwBtnApClear) {
    els.drwBtnApClear.hidden = !enrolled || enrolling;
    els.drwBtnApClear.disabled = enrolling;
  }

  if (els.audioPurifierStatusBar && els.audioPurifierStatusText) {
    const vpPart = enrolled
      ? (vpOn ? `主人声纹已就绪（${Number(info.voiceprint_dim || 192)} 维）` : '声纹已录入（门禁暂停）')
      : '声纹未录入（默认放行）';
    const blockPart = `已拦截非主人 ${blockedCount} 次`;
    const aecPart = !aecOn
      ? '回声抑制已关闭'
      : (aecActive ? `回声抑制活跃中（-${erleDb.toFixed(1)} dB）` : '回声抑制待命');
    let barStatus = 'idle';
    let text = `${vpPart} · ${blockPart} · ${aecPart}`;
    if (enrolling) {
      barStatus = 'running';
      text = enroll.message || '正在录制主人声纹…';
    } else if (evt?.kind === 'non_owner_blocked') {
      barStatus = 'blocked';
      text = evt.summary || text;
    } else if (enroll.status === 'failed' && enroll.message) {
      barStatus = 'error';
      text = enroll.message;
    } else if (aecActive || (enrolled && vpOn)) {
      barStatus = 'executed';
    }
    els.audioPurifierStatusBar.dataset.status = barStatus;
    els.audioPurifierStatusText.textContent = text;
  }
}

async function applyAudioPurifierUpdate(payload) {
  try {
    const res = await fetch('/api/audio_purifier', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      showAlert(data.error || '更新音频净化配置失败');
      if (audioPurifierState) syncAudioPurifierUi(audioPurifierState);
      return null;
    }
    syncAudioPurifierUi(data);
    return data;
  } catch (err) {
    showAlert(`更新音频净化配置失败：${err?.message || err}`);
    if (audioPurifierState) syncAudioPurifierUi(audioPurifierState);
    return null;
  }
}

async function triggerAudioPurifierEnroll(action = 'start') {
  if (els.drwBtnApEnroll) els.drwBtnApEnroll.disabled = true;
  try {
    const res = await fetch('/api/audio_purifier/enroll', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action }),
    });
    const data = await res.json();
    if (data.audio_purifier) {
      syncAudioPurifierUi(data.audio_purifier);
    }
    if (!res.ok) {
      showAlert(data.error || '主人声纹操作失败');
      return null;
    }
    return data;
  } catch (err) {
    showAlert(`主人声纹操作失败：${err?.message || err}`);
    if (audioPurifierState) syncAudioPurifierUi(audioPurifierState);
    return null;
  } finally {
    if (els.drwBtnApEnroll) els.drwBtnApEnroll.disabled = false;
  }
}

els.drwChkApAec?.addEventListener('change', () => applyAudioPurifierUpdate({ aec_enabled: els.drwChkApAec.checked }));
els.drwChkApNs?.addEventListener('change', () => applyAudioPurifierUpdate({ ns_enabled: els.drwChkApNs.checked }));
els.drwChkApVoiceprint?.addEventListener('change', () => applyAudioPurifierUpdate({ voiceprint_enabled: els.drwChkApVoiceprint.checked }));
els.apThresholdBtns?.forEach((btn) => {
  btn.addEventListener('click', () => {
    const lvl = btn.dataset.apThreshold;
    if (lvl) applyAudioPurifierUpdate({ voiceprint_threshold_level: lvl });
  });
});
els.drwBtnApEnroll?.addEventListener('click', () => {
  const isEnrolling = Boolean(audioPurifierState?.enrollment?.active);
  triggerAudioPurifierEnroll(isEnrolling ? 'cancel' : 'start');
});
els.drwBtnApClear?.addEventListener('click', () => triggerAudioPurifierEnroll('clear'));

async function handleChatBackendChange(nextBackend) {
  setBackendConfigMsg('', false);
  try {
    const res = await fetch('/api/chat_backend', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ backend: nextBackend }),
    });
    const data = await res.json();
    if (!res.ok) {
      showAlert(data.error || '切换对话后端失败');
      if (els.selChatBackend) els.selChatBackend.value = chatBackend;
      if (els.drwSelChatBackend) els.drwSelChatBackend.value = chatBackend;
      return;
    }
    syncChatBackendUi(data);
  } catch (err) {
    showAlert(`切换对话后端失败：${err?.message || err}`);
    if (els.selChatBackend) els.selChatBackend.value = chatBackend;
    if (els.drwSelChatBackend) els.drwSelChatBackend.value = chatBackend;
  }
}

els.selChatBackend?.addEventListener('change', () => handleChatBackendChange(els.selChatBackend.value));
els.drwSelChatBackend?.addEventListener('change', () => handleChatBackendChange(els.drwSelChatBackend.value));

function toggleBackendConfigPanel(fromDrawer) {
  const primaryPanel = fromDrawer ? els.drwBackendConfigPanel : els.backendConfigPanel;
  if (!primaryPanel) return;
  const open = primaryPanel.hidden;
  if (els.backendConfigPanel) els.backendConfigPanel.hidden = !open;
  if (els.drwBackendConfigPanel) els.drwBackendConfigPanel.hidden = !open;
  els.btnBackendConfig?.setAttribute('aria-expanded', String(open));
  els.drwBtnBackendConfig?.setAttribute('aria-expanded', String(open));
}

els.btnBackendConfig?.addEventListener('click', () => toggleBackendConfigPanel(false));
els.drwBtnBackendConfig?.addEventListener('click', () => toggleBackendConfigPanel(true));

async function saveBackendConfig(fromDrawer) {
  const sel = fromDrawer ? els.drwSelChatBackend : els.selChatBackend;
  const baseUrlEl = fromDrawer ? els.drwFBackendBaseUrl : els.fBackendBaseUrl;
  const modelEl = fromDrawer ? els.drwFBackendModel : els.fBackendModel;
  const keyEl = fromDrawer ? els.drwFBackendApiKey : els.fBackendApiKey;

  const backend = sel?.value || chatBackend;
  const payload = {
    backend,
    base_url: (baseUrlEl?.value || '').trim(),
    model: (modelEl?.value || '').trim(),
  };
  if (backend === 'openai_compat' || backend === 'gemini_native') {
    const keyVal = (keyEl?.value || '').trim();
    if (keyVal) payload.api_key = keyVal;
  }
  try {
    const res = await fetch('/api/chat_backend', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      setBackendConfigMsg(data.error || '配置保存失败', true);
      return;
    }
    syncChatBackendUi(data);
    setBackendConfigMsg('配置已应用（密钥不落盘）', false);
  } catch (err) {
    setBackendConfigMsg(`应用失败：${err?.message || err}`, true);
  }
}

els.btnSaveBackendConfig?.addEventListener('click', () => saveBackendConfig(false));
els.drwBtnSaveBackendConfig?.addEventListener('click', () => saveBackendConfig(true));

async function refreshOrcaTargets() {
  if (targetsRefreshing) return;
  targetsRefreshing = true;
  if (els.drwBtnRefreshTargets) {
    els.drwBtnRefreshTargets.disabled = true;
    els.drwBtnRefreshTargets.textContent = '刷新中…';
  }
  try {
    const res = await fetch('/api/orca_targets/refresh', { method: 'POST' });
    const data = await res.json();
    if (res.ok) {
      syncOrcaTargetsUi(data);
    } else {
      showAlert(data.error || '刷新 Orca 目标列表失败');
    }
  } catch (err) {
    showAlert(`刷新 Orca 目标列表失败：${err?.message || err}`);
  } finally {
    targetsRefreshing = false;
    if (els.drwBtnRefreshTargets) {
      els.drwBtnRefreshTargets.disabled = false;
      els.drwBtnRefreshTargets.textContent = '刷新列表';
    }
  }
}

async function handleOrcaTargetChange(targetId) {
  if (!targetId) return;
  try {
    const res = await fetch('/api/orca_target', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target_id: targetId }),
    });
    const data = await res.json();
    if (!res.ok) {
      showAlert(data.error || '切换 Orca 目标会话失败');
      if (els.drwSelOrcaTarget && orcaTarget?.id) els.drwSelOrcaTarget.value = orcaTarget.id;
      return;
    }
    syncOrcaTargetsUi(data);
  } catch (err) {
    showAlert(`切换 Orca 目标会话失败：${err?.message || err}`);
    if (els.drwSelOrcaTarget && orcaTarget?.id) els.drwSelOrcaTarget.value = orcaTarget.id;
  }
}

async function saveDualBrainConfig({ enabledOverride = null, saveFields = true } = {}) {
  const payload = {};
  if (enabledOverride !== null) {
    payload.enabled = Boolean(enabledOverride);
  } else if (els.drwChkDualBrain) {
    payload.enabled = Boolean(els.drwChkDualBrain.checked);
  }
  if (saveFields) {
    if (els.drwSelFastBackend) payload.fast_backend = els.drwSelFastBackend.value;
    if (els.drwFFastBaseUrl) payload.base_url = els.drwFFastBaseUrl.value.trim();
    if (els.drwFFastModel) payload.model = els.drwFFastModel.value.trim();
    if (els.drwFFastApiKeyEnv) payload.api_key_env = els.drwFFastApiKeyEnv.value.trim();
    const keyVal = (els.drwFFastApiKey?.value || '').trim();
    if (keyVal) payload.api_key = keyVal;
    if (els.drwSelFastThinkingLevel) payload.thinking_level = els.drwSelFastThinkingLevel.value;
    if (els.drwFFastThinkingBudget) {
      const tbRaw = els.drwFFastThinkingBudget.value.trim();
      if (tbRaw === '') {
        payload.clear_thinking_budget = true;
      } else {
        payload.thinking_budget = Number(tbRaw);
      }
    }
    if (els.drwSelFastReasoningEffort) payload.reasoning_effort = els.drwSelFastReasoningEffort.value;
    if (els.drwSelFastEnableThinking) payload.enable_thinking = els.drwSelFastEnableThinking.value;

    // Fallback fast brain config
    const fallbackPayload = {};
    if (els.drwSelFallbackBackend) fallbackPayload.fast_backend = els.drwSelFallbackBackend.value;
    if (els.drwFFallbackModel) fallbackPayload.model = els.drwFFallbackModel.value.trim();
    if (els.drwFFallbackBaseUrl) fallbackPayload.base_url = els.drwFFallbackBaseUrl.value.trim();
    if (els.drwSelFallbackReasoningEffort) fallbackPayload.reasoning_effort = els.drwSelFallbackReasoningEffort.value;
    if (els.drwSelFallbackEnableThinking) fallbackPayload.enable_thinking = els.drwSelFallbackEnableThinking.value;
    if (els.drwFFallbackApiKeyEnv) fallbackPayload.api_key_env = els.drwFFallbackApiKeyEnv.value.trim();
    const fbKeyVal = (els.drwFFallbackApiKey?.value || '').trim();
    if (fbKeyVal) fallbackPayload.api_key = fbKeyVal;
    payload.fallback = fallbackPayload;

    // Decision router config
    const routerPayload = {};
    if (els.drwSelDecisionRouter) routerPayload.backend = els.drwSelDecisionRouter.value;
    if (els.drwFDecisionTimeout && els.drwFDecisionTimeout.value.trim()) {
      routerPayload.timeout_ms = Number(els.drwFDecisionTimeout.value.trim());
    }
    if (els.drwFDecisionOllamaUrl && els.drwFDecisionOllamaUrl.value.trim()) {
      routerPayload.ollama_base_url = els.drwFDecisionOllamaUrl.value.trim();
    }
    if (els.drwFDecisionOllamaModel && els.drwFDecisionOllamaModel.value.trim()) {
      routerPayload.ollama_model = els.drwFDecisionOllamaModel.value.trim();
    }
    if (els.drwFDecisionJevUrl) routerPayload.jev_base_url = els.drwFDecisionJevUrl.value.trim();
    if (els.drwFDecisionJevKeyEnv && els.drwFDecisionJevKeyEnv.value.trim()) {
      routerPayload.jev_api_key_env = els.drwFDecisionJevKeyEnv.value.trim();
    }
    payload.decision_router = routerPayload;
  }
  if (els.drwBtnSaveDualBrain) els.drwBtnSaveDualBrain.disabled = true;
  if (els.drwChkDualBrain) els.drwChkDualBrain.disabled = true;
  try {
    const res = await fetch('/api/dual_brain', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) {
      setDualBrainMsg(data.error || '双脑配置保存失败', true);
      if (dualBrainState) syncDualBrainUi(dualBrainState);
      return;
    }
    if (saveFields) dualBrainDirty = false;
    syncDualBrainUi(data, { forceInputs: saveFields });
    if (data.mode === 'active') {
      setDualBrainMsg('三层双脑分流已就绪（密钥绝不落盘）', false);
    } else if (data.mode === 'fallback_single_orca') {
      setDualBrainMsg('已开启但未填快脑端点：当前优雅回退单脑', false);
    } else {
      setDualBrainMsg(saveFields ? '双脑配置已保存' : '双脑分流已关闭', false);
    }
  } catch (err) {
    setDualBrainMsg(`双脑配置失败：${err?.message || err}`, true);
    if (dualBrainState) syncDualBrainUi(dualBrainState);
  } finally {
    if (els.drwBtnSaveDualBrain) els.drwBtnSaveDualBrain.disabled = false;
    if (els.drwChkDualBrain) els.drwChkDualBrain.disabled = false;
  }
}

els.drwChkDualBrain?.addEventListener('change', () => saveDualBrainConfig({ enabledOverride: els.drwChkDualBrain.checked, saveFields: false }));
els.drwBtnSaveDualBrain?.addEventListener('click', () => saveDualBrainConfig({ saveFields: true }));
els.drwBtnApplyRecommendedFast?.addEventListener('click', () => {
  const tmpl = dualBrainState?.recommended_templates || {};
  const pri = tmpl.primary || {
    fast_backend: 'gemini_native',
    base_url: 'https://generativelanguage.googleapis.com/v1beta',
    model: 'gemini-3.5-flash-lite',
    thinking_level: 'minimal',
    api_key_env: 'GEMINI_API_KEY',
  };
  const fb = tmpl.fallback || {
    fast_backend: 'openai_compat',
    base_url: 'https://open.bigmodel.cn/api/paas/v4',
    model: 'glm-5.3-flash',
    reasoning_effort: 'low',
    api_key_env: 'ZHIPU_API_KEY',
  };
  if (els.drwSelFastBackend) els.drwSelFastBackend.value = pri.fast_backend;
  if (els.drwFFastBaseUrl) els.drwFFastBaseUrl.value = pri.base_url;
  if (els.drwFFastModel) els.drwFFastModel.value = pri.model;
  if (els.drwSelFastThinkingLevel) els.drwSelFastThinkingLevel.value = pri.thinking_level || 'minimal';
  if (els.drwFFastThinkingBudget) els.drwFFastThinkingBudget.value = '';
  if (els.drwFFastApiKeyEnv) els.drwFFastApiKeyEnv.value = pri.api_key_env || 'GEMINI_API_KEY';

  if (els.drwSelFallbackBackend) els.drwSelFallbackBackend.value = fb.fast_backend;
  if (els.drwFFallbackBaseUrl) els.drwFFallbackBaseUrl.value = fb.base_url;
  if (els.drwFFallbackModel) els.drwFFallbackModel.value = fb.model;
  if (els.drwSelFallbackReasoningEffort) els.drwSelFallbackReasoningEffort.value = fb.reasoning_effort || 'low';
  if (els.drwFFallbackApiKeyEnv) els.drwFFallbackApiKeyEnv.value = fb.api_key_env || 'ZHIPU_API_KEY';
  if (els.drwFallbackDetails) els.drwFallbackDetails.open = true;
  dualBrainDirty = true;
  updateDualBrainFieldVisibility();
  setDualBrainMsg('已填充推荐模板（Gemini 原生主力 + GLM 备选），点击「应用双脑配置」生效', false);
});
function autofillGeminiDefaultsForSlot(slot) {
  const tmpl = dualBrainState?.recommended_templates?.primary || {
    base_url: 'https://generativelanguage.googleapis.com/v1beta',
    model: 'gemini-3.5-flash-lite',
    thinking_level: 'minimal',
    api_key_env: 'GEMINI_API_KEY',
  };
  if (slot === 'primary') {
    if (els.drwFFastBaseUrl && !els.drwFFastBaseUrl.value.trim()) {
      els.drwFFastBaseUrl.value = tmpl.base_url || 'https://generativelanguage.googleapis.com/v1beta';
    }
    if (els.drwFFastModel && !els.drwFFastModel.value.trim()) {
      els.drwFFastModel.value = tmpl.model || 'gemini-3.5-flash-lite';
    }
    if (els.drwFFastApiKeyEnv) {
      const curEnv = els.drwFFastApiKeyEnv.value.trim();
      if (!curEnv || curEnv === 'OPENAI_API_KEY') {
        els.drwFFastApiKeyEnv.value = tmpl.api_key_env || 'GEMINI_API_KEY';
      }
    }
    if (els.drwSelFastThinkingLevel && !els.drwSelFastThinkingLevel.value) {
      els.drwSelFastThinkingLevel.value = tmpl.thinking_level || 'minimal';
    }
  } else if (slot === 'fallback') {
    if (els.drwFFallbackBaseUrl && !els.drwFFallbackBaseUrl.value.trim()) {
      els.drwFFallbackBaseUrl.value = tmpl.base_url || 'https://generativelanguage.googleapis.com/v1beta';
    }
    if (els.drwFFallbackModel && !els.drwFFallbackModel.value.trim()) {
      els.drwFFallbackModel.value = tmpl.model || 'gemini-3.5-flash-lite';
    }
    if (els.drwFFallbackApiKeyEnv) {
      const curEnv = els.drwFFallbackApiKeyEnv.value.trim();
      if (!curEnv || curEnv === 'ZHIPU_API_KEY' || curEnv === 'OPENAI_API_KEY') {
        els.drwFFallbackApiKeyEnv.value = tmpl.api_key_env || 'GEMINI_API_KEY';
      }
    }
  }
}

for (const sel of [els.drwSelDecisionRouter, els.drwSelFastBackend, els.drwSelFallbackBackend]) {
  sel?.addEventListener('change', () => {
    dualBrainDirty = true;
    if (sel === els.drwSelFastBackend && sel.value === 'gemini_native') {
      autofillGeminiDefaultsForSlot('primary');
    } else if (sel === els.drwSelFallbackBackend && sel.value === 'gemini_native') {
      autofillGeminiDefaultsForSlot('fallback');
    }
    updateDualBrainFieldVisibility();
  });
}
for (const inp of [
  els.drwFDecisionTimeout,
  els.drwFDecisionOllamaUrl,
  els.drwFDecisionOllamaModel,
  els.drwFDecisionJevUrl,
  els.drwFDecisionJevKeyEnv,
  els.drwFFastBaseUrl,
  els.drwFFastModel,
  els.drwFFastApiKeyEnv,
  els.drwSelFastThinkingLevel,
  els.drwFFastThinkingBudget,
  els.drwSelFastReasoningEffort,
  els.drwSelFastEnableThinking,
  els.drwFFallbackBaseUrl,
  els.drwFFallbackModel,
  els.drwSelFallbackReasoningEffort,
  els.drwSelFallbackEnableThinking,
  els.drwFFallbackApiKeyEnv,
]) {
  inp?.addEventListener('input', () => { dualBrainDirty = true; });
  inp?.addEventListener('change', () => { dualBrainDirty = true; });
}

// ── Voice Engine Mode (Mode A: Local Dual-Brain <-> Mode B: Gemini Live Full-Duplex) ──
function setGeminiLiveMsg(text, isErr = false) {
  if (!els.drwLiveConfigMsg) return;
  els.drwLiveConfigMsg.textContent = text || '';
  els.drwLiveConfigMsg.classList.toggle('err', Boolean(isErr));
}

function populateLiveModelSelect(recommendedModels, currentModel) {
  if (!els.drwSelLiveModelPreset || !Array.isArray(recommendedModels) || !recommendedModels.length) return;
  const sel = els.drwSelLiveModelPreset;
  sel.innerHTML = '';
  let matched = false;
  for (const m of recommendedModels) {
    if (!m || !m.id) continue;
    const opt = document.createElement('option');
    opt.value = m.id;
    opt.textContent = m.label || m.id;
    if (m.id === currentModel) matched = true;
    sel.appendChild(opt);
  }
  const customOpt = document.createElement('option');
  customOpt.value = '__custom__';
  customOpt.textContent = '自定义模型 ID…';
  sel.appendChild(customOpt);
  sel.value = matched ? currentModel : '__custom__';
}

function renderLiveBreezeVoiceSelect(activeVoiceOverride = null) {
  const sel = els.drwSelLiveBreezeVoice;
  if (!sel) return;
  const activePresetObj = presetsSnapshot?.presets?.find((p) => p.id === presetsSnapshot.active_id) || presetsSnapshot?.presets?.[0] || null;
  const targetVoiceId = (
    activeVoiceOverride !== null
      ? String(activeVoiceOverride || '')
      : (activePresetObj?.voice_id || geminiLiveState?.active_breeze_voice_id || '')
  ).trim();

  sel.replaceChildren();
  if (voicesFetchError) {
    const defOpt = document.createElement('option');
    defOpt.value = '';
    defOpt.textContent = '（Breeze 音色库暂不可用）';
    sel.appendChild(defOpt);
    if (targetVoiceId) {
      const preserved = document.createElement('option');
      preserved.value = targetVoiceId;
      preserved.dataset.preserved = 'true';
      preserved.textContent = `${targetVoiceId}（预设已保存）`;
      sel.appendChild(preserved);
      sel.value = targetVoiceId;
    } else {
      sel.value = '';
    }
  } else if (!breezeVoices.length) {
    const defOpt = document.createElement('option');
    defOpt.value = '';
    defOpt.textContent = voicesLoadedOnce
      ? '（当前无已保存 Breeze 音色）'
      : '（正在读取本地 Breeze 音色库…）';
    sel.appendChild(defOpt);
    if (targetVoiceId) {
      const preserved = document.createElement('option');
      preserved.value = targetVoiceId;
      preserved.dataset.preserved = 'true';
      preserved.textContent = `${targetVoiceId}（预设已保存）`;
      sel.appendChild(preserved);
      sel.value = targetVoiceId;
    } else {
      sel.value = '';
    }
  } else {
    if (!targetVoiceId) {
      const defOpt = document.createElement('option');
      defOpt.value = '';
      defOpt.textContent = '（请选择本地 Breeze 音色）';
      sel.appendChild(defOpt);
    }
    for (const v of breezeVoices) {
      const opt = document.createElement('option');
      opt.value = v.voice_id;
      opt.textContent = v.label;
      sel.appendChild(opt);
    }
    if (targetVoiceId) {
      if (breezeVoices.some((v) => v.voice_id === targetVoiceId)) {
        sel.value = targetVoiceId;
      } else {
        const preserved = document.createElement('option');
        preserved.value = targetVoiceId;
        preserved.dataset.preserved = 'true';
        preserved.textContent = `${targetVoiceId}（未在当前音色库）`;
        sel.appendChild(preserved);
        sel.value = targetVoiceId;
      }
    } else {
      sel.value = '';
    }
  }

  if (els.drwBtnLiveBreezeAudition) {
    els.drwBtnLiveBreezeAudition.disabled = !sel.value;
  }
}

function syncVoiceEngineUi(mode, glState, { forceInputs = false, animate = false } = {}) {
  const nextMode = mode === 'gemini_live' ? 'gemini_live' : 'local_dual_brain';
  voiceEngineMode = nextMode;
  if (glState && typeof glState === 'object') {
    geminiLiveState = glState;
  }
  const isLive = nextMode === 'gemini_live';
  document.documentElement.dataset.voiceEngine = nextMode;

  if (els.voiceEngineBadge) {
    els.voiceEngineBadge.textContent = isLive ? 'Gemini Live 全双工' : '本地双脑模式';
  }
  if (els.voiceEngineSeg) {
    els.voiceEngineSeg.dataset.voiceEngine = nextMode;
    let activeBtn = null;
    for (const btn of els.voiceEngineSeg.querySelectorAll('[data-voice-engine]')) {
      const on = btn.dataset.voiceEngine === nextMode;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-checked', String(on));
      if (on) activeBtn = btn;
    }
    if (activeBtn && els.drawer && !els.drawer.hidden) {
      syncLiquidSlider(els.voiceEngineSeg, activeBtn, animate);
    }
  }
  if (els.drwGeminiLivePanel) {
    els.drwGeminiLivePanel.hidden = !isLive;
  }
  const activePresetObj = presetsSnapshot?.presets?.find((p) => p.id === presetsSnapshot.active_id) || presetsSnapshot?.presets?.[0] || null;
  const activeBreezeVoice = (activePresetObj?.voice_id || geminiLiveState?.active_breeze_voice_id || '').trim();
  const activeBreezePresetName = (activePresetObj?.name || geminiLiveState?.active_breeze_preset_name || '').trim();
  const nextLiveOut = geminiLiveState?.live_voice_output === 'local_breeze' ? 'local_breeze' : 'gemini_native';
  liveVoiceOutputMode = nextLiveOut;

  if (els.drwLiveNativeVoiceRow) {
    els.drwLiveNativeVoiceRow.hidden = nextLiveOut === 'local_breeze';
  }
  if (els.drwLiveBreezeVoiceRow) {
    els.drwLiveBreezeVoiceRow.hidden = nextLiveOut !== 'local_breeze';
  }
  renderLiveBreezeVoiceSelect(activeBreezeVoice);
  renderTitlebarMeta();

  if (els.drwLiveBreezeVoiceName) {
    els.drwLiveBreezeVoiceName.textContent = activeBreezeVoice
      ? (activeBreezePresetName ? `${activeBreezeVoice}（${activeBreezePresetName}）` : activeBreezeVoice)
      : '未绑定预设音色';
  }
  if (els.drwLiveVoiceOutputBadge) {
    els.drwLiveVoiceOutputBadge.textContent = nextLiveOut === 'local_breeze'
      ? `本地 Breeze · ${activeBreezeVoice || '未绑定'}`
      : `Gemini 原生 · ${geminiLiveState?.voice_name || 'Puck'}`;
  }
  if (els.liveVoiceOutputSeg) {
    els.liveVoiceOutputSeg.dataset.liveOutput = nextLiveOut;
    let activeOutBtn = null;
    for (const btn of els.liveVoiceOutputSeg.querySelectorAll('[data-live-output]')) {
      const on = btn.dataset.liveOutput === nextLiveOut;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-checked', String(on));
      if (on) activeOutBtn = btn;
    }
    if (activeOutBtn && isLive && els.drawer && !els.drawer.hidden) {
      requestAnimationFrame(() => syncLiquidSlider(els.liveVoiceOutputSeg, activeOutBtn, animate));
    }
  }
  if (els.drwLiveBreezeFallbackBar) {
    const degraded = Boolean(nextLiveOut === 'local_breeze' && geminiLiveState?.live_breeze?.breeze_degraded);
    els.drwLiveBreezeFallbackBar.hidden = !degraded;
    if (degraded && els.drwLiveBreezeFallbackText && geminiLiveState?.live_breeze?.last_error) {
      els.drwLiveBreezeFallbackText.textContent = `本地 Breeze 暂不可用：${geminiLiveState.live_breeze.last_error}`;
    }
  }
  if (els.drwLiveConnBadge && geminiLiveState) {
    const connState = geminiLiveState.connection_state || 'disconnected';
    if (geminiLiveState.connected) {
      const voiceTag = nextLiveOut === 'local_breeze'
        ? `Breeze:${activeBreezeVoice || '默认'}`
        : (geminiLiveState.voice_name || 'Puck');
      els.drwLiveConnBadge.textContent = `已直连 · ${voiceTag}`;
    } else if (connState === 'connecting') {
      els.drwLiveConnBadge.textContent = '连接中…';
    } else if (!geminiLiveState.has_api_key && !geminiLiveState.loopback) {
      els.drwLiveConnBadge.textContent = '待配置密钥';
    } else {
      els.drwLiveConnBadge.textContent = '就绪 · 按需直连';
    }
  }

  if (geminiLiveState && (forceInputs || !geminiLiveDirty)) {
    const modelId = geminiLiveState.model || 'gemini-4-live';
    populateLiveModelSelect(geminiLiveState.recommended_models || [], modelId);
    if (els.drwFLiveModel) els.drwFLiveModel.value = modelId;
    if (els.drwSelLiveVoice && geminiLiveState.voice_name) {
      els.drwSelLiveVoice.value = geminiLiveState.voice_name;
    }
    if (els.drwSelLiveThinking && typeof geminiLiveState.thinking_level === 'string') {
      els.drwSelLiveThinking.value = geminiLiveState.thinking_level;
    }
    if (els.drwFLiveApiKeyEnv && geminiLiveState.api_key_env) {
      els.drwFLiveApiKeyEnv.value = geminiLiveState.api_key_env;
    }
    if (els.drwFLiveApiKey && forceInputs) {
      els.drwFLiveApiKey.value = '';
    }
    geminiLiveDirty = false;
  }
}

async function applyVoiceEngineUpdate(payload, { silentMsg = false } = {}) {
  try {
    const res = await fetch('/api/voice_engine', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      setGeminiLiveMsg(data.error || '配置更新失败', true);
      return null;
    }
    geminiLiveDirty = false;
    if (els.drwFLiveApiKey) els.drwFLiveApiKey.value = '';
    syncVoiceEngineUi(data.voice_engine_mode, data.gemini_live, { forceInputs: true, animate: true });
    if (!silentMsg) {
      const okMsg = data.reconnected
        ? '已自动安全重连并应用新声线/模型（零明文密钥）'
        : '已应用并持久化（零明文密钥）';
      setGeminiLiveMsg(data.connect_error || okMsg, Boolean(data.connect_error));
    }
    return data;
  } catch (err) {
    setGeminiLiveMsg(String(err), true);
    return null;
  }
}

els.voiceEngineSeg?.querySelectorAll('[data-voice-engine]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const targetMode = btn.dataset.voiceEngine;
    if (!targetMode) return;
    syncVoiceEngineUi(targetMode, geminiLiveState, { animate: true });
    applyVoiceEngineUpdate({ voice_engine_mode: targetMode }, { silentMsg: true });
  });
});

els.liveVoiceOutputSeg?.querySelectorAll('[data-live-output]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const targetOut = btn.dataset.liveOutput;
    if (!targetOut) return;
    const optimistic = { ...(geminiLiveState || {}), live_voice_output: targetOut };
    syncVoiceEngineUi(voiceEngineMode, optimistic, { animate: true });
    applyVoiceEngineUpdate({ live_voice_output: targetOut }, { silentMsg: false });
    if (targetOut === 'gemini_native' && activeAlertType === 'live-breeze-fallback') {
      hideAlert();
    }
  });
});

function fallbackLiveToGeminiNative() {
  const optimistic = {
    ...(geminiLiveState || {}),
    live_voice_output: 'gemini_native',
    live_breeze: { ...(geminiLiveState?.live_breeze || {}), breeze_degraded: false, last_error: '' },
  };
  syncVoiceEngineUi(voiceEngineMode, optimistic, { animate: true });
  applyVoiceEngineUpdate({ live_voice_output: 'gemini_native' }, { silentMsg: false });
  if (activeAlertType === 'live-breeze-fallback') {
    hideAlert();
  }
}

els.drwBtnLiveFallbackNative?.addEventListener('click', fallbackLiveToGeminiNative);
els.btnAlertFallbackNative?.addEventListener('click', fallbackLiveToGeminiNative);

els.drwSelLiveBreezeVoice?.addEventListener('change', async () => {
  const nextVoiceId = (els.drwSelLiveBreezeVoice?.value || '').trim();
  if (!nextVoiceId) return;
  const active = presetsSnapshot?.presets?.find((p) => p.id === presetsSnapshot.active_id) || presetsSnapshot?.presets?.[0] || null;
  if (!active || !active.id) {
    setGeminiLiveMsg('当前未找到可更新的本地音色预设', true);
    return;
  }
  if (els.drwSelLiveBreezeVoice) els.drwSelLiveBreezeVoice.disabled = true;
  if (els.drwBtnLiveBreezeAudition) els.drwBtnLiveBreezeAudition.disabled = false;
  try {
    editingPresetId = active.id;
    syncVoiceIdSelect(nextVoiceId);
    const updatedPayload = { ...active, voice_id: nextVoiceId };
    const res = await fetch(`/api/presets/${encodeURIComponent(active.id)}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(updatedPayload),
    });
    const data = await res.json();
    if (!res.ok) {
      setGeminiLiveMsg(data.error || '切换本地 Breeze 音色失败', true);
      return;
    }
    if (geminiLiveState && typeof geminiLiveState === 'object') {
      geminiLiveState = {
        ...geminiLiveState,
        active_breeze_voice_id: nextVoiceId,
        active_breeze_preset_name: active.name || geminiLiveState.active_breeze_preset_name || '',
      };
    }
    renderPresets(data);
    setGeminiLiveMsg(`已即时切换本地 Breeze 音色：${nextVoiceId}（无需重连 Gemini Live）`, false);
  } catch (err) {
    setGeminiLiveMsg(`切换本地 Breeze 音色失败：${err?.message || err}`, true);
  } finally {
    if (els.drwSelLiveBreezeVoice) els.drwSelLiveBreezeVoice.disabled = false;
  }
});

els.drwBtnLiveBreezeAudition?.addEventListener('click', async () => {
  const selectedVoice = (els.drwSelLiveBreezeVoice?.value || '').trim();
  if (!selectedVoice) {
    setGeminiLiveMsg('请先选择一个本地 Breeze 音色', true);
    return;
  }
  const active = presetsSnapshot?.presets?.find((p) => p.id === presetsSnapshot.active_id) || presetsSnapshot?.presets?.[0] || null;
  player.unlock();
  exitDemo();
  auditionInFlight = true;
  const payload = active
    ? { ...active, voice_id: selectedVoice }
    : {
      name: 'Live 本地音色试听',
      voice_id: selectedVoice,
      instruction: 'Speak clearly and naturally at a steady pace.',
      cfg_scale: 1.0,
      seed: 42,
      sample_text: '你好，这是本地 Breeze 定制音色试听。',
    };
  setGeminiLiveMsg(`正在试听本地 Breeze 音色「${selectedVoice}」…`, false);
  try {
    const res = await fetch('/api/audition', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ preset: payload, text: payload.sample_text || '你好，这是本地 Breeze 定制音色试听。' }),
    });
    const data = await res.json();
    if (!res.ok) {
      auditionInFlight = false;
      setGeminiLiveMsg(data.error || '试听请求失败', true);
      if (data.code === 'voice_invalid' || data.code === 'breeze_offline') {
        showAlert(data.error, { showPresetsBtn: true });
      }
    }
  } catch (err) {
    auditionInFlight = false;
    setGeminiLiveMsg(`试听请求失败：${err?.message || err}`, true);
  }
});

// ── Local 3-Layer User Habits & Per-App Notes Card (v46) ──
function setUserHabitsMsg(text, isErr = false) {
  if (!els.drwHabitsMsg) return;
  els.drwHabitsMsg.textContent = text || '';
  els.drwHabitsMsg.classList.toggle('err', Boolean(isErr));
}

async function postUserHabitsUpdate(payload, successMsg = '已保存到本机') {
  try {
    const res = await fetch('/api/user_habits', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      setUserHabitsMsg(data.error || '更新失败', true);
      return null;
    }
    syncUserHabitsUi(data);
    if (successMsg) setUserHabitsMsg(successMsg, false);
    return data;
  } catch (err) {
    setUserHabitsMsg(String(err), true);
    return null;
  }
}

function syncUserHabitsUi(habits) {
  if (!habits || typeof habits !== 'object') return;
  userHabitsState = habits;
  const notesEnabled = habits.app_notes_enabled !== false;
  if (els.drwChkAppNotes) els.drwChkAppNotes.checked = notesEnabled;
  if (els.drwBtnAddHabitNote) els.drwBtnAddHabitNote.disabled = !notesEnabled;
  const categories = Array.isArray(habits.intent_categories) ? habits.intent_categories : [];
  const defaults = (habits.intent_defaults && typeof habits.intent_defaults === 'object') ? habits.intent_defaults : {};
  const counts = (habits.usage_counts && typeof habits.usage_counts === 'object') ? habits.usage_counts : {};
  const notes = (habits.app_notes && typeof habits.app_notes === 'object') ? habits.app_notes : {};

  const activeIntents = Object.values(defaults).filter((v) => v && v.app_name).length;
  const notesKeys = Object.keys(notes);
  if (els.userHabitsBadge) {
    els.userHabitsBadge.textContent = `${activeIntents} 场景 · ${notesKeys.length} 条笔记`;
  }

  if (els.drwHabitsIntentsList) {
    els.drwHabitsIntentsList.replaceChildren();
    const sourceLabels = {
      user_locked: '已锁定',
      learned: '自动学到',
      detected: '本机识别',
      default: '默认',
      cleared: '未设置',
    };
    for (const cat of categories) {
      const entry = defaults[cat.id] || { app_name: '', source: 'cleared', locked: false };
      const bucket = counts[cat.id] || {};
      const topStats = Object.entries(bucket)
        .sort((a, b) => Number(b[1]) - Number(a[1]))
        .slice(0, 2)
        .map(([k, v]) => `${k}×${v}`)
        .join(' · ');
      const row = document.createElement('div');
      row.className = 'habits-intent-row';
      row.dataset.intentId = cat.id;

      const meta = document.createElement('div');
      meta.className = 'habits-intent-meta';
      const lbl = document.createElement('span');
      lbl.className = 'habits-intent-label';
      lbl.textContent = cat.label || cat.id;
      const sub = document.createElement('span');
      sub.className = 'habits-intent-sub';
      const srcTag = entry.locked ? '已锁定' : (sourceLabels[entry.source] || '默认');
      sub.textContent = topStats ? `${srcTag} · ${topStats}` : srcTag;
      meta.appendChild(lbl);
      meta.appendChild(sub);

      const inp = document.createElement('input');
      inp.type = 'text';
      inp.className = 'habits-intent-input';
      inp.value = entry.app_name || '';
      inp.placeholder = (cat.candidates && cat.candidates[0]) || '软件名';
      inp.setAttribute('aria-label', `${cat.label || cat.id}默认软件`);

      const saveBtn = document.createElement('button');
      saveBtn.type = 'button';
      saveBtn.className = 'mini-btn';
      saveBtn.textContent = '锁定';
      saveBtn.addEventListener('click', () => {
        postUserHabitsUpdate(
          { action: 'set_intent_default', intent: cat.id, app_name: inp.value.trim(), locked: true },
          inp.value.trim() ? `已锁定「${cat.label}」→ ${inp.value.trim()}` : `已清空「${cat.label}」默认软件`,
        );
      });

      row.appendChild(meta);
      row.appendChild(inp);
      row.appendChild(saveBtn);
      els.drwHabitsIntentsList.appendChild(row);
    }
  }

  if (els.drwHabitsNotesList) {
    els.drwHabitsNotesList.replaceChildren();
    if (notesKeys.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'habits-empty-hint';
      empty.textContent = '暂无单软件经验笔记；可在下方添加 1-2 行防踩坑诀窍。';
      els.drwHabitsNotesList.appendChild(empty);
    } else {
      for (const appName of notesKeys) {
        const item = document.createElement('div');
        item.className = 'habits-note-item';
        item.dataset.appName = appName;

        const body = document.createElement('div');
        body.className = 'habits-note-body';
        const appSpan = document.createElement('span');
        appSpan.className = 'habits-note-app';
        appSpan.textContent = appName;
        const txtSpan = document.createElement('span');
        txtSpan.textContent = notes[appName];
        body.appendChild(appSpan);
        body.appendChild(txtSpan);

        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'habits-note-del';
        delBtn.textContent = '×';
        delBtn.title = `删除 ${appName} 的经验笔记`;
        delBtn.setAttribute('aria-label', `删除 ${appName} 的经验笔记`);
        delBtn.addEventListener('click', () => {
          postUserHabitsUpdate({ action: 'delete_app_note', app_name: appName }, `已删除「${appName}」经验笔记`);
        });

        item.appendChild(body);
        item.appendChild(delBtn);
        els.drwHabitsNotesList.appendChild(item);
      }
    }
  }
}

els.drwChkAppNotes?.addEventListener('change', async () => {
  const toggle = els.drwChkAppNotes;
  toggle.disabled = true;
  const res = await postUserHabitsUpdate({ action: 'set_app_notes_enabled', enabled: toggle.checked });
  if (!res) toggle.checked = userHabitsState?.app_notes_enabled !== false;
  toggle.disabled = false;
});

els.drwBtnAddHabitNote?.addEventListener('click', async (e) => {
  if (!e.isTrusted) return;
  const appName = (els.drwFHabitNoteApp?.value || '').trim();
  const noteText = (els.drwFHabitNoteText?.value || '').trim();
  if (!appName || !noteText) {
    setUserHabitsMsg('请填写软件名和经验笔记内容', true);
    return;
  }
  const res = await postUserHabitsUpdate(
    { action: 'set_app_note', app_name: appName, note: noteText, confirmed: true },
    `已保存「${appName}」经验笔记`,
  );
  if (res) {
    if (els.drwFHabitNoteApp) els.drwFHabitNoteApp.value = '';
    if (els.drwFHabitNoteText) els.drwFHabitNoteText.value = '';
  }
});

els.drwBtnResetHabits?.addEventListener('click', () => {
  postUserHabitsUpdate({ action: 'reset' }, '已恢复内置默认场景与通用经验笔记');
});

els.drwBtnClearHabits?.addEventListener('click', () => {
  postUserHabitsUpdate({ action: 'clear' }, '已一键清空全部本地习惯与经验笔记');
});

els.drwSelLiveModelPreset?.addEventListener('change', () => {
  const v = els.drwSelLiveModelPreset.value;
  if (v && v !== '__custom__' && els.drwFLiveModel) {
    els.drwFLiveModel.value = v;
  }
  geminiLiveDirty = true;
});

els.drwSelLiveVoice?.addEventListener('change', () => {
  const voiceName = (els.drwSelLiveVoice?.value || 'Puck').trim();
  const optimistic = { ...(geminiLiveState || {}), voice_name: voiceName };
  syncVoiceEngineUi(voiceEngineMode, optimistic, { animate: false });
  applyVoiceEngineUpdate({ voice_engine_mode: voiceEngineMode, voice_name: voiceName }, { silentMsg: false });
});

for (const inp of [els.drwFLiveModel, els.drwSelLiveThinking, els.drwFLiveApiKeyEnv, els.drwFLiveApiKey]) {
  inp?.addEventListener('input', () => { geminiLiveDirty = true; });
  inp?.addEventListener('change', () => { geminiLiveDirty = true; });
}

els.drwBtnSaveGeminiLive?.addEventListener('click', () => {
  const payload = {
    voice_engine_mode: voiceEngineMode,
    model: (els.drwFLiveModel?.value || '').trim(),
    voice_name: els.drwSelLiveVoice?.value || 'Puck',
    thinking_level: els.drwSelLiveThinking?.value ?? 'minimal',
    api_key_env: (els.drwFLiveApiKeyEnv?.value || 'GEMINI_API_KEY').trim(),
  };
  const memKey = (els.drwFLiveApiKey?.value || '').trim();
  if (memKey) {
    payload.api_key = memKey;
  }
  applyVoiceEngineUpdate(payload);
});

els.drwBtnRefreshLiveModels?.addEventListener('click', async () => {
  setGeminiLiveMsg('正在查询可用 BidiGenerateContent 模型…', false);
  try {
    const res = await fetch('/api/gemini_live/models');
    const data = await res.json();
    if (data.recommended_models) {
      populateLiveModelSelect(data.recommended_models, els.drwFLiveModel?.value || '');
    }
    if (data.ok) {
      setGeminiLiveMsg(`已探测到 ${data.count || 0} 个可用 Live 模型`, false);
    } else {
      setGeminiLiveMsg(data.error || '未能在线探测，保留内置推荐模型', true);
    }
  } catch (err) {
    setGeminiLiveMsg(`探测失败：${err}`, true);
  }
});

// ── Desktop Computer Use & GUI Agent Card (v39/v43) ──
function setGuiTestMsg(text, state = '') {
  if (!els.drwGuiTestMsg) return;
  els.drwGuiTestMsg.textContent = text || '';
  els.drwGuiTestMsg.dataset.state = state || '';
}

function syncGuiProviderPanelVisibility(provider) {
  const isOpenai = provider === 'openai_compat';
  if (els.drwGuiEngineBox) {
    els.drwGuiEngineBox.dataset.provider = isOpenai ? 'openai_compat' : 'gemini_native';
  }
  if (els.drwGuiGeminiPanel) {
    els.drwGuiGeminiPanel.hidden = isOpenai;
  }
  if (els.drwGuiOpenaiPanel) {
    els.drwGuiOpenaiPanel.hidden = !isOpenai;
  }
  if (els.drwGuiOpenaiAdvPanel) {
    els.drwGuiOpenaiAdvPanel.hidden = !isOpenai;
  }
  if (els.drwBtnSaveGuiEngine) {
    els.drwBtnSaveGuiEngine.hidden = !isOpenai;
  }
}

let lastGuiTokenTotal = 0;
let lastGuiTokenCalls = 0;
let guiTokenPulseTimer = null;

function formatCompactTokens(val) {
  const n = Math.max(0, Math.round(Number(val) || 0));
  if (n < 1000) return String(n);
  if (n < 1000000) {
    const k = n / 1000;
    const str = k >= 100 ? k.toFixed(0) : k.toFixed(1).replace(/\.0$/, '');
    return `${str}k`;
  }
  const m = n / 1000000;
  const str = m >= 10 ? m.toFixed(1).replace(/\.0$/, '') : m.toFixed(2).replace(/\.?0+$/, '');
  return `${str}M`;
}

function formatExactTokens(val) {
  return Math.max(0, Math.round(Number(val) || 0)).toLocaleString('en-US');
}

function syncGuiTokenUsageUi(tokenUsage) {
  const tu = tokenUsage && typeof tokenUsage === 'object' ? tokenUsage : null;
  const sess = tu?.session && typeof tu.session === 'object' ? tu.session : {};
  const last = tu?.last_task && typeof tu.last_task === 'object' ? tu.last_task : {};
  const inTok = Math.max(0, Math.round(Number(sess.input_tokens) || 0));
  const cachedTok = Math.max(0, Math.round(Number(sess.cached_tokens) || 0));
  const outTok = Math.max(0, Math.round(Number(sess.output_tokens) || 0));
  const reasonTok = Math.max(0, Math.round(Number(sess.reasoning_tokens) || 0));
  const totalTok = Math.max(0, Math.round(Number(sess.total_tokens) || 0));
  const calls = Math.max(0, Math.round(Number(sess.calls) || 0));
  const reportedCalls = Math.max(0, Math.round(Number(sess.reported_calls) || 0));
  const unreportedCalls = Math.max(0, Math.round(Number(sess.unreported_calls) || 0));
  const cacheRateNum = Number.isFinite(Number(sess.cache_hit_rate))
    ? Math.max(0, Math.min(100, Number(sess.cache_hit_rate)))
    : (inTok > 0 ? Math.min(100, (cachedTok / inTok) * 100) : 0);
  const cacheRateText = `${cacheRateNum.toFixed(cacheRateNum >= 10 || cacheRateNum === 0 ? 0 : 1)}%`;

  const lastTotal = Math.max(0, Math.round(Number(last.total_tokens) || 0));
  const lastIn = Math.max(0, Math.round(Number(last.input_tokens) || 0));
  const lastCached = Math.max(0, Math.round(Number(last.cached_tokens) || 0));
  const lastOut = Math.max(0, Math.round(Number(last.output_tokens) || 0));
  const lastRounds = Math.max(0, Math.round(Number(last.rounds) || 0));
  const lastGoal = String(last.goal || '').trim();
  const lastModel = String(last.model || '').trim();

  const hasUsage = totalTok > 0 || calls > 0 || lastTotal > 0;
  const increased = totalTok > lastGuiTokenTotal || calls > lastGuiTokenCalls;
  lastGuiTokenTotal = totalTok;
  lastGuiTokenCalls = calls;

  if (els.guiTokensVal) {
    els.guiTokensVal.textContent = formatCompactTokens(totalTok);
  }
  if (els.btnGuiTokens) {
    els.btnGuiTokens.dataset.hasUsage = String(hasUsage);
    const lines = [
      'GUI 视觉模型 Token 统计（点击打开操控明细）',
      `本会话：总计 ${formatExactTokens(totalTok)} · 输入 ${formatExactTokens(inTok)} · 缓存 ${formatExactTokens(cachedTok)} (${cacheRateNum.toFixed(1)}%) · 输出 ${formatExactTokens(outTok)}${reasonTok > 0 ? ` · 思考 ${formatExactTokens(reasonTok)}` : ''}`,
      `调用次数：${calls} 次（已上报 ${reportedCalls} / 未上报 ${unreportedCalls}）`,
    ];
    if (lastGoal || lastTotal > 0 || lastRounds > 0) {
      const taskMeta = [lastRounds > 0 ? `${lastRounds} 轮` : '', lastModel].filter(Boolean).join(' · ');
      const goalLabel = lastGoal ? `${lastGoal.slice(0, 28)}${lastGoal.length > 28 ? '…' : ''}` : '最近任务';
      lines.push(
        `上次任务：${goalLabel}${taskMeta ? ` (${taskMeta})` : ''} · 总计 ${formatExactTokens(lastTotal)}（入 ${formatExactTokens(lastIn)} / 缓 ${formatExactTokens(lastCached)} / 出 ${formatExactTokens(lastOut)}）`
      );
    } else {
      lines.push('上次任务：暂无记录');
    }
    const byModel = tu?.by_model && typeof tu.by_model === 'object' ? tu.by_model : null;
    if (byModel) {
      const mEntries = Object.entries(byModel);
      if (mEntries.length > 0) {
        const mText = mEntries
          .slice(0, 4)
          .map(([mName, mStat]) => `${mName}: ${formatCompactTokens(mStat?.total_tokens || 0)} (${Number(mStat?.calls || 0)}次)`)
          .join(' | ');
        lines.push(`按模型：${mText}`);
      }
    }
    els.btnGuiTokens.title = lines.join('\n');
    if (increased) {
      els.btnGuiTokens.classList.remove('is-pulsing');
      void els.btnGuiTokens.offsetWidth;
      els.btnGuiTokens.classList.add('is-pulsing');
      if (guiTokenPulseTimer) clearTimeout(guiTokenPulseTimer);
      guiTokenPulseTimer = setTimeout(() => {
        els.btnGuiTokens?.classList.remove('is-pulsing');
        guiTokenPulseTimer = null;
      }, 650);
    }
  }

  if (els.drwGuiTokenBar) {
    els.drwGuiTokenBar.dataset.hasUsage = String(hasUsage);
  }
  if (els.drwGuiTokenSummary) {
    const unreportedSuffix = unreportedCalls > 0 && totalTok === 0 ? ` · 未上报 ${unreportedCalls}次` : '';
    els.drwGuiTokenSummary.textContent =
      `Token 总计 ${formatCompactTokens(totalTok)} · 输入 ${formatCompactTokens(inTok)} (缓存 ${cacheRateText}) · 输出 ${formatCompactTokens(outTok)} · 最近 ${formatCompactTokens(lastTotal)}${unreportedSuffix}`;
    els.drwGuiTokenSummary.title = els.btnGuiTokens?.title || '';
  }
  if (els.drwBtnResetGuiTokens) {
    els.drwBtnResetGuiTokens.disabled = !hasUsage;
  }
}

function syncDesktopControlUi(dcState, explicitEvent = null) {
  if (!dcState || typeof dcState !== 'object') return;
  desktopControlState = dcState;
  const enabled = Boolean(dcState.desktop_control_enabled);
  const confirmHigh = Boolean(dcState.confirm_high_risk);
  const spec = dcState.speculative_early_act && typeof dcState.speculative_early_act === 'object'
    ? dcState.speculative_early_act
    : null;
  const specEnabled = spec
    ? Boolean(spec.enabled ?? spec.speculative_early_act_enabled ?? true)
    : Boolean(dcState.speculative_early_act_enabled ?? true);
  const specHits = Number(spec?.speculative_hits || 0);
  const ga = dcState.gui_agent && typeof dcState.gui_agent === 'object' ? dcState.gui_agent : null;
  const pendingCount = Number(dcState.pending_confirmation_count || 0) + Number(ga?.pending_confirmation_count || 0);
  const abortFlag = Boolean(dcState.abort_flag);
  const guiActive = Boolean(ga?.active);
  const provider = ga?.provider === 'openai_compat' ? 'openai_compat' : 'gemini_native';
  const primaryModel = (ga?.primary_model || 'gemini-3-flash-preview').trim();
  const fallbackModel = (ga?.fallback_model || 'gemini-3.5-flash-lite').trim();
  const openaiModel = (ga?.openai_model || 'gpt-6.1-terra').trim();
  const activeModel = (ga?.active_model || (provider === 'openai_compat' ? openaiModel : primaryModel)).trim();
  const capMaxW = Number(ga?.capture_max_width || 1067);

  if (els.desktopControlCard) {
    els.desktopControlCard.dataset.enabled = String(enabled);
  }
  if (els.drwChkDesktopControl) {
    els.drwChkDesktopControl.checked = enabled;
  }
  if (els.drwChkDesktopConfirmHighRisk) {
    els.drwChkDesktopConfirmHighRisk.checked = confirmHigh;
    els.drwChkDesktopConfirmHighRisk.disabled = !enabled;
  }
  if (els.drwChkSpeculativeEarlyAct) {
    els.drwChkSpeculativeEarlyAct.checked = specEnabled;
    els.drwChkSpeculativeEarlyAct.disabled = !enabled;
  }
  if (els.drwSpeculativeHitsBadge) {
    els.drwSpeculativeHitsBadge.dataset.hits = String(specHits);
    els.drwSpeculativeHitsBadge.dataset.enabled = String(enabled && specEnabled);
    els.drwSpeculativeHitsBadge.textContent = (!enabled || !specEnabled)
      ? `已关闭 · 命中 ${specHits} 次`
      : `命中 ${specHits} 次`;
  }
  if (els.drwGuiProviderBadge) {
    els.drwGuiProviderBadge.textContent = provider === 'openai_compat'
      ? `OpenAI/CPA · ${capMaxW}px`
      : `Gemini 原生 · ${capMaxW}px`;
  }
  if (!guiEngineDirty) {
    if (els.drwSelGuiProvider) {
      els.drwSelGuiProvider.value = provider;
      els.drwSelGuiProvider.disabled = !enabled;
    }
    syncGuiProviderPanelVisibility(provider);
    if (els.drwFGuiOpenaiBaseUrl && ga?.openai_base_url) {
      els.drwFGuiOpenaiBaseUrl.value = ga.openai_base_url;
    }
    if (els.drwFGuiOpenaiModel) {
      els.drwFGuiOpenaiModel.value = openaiModel;
    }
    if (els.drwSelGuiOpenaiModelPreset) {
      const presetVals = Array.from(els.drwSelGuiOpenaiModelPreset.options).map((o) => o.value);
      els.drwSelGuiOpenaiModelPreset.value = presetVals.includes(openaiModel) ? openaiModel : '__custom__';
    }
    if (els.drwSelGuiEffort) {
      els.drwSelGuiEffort.value = ga?.reasoning_effort ?? 'none';
    }
    if (els.drwSelGuiApiFormat) {
      els.drwSelGuiApiFormat.value = ga?.openai_api_format || 'auto';
    }
    if (els.drwSelGuiServiceTier) {
      els.drwSelGuiServiceTier.value = ga?.service_tier || 'auto';
    }
    if (els.drwFGuiOpenaiKeyEnv) {
      els.drwFGuiOpenaiKeyEnv.value = ga?.openai_api_key_env || 'OPENAI_API_KEY';
    }
  }
  if (els.drwSelGuiModel) {
    const hasOpt = Array.from(els.drwSelGuiModel.options).some((o) => o.value === primaryModel);
    if (!hasOpt && primaryModel) {
      const opt = document.createElement('option');
      opt.value = primaryModel;
      opt.textContent = primaryModel;
      els.drwSelGuiModel.appendChild(opt);
    }
    if (primaryModel) {
      els.drwSelGuiModel.value = primaryModel;
    }
    els.drwSelGuiModel.disabled = !enabled;
  }
  if (els.drwBtnTestGuiModel) {
    els.drwBtnTestGuiModel.disabled = !enabled;
  }
  if (els.drwBtnSaveGuiEngine) {
    els.drwBtnSaveGuiEngine.disabled = !enabled;
  }
  if (els.desktopControlBadge) {
    if (!enabled) {
      els.desktopControlBadge.textContent = '已关闭 · 全拦截';
    } else if (guiActive) {
      els.desktopControlBadge.textContent = `GUI 执行中 (R${ga.current_round || 1}/${ga.max_rounds || 6})`;
    } else if (pendingCount > 0) {
      els.desktopControlBadge.textContent = `待口头确认 (${pendingCount})`;
    } else if (abortFlag) {
      els.desktopControlBadge.textContent = '已急停 · 待命';
    } else {
      els.desktopControlBadge.textContent = confirmHigh ? '已启用 · 护栏开启' : '已启用 · 免确认';
    }
  }
  const latest = explicitEvent || ga?.last_event || dcState.last_event || null;
  if (els.desktopActionStatusBar && els.desktopActionStatusText) {
    if (!enabled) {
      els.desktopActionStatusBar.dataset.status = 'blocked';
      els.desktopActionStatusText.textContent = latest?.summary
        ? `总开关已关闭 · ${latest.summary}`
        : '总开关已关闭：已拦截全部桌面与 GUI 视觉操控';
    } else if (guiActive) {
      els.desktopActionStatusBar.dataset.status = 'running';
      const curRound = Number(ga.current_round || 1);
      const maxRounds = Number(ga.max_rounds || 6);
      const curModel = ga.current_model || activeModel;
      els.desktopActionStatusText.textContent = latest?.summary
        ? latest.summary
        : `GUI 引擎 第 ${curRound}/${maxRounds} 轮 · ${curModel}`;
    } else if (latest && latest.summary) {
      els.desktopActionStatusBar.dataset.status = latest.status || 'idle';
      const hasMeta = latest.model && !latest.summary.includes(latest.model);
      const roundTag = latest.round ? `第 ${latest.round}/${latest.max_rounds || ga?.max_rounds || 6} 轮 · ` : '';
      els.desktopActionStatusText.textContent = hasMeta
        ? `${roundTag}${latest.model} · ${latest.summary}`
        : latest.summary;
    } else {
      els.desktopActionStatusBar.dataset.status = 'idle';
      if (provider === 'openai_compat') {
        const effTag = ga?.reasoning_effort ? `effort=${ga.reasoning_effort}` : 'effort=default';
        els.desktopActionStatusText.textContent = `就绪：OpenAI/CPA 视觉引擎待命（${openaiModel} · ${effTag}）`;
      } else {
        els.desktopActionStatusText.textContent = confirmHigh
          ? `就绪：GUI 视觉引擎待命（${primaryModel} · 自动兜底 ${fallbackModel}）`
          : `就绪：GUI 视觉引擎待命（${primaryModel} · 免确认模式）`;
      }
    }
  }
  syncGuiTokenUsageUi(ga?.token_usage || null);
  if (dcState.pending_window_selection && Array.isArray(dcState.pending_window_selection.candidates) && dcState.pending_window_selection.candidates.length >= 2) {
    renderWindowDisambiguation(dcState.pending_window_selection);
  } else if (pendingWindowDisambiguation && Number(dcState.pending_window_selection_count || 0) === 0) {
    hideWindowDisambiguation();
  }
}

function hideWindowDisambiguation() {
  if (windowDisambigExpireTimer) {
    clearTimeout(windowDisambigExpireTimer);
    windowDisambigExpireTimer = null;
  }
  pendingWindowDisambiguation = null;
  if (els.windowDisambigCard) {
    els.windowDisambigCard.hidden = true;
  }
  if (els.windowDisambigList) {
    els.windowDisambigList.innerHTML = '';
  }
}

function renderWindowDisambiguation(payload) {
  if (!payload || !Array.isArray(payload.candidates) || payload.candidates.length < 2) {
    hideWindowDisambiguation();
    return;
  }
  const token = String(payload.selection_token || '').trim();
  if (!token) return;
  pendingWindowDisambiguation = {
    selection_token: token,
    query: String(payload.query || '').trim(),
    tool: String(payload.tool || 'desktop_focus_window'),
    candidates: payload.candidates.slice(0, 6),
    expires_in_s: Number(payload.expires_in_s || 30),
  };
  if (els.windowDisambigQuery) {
    els.windowDisambigQuery.textContent = pendingWindowDisambiguation.query || '多窗口';
  }
  if (els.windowDisambigList) {
    els.windowDisambigList.innerHTML = '';
    for (const cand of pendingWindowDisambiguation.candidates) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'disambig-item';
      btn.dataset.windowIndex = String(cand.index);
      btn.dataset.hwnd = String(cand.hwnd);
      btn.setAttribute('role', 'option');

      const idxSpan = document.createElement('span');
      idxSpan.className = 'disambig-idx mono';
      idxSpan.textContent = String(cand.index);

      const info = document.createElement('span');
      info.className = 'disambig-info';

      const titleEl = document.createElement('span');
      titleEl.className = 'disambig-title';
      titleEl.textContent = cand.title || cand.process_name || `窗口 ${cand.index}`;

      const metaEl = document.createElement('span');
      metaEl.className = 'disambig-meta mono';
      const procText = cand.process_name || 'window';
      metaEl.textContent = cand.minimized ? `${procText} · 已最小化` : procText;

      info.appendChild(titleEl);
      info.appendChild(metaEl);
      btn.appendChild(idxSpan);
      btn.appendChild(info);
      btn.addEventListener('click', () => {
        selectDisambiguatedWindow(token, Number(cand.index), Number(cand.hwnd));
      });
      els.windowDisambigList.appendChild(btn);
    }
  }
  if (els.windowDisambigCard) {
    els.windowDisambigCard.hidden = false;
  }
  if (windowDisambigExpireTimer) {
    clearTimeout(windowDisambigExpireTimer);
  }
  const ttlMs = Math.max(3000, Math.min(60000, Number(payload.remaining_s || payload.expires_in_s || 30) * 1000));
  windowDisambigExpireTimer = setTimeout(() => {
    hideWindowDisambiguation();
  }, ttlMs);
}

async function selectDisambiguatedWindow(selectionToken, windowIndex, hwnd) {
  try {
    const res = await fetch('/api/desktop_control/select_window', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        selection_token: selectionToken,
        window_index: windowIndex,
        hwnd,
      }),
    });
    const data = await res.json();
    hideWindowDisambiguation();
    if (data.desktop_control) {
      syncDesktopControlUi(data.desktop_control);
    }
    if (!res.ok && !data.requires_confirmation) {
      showAlert(data.error || '切换目标窗口失败');
      return null;
    }
    if (data.title) {
      flashStageEvent(`已选定窗口：${data.title}`);
    }
    return data;
  } catch (err) {
    showAlert(`选择窗口请求失败：${err}`);
    return null;
  }
}

els.btnCloseDisambig?.addEventListener('click', async () => {
  const tok = pendingWindowDisambiguation?.selection_token || '';
  hideWindowDisambiguation();
  if (tok) {
    try {
      await fetch('/api/desktop_control/select_window', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'cancel', selection_token: tok }),
      });
    } catch (_e) {}
  }
});

async function applyDesktopControlUpdate(payload) {
  try {
    const res = await fetch('/api/desktop_control', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      showAlert(data.error || '桌面操控设置更新失败');
      return null;
    }
    const snap = data.desktop_control || data;
    syncDesktopControlUi(snap);
    return data;
  } catch (err) {
    showAlert(`桌面操控请求失败：${err}`);
    return null;
  }
}

els.drwChkDesktopControl?.addEventListener('change', () => {
  applyDesktopControlUpdate({ desktop_control_enabled: Boolean(els.drwChkDesktopControl.checked) });
});

els.drwChkDesktopConfirmHighRisk?.addEventListener('change', () => {
  applyDesktopControlUpdate({ confirm_high_risk: Boolean(els.drwChkDesktopConfirmHighRisk.checked) });
});

els.drwChkSpeculativeEarlyAct?.addEventListener('change', () => {
  applyDesktopControlUpdate({ speculative_early_act_enabled: Boolean(els.drwChkSpeculativeEarlyAct.checked) });
});

els.drwBtnResetGuiTokens?.addEventListener('click', async () => {
  if (!els.drwBtnResetGuiTokens) return;
  els.drwBtnResetGuiTokens.disabled = true;
  await applyDesktopControlUpdate({ reset_gui_token_usage: true, reason: 'ui_reset_button' });
});

els.drwSelGuiModel?.addEventListener('change', () => {
  applyDesktopControlUpdate({ gui_primary_model: String(els.drwSelGuiModel.value || '').trim() });
});

els.drwSelGuiProvider?.addEventListener('change', async () => {
  const nextProv = String(els.drwSelGuiProvider.value || 'gemini_native').trim();
  syncGuiProviderPanelVisibility(nextProv);
  setGuiTestMsg('');
  guiEngineDirty = false;
  const payload = { gui_provider: nextProv };
  if (nextProv === 'openai_compat') {
    const bu = String(els.drwFGuiOpenaiBaseUrl?.value || '').trim();
    const mdl = String(els.drwFGuiOpenaiModel?.value || '').trim();
    if (bu) payload.gui_openai_base_url = bu;
    if (mdl) payload.gui_openai_model = mdl;
    payload.gui_reasoning_effort = String(els.drwSelGuiEffort?.value ?? 'none');
    payload.gui_openai_api_format = String(els.drwSelGuiApiFormat?.value || 'auto');
    payload.gui_service_tier = String(els.drwSelGuiServiceTier?.value || 'auto');
    const envN = String(els.drwFGuiOpenaiKeyEnv?.value || '').trim();
    if (envN) payload.gui_openai_api_key_env = envN;
  }
  await applyDesktopControlUpdate(payload);
});

els.drwSelGuiOpenaiModelPreset?.addEventListener('change', async () => {
  const val = String(els.drwSelGuiOpenaiModelPreset.value || '');
  if (val === '__custom__') {
    if (els.drwControlAdvDetails) els.drwControlAdvDetails.open = true;
    if (els.drwGuiOpenaiAdvPanel) els.drwGuiOpenaiAdvPanel.hidden = false;
    guiEngineDirty = true;
    requestAnimationFrame(() => els.drwFGuiOpenaiModel?.focus());
    return;
  }
  if (val && els.drwFGuiOpenaiModel) {
    els.drwFGuiOpenaiModel.value = val;
    guiEngineDirty = false;
    await applyDesktopControlUpdate({ gui_provider: 'openai_compat', gui_openai_model: val });
  }
});

for (const inp of [
  els.drwFGuiOpenaiBaseUrl,
  els.drwFGuiOpenaiModel,
  els.drwSelGuiEffort,
  els.drwSelGuiApiFormat,
  els.drwSelGuiServiceTier,
  els.drwFGuiOpenaiKeyEnv,
  els.drwFGuiOpenaiKey,
]) {
  inp?.addEventListener('input', () => {
    guiEngineDirty = true;
  });
  inp?.addEventListener('change', () => {
    guiEngineDirty = true;
  });
}

els.drwBtnSaveGuiEngine?.addEventListener('click', async () => {
  const provider = String(els.drwSelGuiProvider?.value || 'openai_compat').trim();
  const payload = {
    gui_provider: provider,
    gui_openai_base_url: String(els.drwFGuiOpenaiBaseUrl?.value || '').trim(),
    gui_openai_model: String(els.drwFGuiOpenaiModel?.value || '').trim(),
    gui_reasoning_effort: String(els.drwSelGuiEffort?.value ?? 'none'),
    gui_openai_api_format: String(els.drwSelGuiApiFormat?.value || 'auto'),
    gui_service_tier: String(els.drwSelGuiServiceTier?.value || 'auto'),
    gui_openai_api_key_env: String(els.drwFGuiOpenaiKeyEnv?.value || '').trim() || 'OPENAI_API_KEY',
  };
  const memKey = String(els.drwFGuiOpenaiKey?.value || '').trim();
  if (memKey) {
    payload.gui_openai_api_key = memKey;
  }
  setGuiTestMsg('保存中…');
  const res = await applyDesktopControlUpdate(payload);
  if (res) {
    guiEngineDirty = false;
    if (els.drwFGuiOpenaiKey) {
      els.drwFGuiOpenaiKey.value = '';
    }
    setGuiTestMsg(memKey ? '已应用（临时密钥仅留内存）' : '已应用并持久化配置', 'ok');
  } else {
    setGuiTestMsg('配置校验失败', 'error');
  }
});

els.drwBtnTestGuiModel?.addEventListener('click', async () => {
  const provider = String(els.drwSelGuiProvider?.value || 'gemini_native').trim();
  const body = { provider };
  if (provider === 'openai_compat') {
    body.base_url = String(els.drwFGuiOpenaiBaseUrl?.value || '').trim();
    body.model = String(els.drwFGuiOpenaiModel?.value || '').trim() || 'gpt-6.1-terra';
    body.api_format = String(els.drwSelGuiApiFormat?.value || 'auto');
    body.reasoning_effort = String(els.drwSelGuiEffort?.value ?? 'none');
    body.service_tier = String(els.drwSelGuiServiceTier?.value || 'auto');
    body.api_key_env = String(els.drwFGuiOpenaiKeyEnv?.value || '').trim() || 'OPENAI_API_KEY';
    const memKey = String(els.drwFGuiOpenaiKey?.value || '').trim();
    if (memKey) body.api_key = memKey;
  } else {
    body.model = String(els.drwSelGuiModel?.value || '').trim() || 'gemini-3-flash-preview';
  }
  if (els.drwBtnTestGuiModel) els.drwBtnTestGuiModel.disabled = true;
  setGuiTestMsg('探测连通性中…');
  try {
    const res = await fetch('/api/desktop_control/test_gui_model', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (res.ok && data.ok) {
      const ms = data.latency_ms != null ? `${Math.round(Number(data.latency_ms))}ms` : 'ok';
      setGuiTestMsg(`连通正常 · ${data.model} (${ms})`, 'ok');
    } else {
      setGuiTestMsg(`未连通：${data.error || `HTTP ${res.status}`}`, 'error');
    }
  } catch (err) {
    setGuiTestMsg(`探针异常：${err}`, 'error');
  } finally {
    if (els.drwBtnTestGuiModel) {
      els.drwBtnTestGuiModel.disabled = !Boolean(desktopControlState?.desktop_control_enabled ?? true);
    }
  }
});

els.drwBtnDesktopEmergencyStop?.addEventListener('click', () => {
  applyDesktopControlUpdate({ action: 'emergency_stop', reason: 'manual_emergency_stop' });
});

// ── Screen Vision Privacy, On-Demand / Continuous Watch & v37 Instant Glasses Sync ──
function isGlassesWatchingState(svState) {
  if (!svState || typeof svState !== 'object') return false;
  const enabled = Boolean(svState.screen_vision_enabled);
  const watchEnabled = Boolean(svState.continuous_watch_enabled);
  const watchRunning = Boolean(svState.continuous_watch_running);
  return enabled && (watchRunning || watchEnabled);
}

function triggerQuickPeekDeduped(durationMs = 1300) {
  const now = performance.now();
  if (now - lastQuickPeekTriggerMs < 220) return;
  lastQuickPeekTriggerMs = now;
  sphere.triggerQuickPeek?.(durationMs);
}

function syncScreenVisionUi(svState, explicitEvent = null) {
  if (!svState || typeof svState !== 'object') return;
  screenVisionState = svState;
  const enabled = Boolean(svState.screen_vision_enabled);
  const watchEnabled = Boolean(svState.continuous_watch_enabled);
  const watchRunning = Boolean(svState.continuous_watch_running);
  const watchActive = enabled && (watchEnabled || watchRunning);
  const glassesWatching = isGlassesWatchingState(svState);
  const scope = svState.default_scope === 'screen' ? 'screen' : 'window';
  const framesSent = Number(svState.image_frames_sent ?? svState.frames_sent ?? 0);
  const liveConnected = Boolean(svState.live_connected ?? geminiLiveState?.connected);

  document.documentElement.dataset.screenWatch = String(watchActive);
  document.documentElement.dataset.glassesWatching = String(glassesWatching);
  if (lastGlassesWatching !== glassesWatching) {
    lastGlassesWatching = glassesWatching;
    sphere.setGlassesState?.(glassesWatching ? 'watching' : 'off');
  }

  if (els.btnScreenVision) {
    els.btnScreenVision.dataset.visionEnabled = String(enabled);
    els.btnScreenVision.dataset.watch = String(watchActive);
    els.btnScreenVision.setAttribute('aria-pressed', String(watchActive));
    if (watchActive) {
      els.btnScreenVision.title = watchRunning
        ? `屏幕视觉：持续盯屏运行中（已发 ${framesSent} 帧 · 点击一键停止）`
        : '屏幕视觉：持续盯屏已开启（连接 Gemini Live 后生效 · 点击一键关闭）';
    } else if (!enabled) {
      els.btnScreenVision.title = '屏幕视觉：已关闭（点击打开设置重新启用）';
    } else if (liveConnected) {
      els.btnScreenVision.title = `屏幕视觉：按需看屏就绪（已发 ${framesSent} 帧 · 点击喂 1 帧）`;
    } else {
      els.btnScreenVision.title = '屏幕视觉：按需看屏就绪（点击打开隐私与看屏设置）';
    }
  }
  if (els.orbVisionIndicator) {
    els.orbVisionIndicator.hidden = !watchActive;
  }
  syncMiniOrbMenuBadges();

  if (els.screenVisionCard) {
    els.screenVisionCard.dataset.enabled = String(enabled);
    els.screenVisionCard.dataset.watch = String(watchActive);
  }
  if (els.drwChkScreenVision) {
    els.drwChkScreenVision.checked = enabled;
  }
  if (els.drwChkScreenWatch) {
    els.drwChkScreenWatch.checked = watchEnabled;
    els.drwChkScreenWatch.disabled = !enabled;
  }
  if (els.drwSelScreenScope) {
    els.drwSelScreenScope.value = scope;
    els.drwSelScreenScope.disabled = !enabled;
  }
  if (els.drwBtnCaptureScreenOnce) {
    els.drwBtnCaptureScreenOnce.disabled = !enabled;
  }
  if (els.screenVisionBadge) {
    if (!enabled) {
      els.screenVisionBadge.textContent = '已关闭 · 拦截看屏';
    } else if (watchRunning) {
      els.screenVisionBadge.textContent = `持续盯屏中 · ${framesSent} 帧`;
    } else if (watchEnabled) {
      els.screenVisionBadge.textContent = '持续盯屏待连接';
    } else {
      els.screenVisionBadge.textContent = '按需看屏就绪';
    }
  }
  if (els.screenVisionFramesMeta) {
    const resumeCount = Number(sessionResumptionState?.reconnect_count || 0);
    const resumeSuffix = resumeCount > 0 ? `已无缝续命 ${resumeCount} 次` : '压缩续命已开';
    els.screenVisionFramesMeta.textContent = `已发 ${framesSent} 帧 · ${resumeSuffix}`;
  }

  const latest = explicitEvent || svState.last_event || null;
  if (els.screenVisionStatusBar && els.screenVisionStatusText) {
    if (!enabled) {
      els.screenVisionStatusBar.dataset.status = 'disabled';
      els.screenVisionStatusText.textContent = latest?.summary
        ? `看屏已关闭 · ${latest.summary}`
        : '总开关已关闭：已拦截 look_at_screen 与持续盯屏';
    } else if (watchRunning) {
      els.screenVisionStatusBar.dataset.status = 'watching';
      els.screenVisionStatusText.textContent = latest?.summary
        ? `持续盯屏中 · ${latest.summary}`
        : `持续盯屏运行中（每 ${svState.watch_interval_s || 0.8}s 变化推帧，静止自动去重）`;
    } else if (latest && latest.summary) {
      els.screenVisionStatusBar.dataset.status = latest.status || 'idle';
      els.screenVisionStatusText.textContent = latest.summary;
    } else {
      els.screenVisionStatusBar.dataset.status = 'idle';
      els.screenVisionStatusText.textContent = '就绪：按需看屏已开启（持续盯屏关闭 · 敏感窗口黑名单生效）';
    }
  }
}

async function applyScreenVisionUpdate(payload) {
  try {
    const res = await fetch('/api/screen_vision', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      const snap = data.screen_vision || null;
      if (snap) syncScreenVisionUi(snap);
      showAlert(data.error || '屏幕视觉操作失败');
      return null;
    }
    const snap = data.screen_vision || data;
    syncScreenVisionUi(snap);
    if (payload?.action === 'capture_once' && data.ok) {
      triggerQuickPeekDeduped(1300);
    }
    return data;
  } catch (err) {
    showAlert(`屏幕视觉请求失败：${err}`);
    return null;
  }
}

els.btnScreenVision?.addEventListener('click', () => {
  const watchOn = Boolean(screenVisionState?.continuous_watch_enabled || screenVisionState?.continuous_watch_running);
  if (watchOn) {
    applyScreenVisionUpdate({ continuous_watch_enabled: false });
    return;
  }
  const enabled = screenVisionState ? Boolean(screenVisionState.screen_vision_enabled) : true;
  const liveConnected = Boolean(screenVisionState?.live_connected ?? geminiLiveState?.connected);
  if (enabled && voiceEngineMode === 'gemini_live' && liveConnected) {
    applyScreenVisionUpdate({ action: 'capture_once' });
    return;
  }
  openDrawer('chat');
  requestAnimationFrame(() => {
    els.screenVisionCard?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  });
});

els.drwChkScreenVision?.addEventListener('change', () => {
  applyScreenVisionUpdate({ screen_vision_enabled: Boolean(els.drwChkScreenVision.checked) });
});

els.drwChkScreenWatch?.addEventListener('change', () => {
  applyScreenVisionUpdate({ continuous_watch_enabled: Boolean(els.drwChkScreenWatch.checked) });
});

els.drwSelScreenScope?.addEventListener('change', () => {
  applyScreenVisionUpdate({ default_scope: els.drwSelScreenScope.value });
});

els.drwBtnCaptureScreenOnce?.addEventListener('click', () => {
  applyScreenVisionUpdate({ action: 'capture_once' });
});

els.drwBtnRefreshTargets?.addEventListener('click', refreshOrcaTargets);
els.drwSelOrcaTarget?.addEventListener('change', () => handleOrcaTargetChange(els.drwSelOrcaTarget.value));
els.whisperBackend?.addEventListener('click', () => openDrawer('chat'));

els.btnConfirmChat.addEventListener('click', () => {
  if (els.btnConfirmChat.hidden || !els.chkAllowChat.checked) return;
  showChatConfirmation(false);
  renderTaskQueue(taskQueue.filter((t) => t.status !== 'pending_confirm'));
  sendWs({ type: 'confirm_chat', generation: currentGeneration });
});
els.btnCancelChat?.addEventListener('click', () => {
  showChatConfirmation(false);
  renderTaskQueue(taskQueue.filter((t) => t.status !== 'pending_confirm'));
  sendWs({ type: 'cancel_chat', generation: currentGeneration });
});
els.btnRecheckBreeze.addEventListener('click', refreshBreezeVoices);

els.btnAlertPresets?.addEventListener('click', () => {
  openDrawer('voice');
});

els.btnRedetectMic.addEventListener('click', () => {
  sendWs({ type: 'check_devices' });
});
els.drwBtnRedetectMic?.addEventListener('click', () => {
  sendWs({ type: 'check_devices' });
});

els.btnDismissAlert.addEventListener('click', hideAlert);

// Motion Intensity Toggle (Strong / Normal, persisted in localStorage)
function syncMotionIntensityBtn() {
  const mode = sphere.getMotionIntensity();
  const isStrong = mode === 'strong';
  els.btnMotionIntensity?.setAttribute('aria-pressed', String(isStrong));
  if (els.motionIntensityLabel) {
    els.motionIntensityLabel.textContent = isStrong ? '幅度:强烈' : '幅度:普通';
  }
  if (els.drwChkMotionStrong) {
    els.drwChkMotionStrong.checked = isStrong;
  }
}
syncMotionIntensityBtn();
els.btnMotionIntensity?.addEventListener('click', () => {
  const next = sphere.getMotionIntensity() === 'strong' ? 'normal' : 'strong';
  sphere.setMotionIntensity(next);
  syncMotionIntensityBtn();
});
els.drwChkMotionStrong?.addEventListener('change', () => {
  sphere.setMotionIntensity(els.drwChkMotionStrong.checked ? 'strong' : 'normal');
  syncMotionIntensityBtn();
});

// Reduced Motion Toggle
function syncReducedMotionBtn() {
  const on = sphere.getReducedMotion();
  document.documentElement.dataset.reducedMotion = String(on);
  els.btnReducedMotion.setAttribute('aria-pressed', String(on));
  if (els.drwChkReducedMotion) {
    els.drwChkReducedMotion.checked = on;
  }
}
syncReducedMotionBtn();
window.matchMedia('(prefers-reduced-motion: reduce)').addEventListener('change', syncReducedMotionBtn);
els.btnReducedMotion.addEventListener('click', () => {
  sphere.setReducedMotion(!sphere.getReducedMotion());
  syncReducedMotionBtn();
});
els.drwChkReducedMotion?.addEventListener('change', () => {
  sphere.setReducedMotion(els.drwChkReducedMotion.checked);
  syncReducedMotionBtn();
});

// Demo visuals are local and may never override a live turn.
function canRunDemo() {
  return demoActive || (ws?.readyState === WebSocket.OPEN && !continuousMode && !isLocalAudioBusy() &&
    ['idle', 'stopped'].includes(currentState));
}

function syncDemoControls() {
  const disabled = !canRunDemo();
  els.btnVortexDemo.disabled = disabled;
  if (els.drwBtnVortexDemo) els.drwBtnVortexDemo.disabled = disabled;
  for (const btn of els.demoStrip.querySelectorAll('[data-demo-state]')) btn.disabled = disabled;
  for (const btn of document.querySelectorAll('[data-drw-demo-state]')) btn.disabled = disabled;
}

function exitDemo() {
  if (demoActive) applyUiState('idle', '默认不开麦，录音与识别仅留本机', { energyReset: true });
}

els.btnDemoToggle.addEventListener('click', () => {
  const open = els.demoStrip.hidden;
  els.demoStrip.hidden = !open;
  els.btnDemoToggle.setAttribute('aria-expanded', String(open));
  if (open) syncDemoControls();
  else exitDemo();
});

const vortexDemoStages = [
  ['transcribing', '', '演示：离线识别阶段，静音旋转', 1100],
  ['waiting', '', '演示：思考阶段，静音旋转', 1400],
  ['waiting', 'buffering', '演示：准备播报阶段，仍然静音', 1300],
  ['speaking', '', '演示：合成信号仅驱动画面，不会出声', 2400],
];

function startVortexDemo() {
  if (!canRunDemo()) return;
  clearTimeout(demoTimer);
  const advance = (index) => {
    const stage = vortexDemoStages[index];
    if (!stage) {
      exitDemo();
      return;
    }
    const [state, phase, detail, duration] = stage;
    if (state === 'speaking') demoStartedSpeakingMs = performance.now();
    applyUiState(state, detail, { phase, isDemo: true, energyReset: state !== 'speaking' });
    demoTimer = setTimeout(() => advance(index + 1), duration);
  };
  advance(0);
}

els.btnVortexDemo.addEventListener('click', startVortexDemo);
els.drwBtnVortexDemo?.addEventListener('click', () => {
  closeDrawer();
  startVortexDemo();
});

function runDemoState(st) {
  if (!canRunDemo()) return;
  clearTimeout(demoTimer);
  const labels = {
    idle: '演示：待机；麦克风保持关闭',
    recording: '演示：合成信号仅驱动画面，未开麦克风',
    transcribing: '演示：识别中，静音旋转',
    waiting: '演示：思考中，静音旋转',
    stopped: '演示：停播，音量归零',
    error: '演示：异常提示',
  };
  applyUiState(st, labels[st], {
    isDemo: true,
    energyReset: true,
    error: st === 'error' ? '演示：模拟麦克风权限未开启提示（真实麦克风未被访问）' : '',
  });
}

for (const btn of els.demoStrip.querySelectorAll('[data-demo-state]')) {
  btn.addEventListener('click', () => runDemoState(btn.dataset.demoState));
}
for (const btn of document.querySelectorAll('[data-drw-demo-state]')) {
  btn.addEventListener('click', () => {
    closeDrawer();
    runDemoState(btn.dataset.drwDemoState);
  });
}

async function triggerQuickAudition() {
  player.unlock();
  exitDemo();
  auditionInFlight = true;
  const res = await fetch('/api/audition', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  if (!res.ok) {
    auditionInFlight = false;
    try {
      const data = await res.json();
      showAlert(data.error || '试听请求被拦截', { showPresetsBtn: data.code === 'voice_invalid', breezeCheck: ['breeze_offline', 'voice_invalid'].includes(data.code) });
    } catch {}
  }
}

els.btnQuickAudition.addEventListener('click', triggerQuickAudition);
els.drwBtnQuickAudition?.addEventListener('click', () => {
  closeDrawer();
  triggerQuickAudition();
});

// ── Collapsible 3-Tab Settings Drawer & Presets CRUD ──
function switchDrawerTab(tabId, animate = true) {
  let activeTab = null;
  document.querySelectorAll('.d-tab').forEach((t) => {
    const active = t.dataset.tab === tabId;
    t.classList.toggle('active', active);
    t.setAttribute('aria-selected', String(active));
    if (active) activeTab = t;
  });
  document.querySelectorAll('.d-pane').forEach((p) => {
    const active = p.dataset.pane === tabId;
    p.classList.toggle('active', active);
    p.hidden = !active;
  });
  if (els.drawerTabs && activeTab && !els.drawer.hidden) {
    syncLiquidSlider(els.drawerTabs, activeTab, animate);
  }
  if (tabId === 'voice' && !els.drawer.hidden) {
    requestAnimationFrame(() => {
      if (els.voiceEngineSeg) {
        const activeEngine = els.voiceEngineSeg.querySelector('.voice-engine-btn.active');
        if (activeEngine) syncLiquidSlider(els.voiceEngineSeg, activeEngine, false);
      }
      if (els.liveVoiceOutputSeg && els.drwGeminiLivePanel && !els.drwGeminiLivePanel.hidden) {
        const activeLiveOut = els.liveVoiceOutputSeg.querySelector('.live-voice-output-btn.active');
        if (activeLiveOut) syncLiquidSlider(els.liveVoiceOutputSeg, activeLiveOut, false);
      }
      if (els.ttsModeSeg) {
        const activeTts = els.ttsModeSeg.querySelector('.tts-mode-btn.active');
        if (activeTts) syncLiquidSlider(els.ttsModeSeg, activeTts, false);
      }
    });
  }
  if (tabId === 'diag' && els.themeModeSeg && !els.drawer.hidden) {
    requestAnimationFrame(() => {
      const activeTheme = els.themeModeSeg.querySelector('.theme-mode-btn.active');
      if (activeTheme) syncLiquidSlider(els.themeModeSeg, activeTheme, false);
    });
  }
}

document.querySelectorAll('.d-tab').forEach((tab) => {
  tab.addEventListener('click', () => switchDrawerTab(tab.dataset.tab, true));
});

function setBackgroundInert(inert) {
  const targets = [
    document.getElementById('win-titlebar'),
    els.taskPill,
    els.railLeft,
    els.railRight,
    document.getElementById('main-stage'),
    document.querySelector('.controls'),
    els.compatHooks,
  ];
  for (const node of targets) {
    if (!node) continue;
    if (inert) {
      node.setAttribute('aria-hidden', 'true');
      node.inert = true;
    } else {
      if (node !== els.compatHooks) node.removeAttribute('aria-hidden');
      node.inert = false;
    }
  }
}

function openDrawer(tabId = 'voice') {
  drawerOpenerEl = document.activeElement instanceof HTMLElement ? document.activeElement : els.btnPresets;
  els.drawerBackdrop.hidden = false;
  els.drawer.hidden = false;
  switchDrawerTab(tabId, false);
  els.drawerBackdrop.classList.add('is-open', 'show');
  els.drawer.classList.add('is-open', 'open');
  setBackgroundInert(true);
  els.btnPresets.setAttribute('aria-expanded', 'true');
  refreshBreezeVoices();
  els.btnCloseDrawer.focus({ preventScroll: true });
}

function closeDrawer() {
  els.drawerBackdrop.classList.remove('is-open', 'show');
  els.drawer.classList.remove('is-open', 'open');
  els.drawerBackdrop.hidden = true;
  els.drawer.hidden = true;
  setBackgroundInert(false);
  els.btnPresets.setAttribute('aria-expanded', 'false');
  const target = (drawerOpenerEl && drawerOpenerEl.isConnected) ? drawerOpenerEl : els.btnPresets;
  drawerOpenerEl = null;
  target.focus();
}

els.btnPresets.addEventListener('click', () => (els.drawer.hidden ? openDrawer('voice') : closeDrawer()));
els.btnWhisperSettings?.addEventListener('click', () => openDrawer('chat'));
els.btnCloseDrawer.addEventListener('click', closeDrawer);
els.drawerBackdrop.addEventListener('click', closeDrawer);

function syncTtsModeUi(modeObj) {
  if (!modeObj || typeof modeObj !== 'object') return;
  ttsGenerationMode = { ...ttsGenerationMode, ...modeObj };
  const mode = ttsGenerationMode.mode || 'fast';
  const cfg = Number(ttsGenerationMode.cfg_scale ?? 1.0);
  const label = ttsGenerationMode.label || (mode === 'fast' ? '流畅极速 (1.0)' : (mode === 'expressive' ? '强表现力 (2.0)' : `自定义 (${cfg})`));
  if (els.ttsModeBadge) {
    els.ttsModeBadge.textContent = label;
  }
  if (els.btnTtsModeFast) {
    const isFast = mode === 'fast';
    els.btnTtsModeFast.classList.toggle('active', isFast);
    els.btnTtsModeFast.setAttribute('aria-pressed', isFast ? 'true' : 'false');
  }
  if (els.btnTtsModeExpressive) {
    const isExp = mode === 'expressive';
    els.btnTtsModeExpressive.classList.toggle('active', isExp);
    els.btnTtsModeExpressive.setAttribute('aria-pressed', isExp ? 'true' : 'false');
  }
  if (els.ttsModeSeg && !els.drawer.hidden) {
    const activeBtn = mode === 'expressive' ? els.btnTtsModeExpressive : els.btnTtsModeFast;
    if (activeBtn) syncLiquidSlider(els.ttsModeSeg, activeBtn, true);
  }
  renderTitlebarMeta();
}

async function handleTtsModeChange(nextMode) {
  if (els.btnTtsModeFast) els.btnTtsModeFast.disabled = true;
  if (els.btnTtsModeExpressive) els.btnTtsModeExpressive.disabled = true;
  try {
    const res = await fetch('/api/tts_mode', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode: nextMode }),
    });
    const data = await res.json();
    if (!res.ok) {
      showAlert(data.error || '切换语音生成模式失败');
      return;
    }
    if (data.tts_generation_mode) syncTtsModeUi(data.tts_generation_mode);
    if (data.presets) renderPresets(data.presets);
  } catch (err) {
    showAlert(`切换语音生成模式失败：${err?.message || err}`);
  } finally {
    if (els.btnTtsModeFast) els.btnTtsModeFast.disabled = false;
    if (els.btnTtsModeExpressive) els.btnTtsModeExpressive.disabled = false;
  }
}

els.btnTtsModeFast?.addEventListener('click', () => handleTtsModeChange('fast'));
els.btnTtsModeExpressive?.addEventListener('click', () => handleTtsModeChange('expressive'));

function renderPresets(snapshot) {
  presetsSnapshot = snapshot;
  const active = snapshot.presets.find((p) => p.id === snapshot.active_id) || snapshot.presets[0];
  if (active) {
    const cfg = Number(active.cfg_scale ?? 1.0);
    const derivedMode = cfg <= 1.25 ? 'fast' : (Math.abs(cfg - 2.0) <= 0.25 ? 'expressive' : 'custom');
    syncTtsModeUi({
      mode: derivedMode,
      label: derivedMode === 'fast' ? '流畅极速 (1.0)' : (derivedMode === 'expressive' ? '强表现力 (2.0)' : `自定义 (${cfg})`),
      cfg_scale: cfg,
      voice_id: active.voice_id || '',
      active_preset_id: active.id || '',
    });
  }

  els.presetList.replaceChildren();
  for (const p of snapshot.presets) {
    const li = document.createElement('li');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'preset-item' + (p.id === snapshot.active_id ? ' active' : '');
    btn.dataset.presetId = p.id;
    btn.innerHTML = '<span class="preset-item-name"></span><span class="preset-item-meta"></span>';
    btn.querySelector('.preset-item-name').textContent = p.name;
    btn.querySelector('.preset-item-meta').textContent = p.voice_id || '⚠ 未绑定音色';
    btn.addEventListener('click', async () => {
      fillPresetForm(p);
      await fetch(`/api/presets/${encodeURIComponent(p.id)}/activate`, { method: 'POST' });
    });
    li.appendChild(btn);
    els.presetList.appendChild(li);
  }

  if (editingPresetId === null && active) {
    fillPresetForm(active);
  } else if (editingPresetId) {
    const found = snapshot.presets.find((p) => p.id === editingPresetId);
    if (found) fillPresetForm(found);
    else if (active) fillPresetForm(active);
  }
  updateVoiceStatusUi();
  if (active && geminiLiveState && typeof geminiLiveState === 'object') {
    geminiLiveState = {
      ...geminiLiveState,
      active_breeze_voice_id: active.voice_id || '',
      active_breeze_preset_name: active.name || '',
    };
  }
  renderLiveBreezeVoiceSelect(active?.voice_id || '');
  if (voiceEngineMode === 'gemini_live' || geminiLiveState) {
    syncVoiceEngineUi(voiceEngineMode, geminiLiveState, { animate: false });
  }
}

function syncVoiceIdSelect(voiceId) {
  const target = (voiceId || '').trim();
  desiredVoiceId = target;
  if (target && !Array.from(els.fVoiceId.options).some((opt) => opt.value === target)) {
    const preserved = document.createElement('option');
    preserved.value = target;
    preserved.dataset.preserved = 'true';
    preserved.textContent = `${target}（预设已保存）`;
    els.fVoiceId.appendChild(preserved);
  }
  els.fVoiceId.value = target;
  updateVoiceStatusUi();
  if (voiceEngineMode === 'gemini_live' || geminiLiveState) {
    syncVoiceEngineUi(voiceEngineMode, geminiLiveState, { animate: false });
  }
}

els.fVoiceId.addEventListener('change', () => {
  desiredVoiceId = els.fVoiceId.value.trim();
  updateVoiceStatusUi();
  if (voiceEngineMode === 'gemini_live' || geminiLiveState) {
    syncVoiceEngineUi(voiceEngineMode, geminiLiveState, { animate: false });
  }
});

function fillPresetForm(p) {
  editingPresetId = p ? p.id : null;
  els.fName.value = p?.name || '';
  els.fInstruction.value = p?.instruction || 'Speak clearly and naturally at a steady pace.';
  syncVoiceIdSelect(p?.voice_id || '');
  els.fCfg.value = p?.cfg_scale ?? 1.0;
  els.fSeed.value = p?.seed ?? 42;
  els.fTemp.value = p?.temperature ?? 0;
  els.fTopk.value = p?.top_k ?? 0;
  els.fTopp.value = p?.top_p ?? 0;
  els.fRep.value = p?.repetition_penalty ?? 0;
  els.fSplit.value = p?.split_chars ?? 600;
  els.fMaxtok.value = p?.max_new_tokens ?? 0;
  els.fSample.value = p?.sample_text || '你好，这是 parasite 的实时音色试听。';
  els.btnDeletePreset.disabled = !editingPresetId || presetsSnapshot.presets.length <= 1;
}

function readPresetForm() {
  return {
    name: els.fName.value.trim(),
    instruction: els.fInstruction.value.trim(),
    voice_id: els.fVoiceId.value.trim(),
    cfg_scale: Number(els.fCfg.value || 1.0),
    seed: Number(els.fSeed.value || 42),
    temperature: Number(els.fTemp.value || 0),
    top_k: Number(els.fTopk.value || 0),
    top_p: Number(els.fTopp.value || 0),
    repetition_penalty: Number(els.fRep.value || 0),
    split_chars: Number(els.fSplit.value || 600),
    max_new_tokens: Number(els.fMaxtok.value || 0),
    sample_text: els.fSample.value.trim(),
  };
}

function setFormMsg(text, isError = false) {
  els.presetFormMsg.textContent = text;
  els.presetFormMsg.classList.toggle('err', isError);
}

async function refreshBreezeVoices() {
  if (voicesLoading) return;
  voicesLoading = true;
  els.btnRecheckBreeze.disabled = true;
  if (els.btnRefreshVoices) {
    els.btnRefreshVoices.disabled = true;
    els.btnRefreshVoices.textContent = '刷新中…';
  }
  if (els.btnRetryVoices) {
    els.btnRetryVoices.disabled = true;
  }

  const currentPreset = presetsSnapshot.presets.find((p) => p.id === (editingPresetId || presetsSnapshot.active_id));
  const targetVoiceId = desiredVoiceId !== null
    ? desiredVoiceId
    : (currentPreset?.voice_id || '').trim();

  const applyFailedState = (errMsg) => {
    voicesFetchError = `Breeze 音色库暂无法校验：${errMsg}。已保留当前预设音色，绝不静默换声。`;
    voicesLoadedOnce = false;
    breezeVoices = [];
    els.fVoiceId.replaceChildren();
    const defOpt = document.createElement('option');
    defOpt.value = '';
    defOpt.textContent = '（Breeze 音色库刷新失败 · 请检查服务后重试）';
    els.fVoiceId.appendChild(defOpt);
    if (targetVoiceId) {
      const preserved = document.createElement('option');
      preserved.value = targetVoiceId;
      preserved.dataset.preserved = 'true';
      preserved.textContent = `${targetVoiceId}（预设已保存 · 暂无法校验）`;
      els.fVoiceId.appendChild(preserved);
      els.fVoiceId.value = targetVoiceId;
      desiredVoiceId = targetVoiceId;
    } else {
      els.fVoiceId.value = '';
      if (desiredVoiceId === null) desiredVoiceId = '';
    }
    updateVoiceStatusUi();
    renderLiveBreezeVoiceSelect();
    if (backendVersion >= 5 && (activeAlertType !== 'other' || els.inlineAlert.hidden)) {
      showAlert(voicesFetchError, { breezeCheck: true });
    }
  };

  try {
    const res = await fetch('/api/breeze/voices', { cache: 'no-store' });
    if (!res.ok) {
      applyFailedState(`HTTP ${res.status}`);
      return;
    }
    const data = await res.json();
    if (data.health) updateBreezeHealth(data.health);
    if (data.active_voice_check) activeVoiceCheck = data.active_voice_check;

    if (!data.ok) {
      applyFailedState(data.error || '无法连接本地 Breeze 服务');
      return;
    }

    voicesFetchError = '';
    voicesLoadedOnce = true;
    const rawList = Array.isArray(data.voices) ? data.voices : [];
    const cleanedList = [];
    const seen = new Set();
    for (const item of rawList) {
      const safe = sanitizeSafeSavedVoice(item);
      if (!safe || seen.has(safe.voice_id)) continue;
      seen.add(safe.voice_id);
      cleanedList.push(safe);
    }
    breezeVoices = cleanedList;

    els.fVoiceId.replaceChildren();
    const defOpt = document.createElement('option');
    defOpt.value = '';
    defOpt.textContent = breezeVoices.length
      ? '（请选择 Breeze 已保存持久音色 · 留空将拦截播报）'
      : '（当前 Breeze 音色库无已保存持久音色 · 将拦截播报，绝不静默换声）';
    els.fVoiceId.appendChild(defOpt);
    for (const v of breezeVoices) {
      const opt = document.createElement('option');
      opt.value = v.voice_id;
      opt.textContent = v.label;
      els.fVoiceId.appendChild(opt);
    }
    if (targetVoiceId) {
      if (breezeVoices.some((v) => v.voice_id === targetVoiceId)) {
        els.fVoiceId.value = targetVoiceId;
      } else {
        const preserved = document.createElement('option');
        preserved.value = targetVoiceId;
        preserved.dataset.preserved = 'true';
        preserved.textContent = `${targetVoiceId}（已失效 · 未在当前 Breeze 音色库中）`;
        els.fVoiceId.appendChild(preserved);
        els.fVoiceId.value = targetVoiceId;
      }
      desiredVoiceId = targetVoiceId;
    } else {
      els.fVoiceId.value = '';
      if (desiredVoiceId === null) desiredVoiceId = '';
    }
    updateVoiceStatusUi();
    renderLiveBreezeVoiceSelect();
    if (activeVoiceCheck && !activeVoiceCheck.valid && (activeAlertType !== 'other' || els.inlineAlert.hidden)) {
      showAlert(activeVoiceCheck.message || '当前音色未通过校验。', { showPresetsBtn: true, breezeCheck: true });
    } else if (activeVoiceCheck?.valid && activeAlertType === 'breeze-check') {
      hideAlert();
    }
  } catch (err) {
    applyFailedState(err?.message || '网络连接中断');
  } finally {
    voicesLoading = false;
    if (els.btnRefreshVoices) {
      els.btnRefreshVoices.disabled = false;
      els.btnRefreshVoices.textContent = '刷新音色库';
    }
    if (els.btnRetryVoices) {
      els.btnRetryVoices.disabled = false;
    }
  }
}

els.btnRefreshVoices.addEventListener('click', refreshBreezeVoices);
els.btnRetryVoices?.addEventListener('click', refreshBreezeVoices);

els.btnNewPreset.addEventListener('click', () => {
  if (els.drwVoiceAdvDetails) els.drwVoiceAdvDetails.open = true;
  editingPresetId = null;
  fillPresetForm({
    id: null,
    name: '',
    instruction: 'Speak clearly and naturally at a steady pace.',
    voice_id: breezeVoices[0]?.id || '',
    cfg_scale: 1.0,
    seed: 42,
    temperature: 0,
    top_k: 0,
    top_p: 0,
    repetition_penalty: 0,
    split_chars: 600,
    max_new_tokens: 0,
    sample_text: '你好，这是新建的本地 Breeze 音色预设试听。',
  });
  els.btnDeletePreset.disabled = true;
  setFormMsg('正在新建预设，请确认上方固定参考音色后点击「保存预设」');
  els.fName.focus();
});

els.presetForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  const payload = readPresetForm();
  if (!payload.name) {
    setFormMsg('请输入预设名称', true);
    els.fName.focus();
    return;
  }
  const url = editingPresetId
    ? `/api/presets/${encodeURIComponent(editingPresetId)}`
    : '/api/presets';
  const method = editingPresetId ? 'PUT' : 'POST';
  const res = await fetch(url, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const data = await res.json();
  if (!res.ok) {
    setFormMsg(data.error || '保存失败', true);
    return;
  }
  editingPresetId = data.preset?.id || editingPresetId;
  renderPresets(data);
  setFormMsg(`已保存预设「${payload.name}」`);
});

els.btnDeletePreset.addEventListener('click', async () => {
  if (!editingPresetId) return;
  const res = await fetch(`/api/presets/${encodeURIComponent(editingPresetId)}`, { method: 'DELETE' });
  const data = await res.json();
  if (!res.ok) {
    setFormMsg(data.error || '删除失败', true);
    return;
  }
  editingPresetId = null;
  renderPresets(data);
  setFormMsg('已删除预设');
});

els.btnAudition.addEventListener('click', async () => {
  player.unlock();
  exitDemo();
  auditionInFlight = true;
  const payload = readPresetForm();
  payload.name = payload.name || '临时试听';
  setFormMsg('已发送试听请求到本地 Breeze…（可按 Esc 立即打断）');
  const res = await fetch('/api/audition', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ preset: payload, text: payload.sample_text }),
  });
  const data = await res.json();
  if (!res.ok) {
    auditionInFlight = false;
    setFormMsg(data.error || '试听请求失败', true);
    if (data.code === 'voice_invalid' || data.code === 'breeze_offline') {
      showAlert(data.error, { showPresetsBtn: true });
    }
  }
});

// Clean local audio stop on page unload
window.addEventListener('beforeunload', () => {
  try {
    player.stop(currentGeneration + 1);
  } catch {}
});

// Read-only diagnostics hook for automated verification scripts
window.__ORCA_VOICE_DEBUG__ = {
  getSnapshot: () => ({
    state: currentState,
    phase: currentPhase,
    backendVersion,
    asrWarmedUp,
    asrWarmupMs,
    generation: currentGeneration,
    demoActive,
    auditionInFlight,
    awaitingFirstPlayback: Boolean(pendingPlayback),
    heldBy,
    lastCaptureSource,
    globalHotkeyActive: isNativeGlobalF8Active(),
    trayActive: Boolean(window.__ORCA_WINDOW_SHELL__?.trayActive),
    dedupedLocalF8Events,
    drawerOpen: !els.drawer.hidden,
    selectedVoiceId: els.fVoiceId.value,
    liveBreezeSelectedVoiceId: els.drwSelLiveBreezeVoice ? els.drwSelLiveBreezeVoice.value : '',
    liveBreezeVoiceRowVisible: Boolean(els.drwLiveBreezeVoiceRow && !els.drwLiveBreezeVoiceRow.hidden),
    desiredVoiceId,
    activeVoiceCheck,
    voicesLoadedOnce,
    voicesFetchError,
    breezeVoiceIds: breezeVoices.map((v) => v.voice_id),
    voiceLibErrorVisible: els.voiceLibraryError ? !els.voiceLibraryError.hidden : false,
    voiceLibErrorText: els.voiceLibraryErrorText ? els.voiceLibraryErrorText.textContent : '',
    voiceLibItemCount: els.voiceLibraryList ? els.voiceLibraryList.querySelectorAll('.voice-lib-item').length : 0,
    voiceStatusText: els.voiceIdStatus ? els.voiceIdStatus.textContent : '',
    activePresetPillText: els.activePresetPill ? els.activePresetPill.textContent : '',
    sentWsSeq,
    sentWsCommands: sentWsCommands.slice(-20),
    droppedStaleStateEvents,
    lastStateTransitionMs: Number(lastStateTransitionMs.toFixed(2)),
    lastAudioCallbackMs: Number(lastAudioCallbackMs.toFixed(2)),
    firstVisualResponseMs: Number(firstVisualResponseMs.toFixed(2)),
    sphere: sphere.getDebugMetrics(),
    player: player.getStats(),
    statusDetail: els.statusDetail.textContent,
    stateLabel: els.stateLabel.textContent,
    turnTranscript: els.turnTranscript.textContent,
    turnResult: els.turnResult.textContent,
    route: lastRoute,
    reasonCode: lastReasonCode,
    alertVisible: !els.inlineAlert.hidden,
    alertText: els.alertText.textContent,
    allowChat: els.chkAllowChat.checked,
    chatBackend,
    chatBackendsSupported,
    chatBackendConfig,
    dualBrain: dualBrainState,
    decisionRouter: dualBrainState?.decision_router || null,
    dualBrainBgEventsCount,
    voiceEngineMode,
    geminiLive: geminiLiveState,
    liveVoiceOutputMode,
    liveInterruptedCount,
    liveBreezeDegradedCount,
    userHabits: userHabitsState,
    desktopControl: desktopControlState,
    desktopActionEventsCount,
    lastDesktopActionEvent,
    windowDisambiguationVisible: Boolean(els.windowDisambigCard && !els.windowDisambigCard.hidden),
    pendingWindowDisambiguation,
    screenVision: screenVisionState,
    screenVisionEventsCount,
    lastScreenVisionEvent,
    glasses: sphere.getGlassesState?.() || null,
    sessionResumption: sessionResumptionState,
    orcaTarget,
    orcaTargets,
    orcaCommandMode,
    orcaTargetsDiscoveryOk,
    orcaTargetsError,
    whisperBackendText: els.whisperBackend ? els.whisperBackend.textContent : '',
    confirmVisible: !els.btnConfirmChat.hidden,
    confirmHighRisk: pendingConfirmHighRisk,
    confirmText: els.btnConfirmChat ? els.btnConfirmChat.textContent : '',
    continuousMode,
    continuousState,
    continuousBargeInStage,
    continuousConfig,
    smartTurn: smartTurnState,
    hotwords: hotwordsState,
    audioPurifier: audioPurifierState,
    audioPurifierEventsCount,
    lastAudioPurifierEvent,
    lastTurnLatency,
    latencyProfiler: latencyProfilerState,
    pauseToleranceSec: Number(continuousConfig?.pause_tolerance_s ?? ((continuousConfig?.silence_ms || 1500) / 1000)),
    windowHandoff: windowHandoffState,
    doNotDisturb,
    lastDeliverableNotice,
    miniOrbBubbleVisible,
    miniOrbBubbleText,
    miniOrbMenuOpen: Boolean(els.miniOrbMenu && !els.miniOrbMenu.hidden),
    orbDock: window.__ORCA_LAYOUT_SHELL__?.getOrbDockState?.() || null,
    bgTaskActive: Boolean(sphere.getDebugMetrics?.().bgTaskActive),
    lastWindowHandoffEvent,
    thinkingFiller: thinkingFillerState,
    fillerEventsCount,
    lastFillerPhrase,
    lastFillerIntent,
    ttsGenerationMode,
    progressCompanion: progressCompanionConfig,
    taskProgress: taskProgressState,
    milestoneEventsCount,
    lastMilestonePhrase,
    bargeInCount,
    lastBargeInStage,
    abortedStreamCount,
    motionIntensity: sphere.getMotionIntensity(),
    orbMode: sphere.getOrbMode(),
    themePreference,
    resolvedTheme,
    layout: document.documentElement.dataset.layout || 'compact',
    hostResizeCalls: window.__ORCA_LAYOUT_SHELL__?.getHostResizeCalls?.() || [],
    taskQueue: taskQueue.slice(),
    sessionLogCount: sessionLog.length,
    orcaAutomations,
  }),
  setOrbMode: (mode) => {
    sphere.setOrbMode(mode);
    syncOrbModeUi(mode, true);
  },
  setTheme: (mode) => applyThemePreference(mode, { persist: true, animate: true }),
  cycleTheme: () => cycleThemePreference(),
  setMotionIntensity: (mode) => {
    sphere.setMotionIntensity(mode);
    syncMotionIntensityBtn();
  },
  setLayout: (mode, opts = {}) => window.__ORCA_LAYOUT_SHELL__?.setLayout?.(mode, opts),
  setGlassesState: (mode) => sphere.setGlassesState?.(mode),
  triggerQuickPeek: (durationMs) => sphere.triggerQuickPeek?.(durationMs),
  getGlassesState: () => sphere.getGlassesState?.() || null,
  setBgTaskActive: (active) => {
    sphere.setBgTaskActive?.(Boolean(active));
    notifyHostOrbActivity();
  },
  setDesktopActActive: (active) => {
    sphere.setDesktopActActive?.(Boolean(active));
    notifyHostOrbActivity();
  },
  showMiniOrbBubble,
  hideMiniOrbBubble,
  triggerStop,
  triggerInterruptMicroReaction,
};

connectWs();

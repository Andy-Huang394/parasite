/**
 * Frameless window titlebar & Tri-Form-Factor Layout controller for parasite (v26).
 *
 * - Frameless Win32 drag/dblclick/minimize/maximize/close activates when hosted inside
 *   frameless_host.py (window.__ORCA_WINDOW_SHELL__).
 * - Tri-form-factor seamless switch:
 *     Mini Orb ('mini_orb', 104x104 compact transparent overlay / 62px round-face orb,
 *               full-screen free orb-body drag, edge-dock auto half-hide & instant wake,
 *               adaptive inward bubble/menu expansion)
 *     <-> Compact Float ('compact', 460x720)
 *     <-> Wide 3-Column Console ('wide', 1180x720)
 */

const WIDE_THRESHOLD_PX = 780;
const MINI_ORB_DIMS = { width: 104, height: 104, diameter: 62 };
const MINI_ORB_EXPANDED_DIMS = {
  top: { width: 268, height: 276 },
  bottom: { width: 268, height: 276 },
  left: { width: 312, height: 184 },
  right: { width: 312, height: 184 },
};
const COMPACT_DIMS = { width: 460, height: 720 };
const WIDE_DIMS = { width: 1180, height: 720 };

const shell = window.__ORCA_WINDOW_SHELL__;
const root = document.documentElement;

const btnLayout = document.getElementById('btn-layout-mode');
const btnMiniOrb = document.getElementById('btn-mini-orb');
const layoutLabel = document.getElementById('layout-toggle-label');
const layoutIcon = document.getElementById('layout-toggle-icon');

let currentLayout = window.innerWidth > WIDE_THRESHOLD_PX ? 'wide' : 'compact';
let lastLargeLayout = 'wide';
let lastInnerWidth = window.innerWidth;
const hostResizeCalls = [];
let orbJustDragged = false;
const orbDockState = {
  dockEdge: '',
  peeked: false,
  bubbleDir: 'top',
  vAlign: 'center',
  expanded: false,
  diameterDip: MINI_ORB_DIMS.diameter,
};

function applyOrbDockAttrs(patch = {}) {
  if (typeof patch.dockEdge === 'string') {
    const e = patch.dockEdge.trim().toLowerCase();
    orbDockState.dockEdge = (e === 'left' || e === 'right' || e === 'top' || e === 'bottom') ? e : '';
  }
  if (typeof patch.peeked === 'boolean') orbDockState.peeked = patch.peeked;
  if (typeof patch.bubbleDir === 'string') {
    const d = patch.bubbleDir.trim().toLowerCase();
    if (d === 'top' || d === 'bottom' || d === 'left' || d === 'right') orbDockState.bubbleDir = d;
  }
  if (typeof patch.vAlign === 'string') {
    const v = patch.vAlign.trim().toLowerCase();
    if (v === 'start' || v === 'center' || v === 'end') orbDockState.vAlign = v;
  }
  if (typeof patch.expanded === 'boolean') orbDockState.expanded = patch.expanded;
  if (typeof patch.diameterDip === 'number' && patch.diameterDip > 0) {
    orbDockState.diameterDip = Math.round(patch.diameterDip);
  }
  root.dataset.orbDock = orbDockState.dockEdge || 'none';
  root.dataset.orbPeeked = orbDockState.peeked ? 'true' : 'false';
  root.dataset.bubbleDir = orbDockState.bubbleDir;
  root.dataset.orbValign = orbDockState.vAlign;
  root.dataset.orbExpanded = orbDockState.expanded ? 'true' : 'false';
  return { ...orbDockState };
}

applyOrbDockAttrs();

function normalizeLayoutMode(mode) {
  const m = String(mode || '').trim().toLowerCase();
  if (m === 'mini_orb' || m === 'orb' || m === 'mini') return 'mini_orb';
  if (m === 'wide') return 'wide';
  return 'compact';
}

function renderLayoutButton(mode) {
  const normalized = normalizeLayoutMode(mode);
  const isWide = normalized === 'wide';
  const isMiniOrb = normalized === 'mini_orb';
  root.dataset.layout = normalized;
  if (btnMiniOrb) {
    btnMiniOrb.setAttribute('aria-pressed', String(isMiniOrb));
  }
  if (btnLayout) {
    btnLayout.setAttribute('aria-pressed', String(isWide));
    btnLayout.title = isWide
      ? '收起为小浮窗模式 (460×720)'
      : '展开三栏指挥台 (1180×720)';
  }
  if (layoutLabel) {
    layoutLabel.textContent = isWide ? '收起浮窗' : '展开指挥台';
  }
  if (layoutIcon) {
    layoutIcon.innerHTML = isWide
      ? '<rect x="4.5" y="2" width="7" height="12" rx="2"/><path d="M2 5.5v5M14 5.5v5"/>'
      : '<rect x="2" y="2.5" width="12" height="11" rx="2.2"/><path d="M5.5 2.5v11M10.5 2.5v11"/>';
  }
}

function applyLayoutMode(mode, { requestHostResize = false, source = 'auto' } = {}) {
  const normalized = normalizeLayoutMode(mode);
  if (normalized === 'wide' || normalized === 'compact') {
    lastLargeLayout = normalized;
  }
  currentLayout = normalized;
  renderLayoutButton(normalized);

  if (requestHostResize) {
    const dims = normalized === 'mini_orb'
      ? MINI_ORB_DIMS
      : (normalized === 'wide' ? WIDE_DIMS : COMPACT_DIMS);
    const callRec = {
      mode: normalized,
      ...dims,
      frameless: Boolean(shell && shell.frameless),
      source,
      ts: Date.now(),
    };
    hostResizeCalls.push(callRec);
    if (hostResizeCalls.length > 30) hostResizeCalls.shift();

    if (shell && shell.frameless) {
      if (typeof shell.setLayoutMode === 'function') {
        shell.setLayoutMode(normalized, dims);
      } else if (typeof shell.post === 'function') {
        shell.post('set_layout_mode', { mode: normalized, ...dims });
      }
    }
  }

  window.dispatchEvent(new CustomEvent('orca:layout-changed', {
    detail: { layout: normalized, source },
  }));
}

renderLayoutButton(currentLayout);

btnLayout?.addEventListener('click', () => {
  const next = currentLayout === 'wide' ? 'compact' : 'wide';
  applyLayoutMode(next, { requestHostResize: true, source: 'button' });
});

btnMiniOrb?.addEventListener('click', () => {
  applyLayoutMode('mini_orb', { requestHostResize: true, source: 'button_mini_orb' });
});

// Mini Orb interactions: full-screen free orb-body drag + edge-dock hover wake + double-click restore
const orbWrap = document.getElementById('orb-wrap');
if (orbWrap) {
  let orbDrag = null;

  orbWrap.addEventListener('pointerenter', () => {
    if (currentLayout !== 'mini_orb') return;
    if (shell && shell.frameless) {
      if (typeof shell.setOrbHover === 'function') shell.setOrbHover(true);
      else shell.post?.('orb_hover', { hovered: true });
    }
  });

  orbWrap.addEventListener('pointerleave', () => {
    if (currentLayout !== 'mini_orb') return;
    if (shell && shell.frameless) {
      if (typeof shell.setOrbHover === 'function') shell.setOrbHover(false);
      else shell.post?.('orb_hover', { hovered: false });
    }
  });

  const endOrbDrag = (e) => {
    if (!orbDrag) return;
    const wasMoved = orbDrag.moved;
    const pid = orbDrag.pointerId;
    orbDrag = null;
    try {
      if (pid != null && orbWrap.hasPointerCapture?.(pid)) {
        orbWrap.releasePointerCapture(pid);
      }
    } catch {}
    if (wasMoved) {
      orbJustDragged = true;
      setTimeout(() => { orbJustDragged = false; }, 160);
      if (shell && shell.frameless) {
        if (typeof shell.orbDragEnd === 'function') shell.orbDragEnd();
        else shell.post?.('orb_drag_end');
      }
    }
  };

  orbWrap.addEventListener('pointerdown', (e) => {
    if (currentLayout !== 'mini_orb') return;
    if (e.button !== 0) return;
    if (e.detail >= 2) {
      orbDrag = null;
      return;
    }
    orbDrag = {
      pointerId: e.pointerId,
      startX: e.screenX,
      startY: e.screenY,
      lastX: e.screenX,
      lastY: e.screenY,
      moved: false,
    };
    try {
      orbWrap.setPointerCapture?.(e.pointerId);
    } catch {}
  });

  orbWrap.addEventListener('pointermove', (e) => {
    if (!orbDrag || currentLayout !== 'mini_orb') return;
    if ((e.buttons & 1) === 0) {
      endOrbDrag(e);
      return;
    }
    const totalDist = Math.hypot(e.screenX - orbDrag.startX, e.screenY - orbDrag.startY);
    if (!orbDrag.moved && totalDist < 3) return;
    if (!orbDrag.moved) {
      orbDrag.moved = true;
      if (shell && shell.frameless) {
        if (typeof shell.orbDragStart === 'function') shell.orbDragStart();
        else shell.post?.('orb_drag_start');
      }
    }
    const dx = e.screenX - orbDrag.lastX;
    const dy = e.screenY - orbDrag.lastY;
    if (dx !== 0 || dy !== 0) {
      orbDrag.lastX = e.screenX;
      orbDrag.lastY = e.screenY;
      if (shell && shell.frameless) {
        if (typeof shell.orbDragMove === 'function') shell.orbDragMove(dx, dy);
        else if (typeof shell.moveOrbBy === 'function') shell.moveOrbBy(dx, dy);
        else shell.post?.('orb_drag_move', { dx: Math.round(dx), dy: Math.round(dy) });
      }
    }
  });

  orbWrap.addEventListener('pointerup', endOrbDrag);
  orbWrap.addEventListener('pointercancel', endOrbDrag);

  orbWrap.addEventListener('dblclick', (e) => {
    if (currentLayout !== 'mini_orb') return;
    if (e.button !== 0) return;
    orbDrag = null;
    e.preventDefault();
    const restoreTarget = (lastLargeLayout === 'compact' || lastLargeLayout === 'wide') ? lastLargeLayout : 'wide';
    applyLayoutMode(restoreTarget, { requestHostResize: true, source: 'orb_dblclick' });
  });
}

window.addEventListener('resize', () => {
  const w = window.innerWidth;
  if (Math.abs(w - lastInnerWidth) < 2) return;
  lastInnerWidth = w;
  if (currentLayout === 'mini_orb') return;
  const autoMode = w > WIDE_THRESHOLD_PX ? 'wide' : 'compact';
  if (autoMode !== currentLayout) {
    applyLayoutMode(autoMode, { requestHostResize: false, source: 'resize' });
  }
});

window.__ORCA_LAYOUT_SHELL__ = {
  getLayout: () => currentLayout,
  getLastLargeLayout: () => lastLargeLayout,
  setLayout: (mode, opts = {}) => applyLayoutMode(mode, { requestHostResize: true, source: 'api', ...opts }),
  enterMiniOrb: (opts = {}) => applyLayoutMode('mini_orb', { requestHostResize: true, source: 'api_mini_orb', ...opts }),
  restoreCompact: (opts = {}) => applyLayoutMode('compact', { requestHostResize: true, source: 'api_compact', ...opts }),
  restoreLastLarge: (opts = {}) => applyLayoutMode(
    (lastLargeLayout === 'compact' || lastLargeLayout === 'wide') ? lastLargeLayout : 'wide',
    { requestHostResize: true, source: 'api_restore_last', ...opts },
  ),
  expandWide: (opts = {}) => applyLayoutMode('wide', { requestHostResize: true, source: 'api_wide', ...opts }),
  getOrbDockState: () => ({ ...orbDockState }),
  setOrbDockState: (patch = {}) => applyOrbDockAttrs(patch),
  wasOrbJustDragged: () => orbJustDragged,
  getHostResizeCalls: () => hostResizeCalls.slice(),
  wideThresholdPx: WIDE_THRESHOLD_PX,
  miniOrbDims: { ...MINI_ORB_DIMS },
  miniOrbExpandedDims: { ...MINI_ORB_EXPANDED_DIMS },
};

if (shell && shell.frameless) {
  root.dataset.windowShell = 'frameless';

  const titlebar = document.getElementById('win-titlebar');
  const dragTargets = [
    document.getElementById('win-drag-region'),
    document.querySelector('.drag-pill'),
  ].filter(Boolean);
  const btnMin = document.getElementById('win-btn-min');
  const btnMax = document.getElementById('win-btn-max');
  const btnClose = document.getElementById('win-btn-close');

  const syncMaxButton = (maximized) => {
    const isMax = Boolean(maximized);
    root.dataset.windowMaximized = isMax ? 'true' : 'false';
    if (btnMax) {
      btnMax.dataset.maximized = isMax ? 'true' : 'false';
      btnMax.setAttribute('aria-label', isMax ? '还原窗口' : '最大化窗口');
      btnMax.title = isMax ? '还原' : '最大化';
    }
  };

  syncMaxButton(root.dataset.windowMaximized === 'true');
  shell.post('sync_state');

  window.addEventListener('orca:window-state', (ev) => {
    const detail = ev.detail || {};
    if (typeof detail.maximized === 'boolean') {
      syncMaxButton(detail.maximized);
    }
    if (typeof detail.focused === 'boolean') {
      root.dataset.windowFocused = detail.focused ? 'true' : 'false';
    }
    if (
      typeof detail.layout_mode === 'string'
      && (detail.layout_mode === 'mini_orb' || detail.layout_mode === 'wide' || detail.layout_mode === 'compact')
    ) {
      if (detail.layout_mode !== currentLayout) {
        applyLayoutMode(detail.layout_mode, { requestHostResize: false, source: 'host' });
      }
    }
    if (detail.last_large_layout_mode === 'wide' || detail.last_large_layout_mode === 'compact') {
      lastLargeLayout = detail.last_large_layout_mode;
    }
    applyOrbDockAttrs({
      dockEdge: typeof detail.dock_edge === 'string' ? detail.dock_edge : undefined,
      peeked: typeof detail.orb_peeked === 'boolean' ? detail.orb_peeked : undefined,
      bubbleDir: typeof detail.bubble_dir === 'string' ? detail.bubble_dir : undefined,
      vAlign: typeof detail.orb_v_align === 'string' ? detail.orb_v_align : undefined,
      expanded: typeof detail.orb_expanded === 'boolean' ? detail.orb_expanded : undefined,
      diameterDip: typeof detail.orb_diameter_dip === 'number' ? detail.orb_diameter_dip : undefined,
    });
  });

  // Smooth OS-native drag with 3px threshold so dblclick maximize never gets swallowed
  for (const dragRegion of dragTargets) {
    let pendingDrag = null;

    const clearPending = () => {
      pendingDrag = null;
    };

    dragRegion.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      if (e.target && e.target.closest('button, a, input, select, textarea')) return;
      if (e.detail >= 2) {
        clearPending();
        return;
      }
      pendingDrag = { x: e.screenX, y: e.screenY };
    });

    dragRegion.addEventListener('pointermove', (e) => {
      if (!pendingDrag) return;
      if ((e.buttons & 1) === 0) {
        clearPending();
        return;
      }
      const dx = e.screenX - pendingDrag.x;
      const dy = e.screenY - pendingDrag.y;
      if (Math.hypot(dx, dy) >= 3) {
        clearPending();
        shell.startDrag();
      }
    });

    dragRegion.addEventListener('pointerup', clearPending);
    dragRegion.addEventListener('pointercancel', clearPending);

    dragRegion.addEventListener('dblclick', (e) => {
      if (e.button !== 0) return;
      if (e.target && e.target.closest('button, a, input, select, textarea')) return;
      clearPending();
      shell.toggleMaximize();
    });
  }

  // Prevent text selection / context menu on custom titlebar
  if (titlebar) {
    titlebar.addEventListener('contextmenu', (e) => e.preventDefault());
  }

  btnMin?.addEventListener('click', (e) => {
    if (e.detail > 0) btnMin.blur();
    shell.minimize();
  });

  btnMax?.addEventListener('click', (e) => {
    if (e.detail > 0) btnMax.blur();
    shell.toggleMaximize();
  });

  btnClose?.addEventListener('click', () => {
    shell.close();
  });
}

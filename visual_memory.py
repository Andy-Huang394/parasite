"""Action-local, grant-bound RGB tile history. No model, disk, WS or input interface."""
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
import threading
import time
import weakref


@dataclass(frozen=True, slots=True)
class Grant:
    hwnd: int
    generation: int
    regions: tuple  # two physical boxes: click target and expected result, not model coordinates
    confirmed: bool
    nonsensitive: bool


class IsolatedWindowSource(ABC):
    """Trusted grabber contract; no built-in desktop grabber implements it.

    Claim consumes a prior explicit per-action grant. The adapter must attest the
    exact isolated, redacted frames (not just a matching HWND), process instance,
    focus and live permission, and revoke on identity/permission transitions.
    None of these capabilities can be supplied by a model, URL or settings file.
    """
    @abstractmethod
    def claim(self, meta, point) -> Grant | None: ...

    @abstractmethod
    def valid(self, grant, image=None) -> bool: ...


def _tiles(grant, point, bbox):
    if (type(grant) is not Grant or grant.confirmed is not True or grant.nonsensitive is not True
            or type(grant.generation) is not int or not 0 < grant.generation < 2**63
            or type(grant.hwnd) is not int or not 0 < grant.hwnd < 2**64
            or type(grant.regions) is not tuple or len(grant.regions) != 2
            or type(point) is not tuple or len(point) != 2
            or not all(type(v) is int and abs(v) < 2**31 for v in point)):
        return ()
    x0, y0, x1, y1 = bbox
    boxes = []
    for region in grant.regions:
        if type(region) is not tuple or len(region) != 4 or not all(type(v) is int and abs(v) < 2**31 for v in region):
            return ()
        l, t, r, b = region
        if not (x0 <= l < r <= x1 and y0 <= t < b <= y1 and r-l <= 128 and b-t <= 128):
            return ()
        if not boxes and not (l <= point[0] < r and t <= point[1] < b):
            return ()
        for y in range(t, b, 64):
            for x in range(l, r, 64):
                boxes.append((x-x0, y-y0, min(x+64, r)-x0, min(y+64, b)-y0))
    return tuple(dict.fromkeys(boxes))


class VisualMemory:
    TTL = 5.0
    LIMIT = 8 << 20
    # Charge a full RGB tile even on edges, plus 1024 B per version (tuple,
    # timestamp, bytes header, releasable view and deque slot). Reserve 2 MiB for timer, indexes,
    # up to eight boxes and scratch including PIL serialization. No frame refs.
    CAPACITY = (LIMIT - (2 << 20)) // (64 * 64 * 3 + 1024)

    def __init__(self, screen, source):
        self._screen = weakref.ref(screen)
        self._source = source
        self.available = source is not None
        self._lock = threading.Lock()
        self._local = threading.local()
        self._epoch = object()
        self.ticket = self._timer = self._task = self._grant = None
        self._start = self._deadline = 0.0
        self._versions = self._latest = self._boxes = None

    def _clear(self):
        self._epoch = object()
        timer, self._timer = self._timer, None
        versions, self._versions = self._versions, None
        self.ticket = self._task = self._grant = None
        self._start = self._deadline = 0.0
        self._latest = self._boxes = None
        if timer:
            timer.cancel()
        if versions:
            for _, _, view in versions:
                try:
                    view.release()
                except BufferError:
                    pass

    def new_frame(self):
        with self._lock:
            self._clear()
            return self._epoch, time.perf_counter()

    def end(self, owner=None, *, shutdown=False):
        with self._lock:
            if shutdown:
                self.available = False
            if owner is None or owner is self.ticket:
                self._clear()

    def finish(self):
        self._local.ticket = None
        self.end()

    def begin(self, task, point):
        self._local.ticket = None
        screen = self._screen()
        with self._lock:
            if self.ticket is not None:
                return None
            epoch = self._epoch
        if not self.available or not screen or task.check() or not task.frame:
            return None
        with screen._lock:
            meta = screen.get_last_capture_meta()
            image = screen._last_frame_image  # borrow only; never duplicate the whole image
            if (not meta or not meta.get('capture_sequence') or meta['capture_sequence'] != task.frame.get('capture_sequence')
                    or meta.get('scope') != 'window' or not task.focus or meta.get('hwnd') != task.focus
                    or screen._grabber is not self._source or screen.default_scope != 'window'
                    or screen.screen_vision_enabled is not True):
                return None
            iso = getattr(screen, '_isolated_start', None)
            if not iso:
                return None
            generation, start = iso
            if generation is not epoch:
                return None
        ticket = object()
        try:
            grant = self._source.claim(meta, point)
            boxes = _tiles(grant, point, meta['bbox_list'])
            if not boxes or grant.hwnd != task.focus or self._source.valid(grant, image) is not True or task.check():
                return None
            with self._lock:
                delay = start + self.TTL - time.perf_counter()
                if epoch is not self._epoch or self.ticket is not None or delay <= 0:
                    return None
                self._start = start
                self._deadline = start + self.TTL
                self._timer = threading.Timer(delay, self.end, (ticket,))
                self._timer.daemon = True
                self.ticket = ticket
                self._task, self._grant, self._boxes = weakref.ref(task), grant, boxes
                self._versions, self._latest = deque(), {}
                self._timer.start()
            if self.observe(ticket, meta, image, start):
                self._local.ticket = ticket
                return ticket
            self.end(ticket)
        except Exception:
            self.end(ticket)
        return None

    def _valid(self, ticket, image=None):
        with self._lock:
            if ticket is None or ticket is not self.ticket:
                return False
            task, grant = self._task(), self._grant
        screen = self._screen()
        try:
            valid = (self.available and screen and screen._grabber is self._source
                     and screen.screen_vision_enabled is True and screen.default_scope == 'window'
                     and task and task.focus == grant.hwnd and self._source.valid(grant, image) is True
                     and not task.check())
        except Exception:
            valid = False
        with self._lock:
            if ticket is not self.ticket:
                return False
            if not valid or time.perf_counter() >= self._deadline:
                self._clear()
                return False
            return True

    def observer(self):
        # A revoked or shut-down ticket must stop the existing poll, not downgrade it to an
        # unguarded capture. Never adopt the ticket of a newer action.
        ticket = getattr(self._local, 'ticket', None)
        if ticket is None:
            return None
        return lambda *args: self.observe(ticket, *args) if args else self._valid(ticket)

    def observe(self, ticket, meta, image, at=None):
        if not self._valid(ticket, image):
            return False
        at = time.perf_counter() if at is None else at
        with self._lock:
            if ticket is not self.ticket:
                return False
            try:
                frame = self._task().frame
                l, t, r, b = frame['bbox_list']
                if (not meta or meta['scope'] != 'window' or meta['hwnd'] != self._grant.hwnd
                        or tuple(meta['bbox_list']) != (l, t, r, b) or image.mode != 'RGB'
                        or image.size != (r-l, b-t) or not self._start <= at < self._deadline
                        or self._versions and at < self._versions[-1][0]):
                    self._clear()
                    return False
                for box in self._boxes:
                    rgb = image.crop(box).tobytes()
                    if rgb == self._latest.get(box):
                        continue
                    if len(self._versions) >= self.CAPACITY or len(rgb) > 64 * 64 * 3:
                        self._clear()  # never reconstruct across a lost version
                        return False
                    self._versions.append((at, box, memoryview(rgb)))
                    self._latest[box] = rgb
            except Exception:
                self._clear()
                return False
        return self._valid(ticket, image)

    def tiles_at(self, ticket, at):
        """Local verifier only. Reconstruct last sampled state at or before monotonic `at`."""
        if not self._valid(ticket):
            return None
        with self._lock:
            now = time.perf_counter()
            if ticket is not self.ticket or not self._versions:
                return None
            if now >= self._deadline:
                self._clear()
                return None
            if not self._versions[0][0] <= at <= now:
                return None
            result = {}
            for when, box, rgb in reversed(self._versions):
                if when <= at:
                    result.setdefault(box, rgb)
                    if len(result) == len(self._boxes):
                        return result
        return None

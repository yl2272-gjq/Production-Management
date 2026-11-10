"""Process-owned collection worker. HTTP GETs remain local and read-only (Python 3.8+)."""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

_TZ = timezone(timedelta(hours=8))
_logger = logging.getLogger(__name__)
_lifecycle = threading.Lock()
_collector = None


def _now():
    return datetime.now(_TZ)


class _Collector:
    def __init__(self, cache_factory, seconds, full_verify_at, clock=None):
        self.cache_factory = cache_factory
        self.seconds = seconds
        self.clock = clock or _now
        self.event = threading.Event()
        self.lock = threading.Lock()
        self.enabled = True
        self.last_run_at = None
        self.last_result = None
        self.failures = 0
        self.skipped_ticks = 0
        self.startup_pending = True
        hour, minute = map(int, full_verify_at.split(':'))
        now = self.clock().astimezone(_TZ)
        self.next_full = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if self.next_full <= now: self.next_full += timedelta(days=1)
        self.thread = threading.Thread(target=self._loop, name='dashboard-auto-collect', daemon=True)

    def _run_once(self):
        now = self.clock().astimezone(_TZ)
        with self.lock:
            self.last_run_at = now
            due = now >= self.next_full
            trigger = 'startup' if self.startup_pending else 'full_verify' if due else 'scheduled'
        try:
            cache = self.cache_factory()
            result = (cache.check_sources(trigger=trigger) if trigger == 'scheduled' else
                      cache.refresh_sources(force=True, trigger=trigger))
            skipped = bool(result.get('skipped'))
            if 'failed_keys' in result:
                failed = bool(result['failed_keys'])
            else:
                states = [result.get('card'), result.get('plan')] + list(result.get('actual', {}).values())
                failed = any(state and state.get('state') != 'ok'
                             and not state.get('details', {}).get('not_published') for state in states)
            with self.lock:
                if skipped:
                    self.last_result = 'skipped_busy'
                    return
                self.startup_pending = False
                if trigger == 'full_verify' or trigger == 'startup' and due:
                    while self.next_full <= now: self.next_full += timedelta(days=1)
                self.last_result = 'failed' if failed else 'success'
                self.failures = self.failures + 1 if failed else 0
            if failed: _logger.warning('Automatic collection has failed sources (%s)', trigger)
        except Exception:
            with self.lock:
                self.last_result = 'failed'
                self.failures += 1
            _logger.exception('Automatic collection failed (%s)', trigger)

    def _loop(self):
        next_start = time.monotonic()
        while not self.event.is_set():
            self._run_once()
            next_start += self.seconds
            now = time.monotonic()
            if next_start < now:
                skipped = int((now - next_start) // self.seconds) + 1
                next_start += skipped * self.seconds
                with self.lock: self.skipped_ticks += skipped
                _logger.warning('Automatic collection skipped %s elapsed cadence ticks', skipped)
            if self.event.wait(max(0, next_start - time.monotonic())): break

    def status(self):
        with self.lock:
            age = (self.clock().astimezone(_TZ) - self.last_run_at).total_seconds() if self.last_run_at else None
            return dict(enabled=self.enabled, interval_seconds=self.seconds,
                        last_run_at=self.last_run_at.isoformat() if self.last_run_at else None,
                        last_result=self.last_result, consecutive_failures=self.failures, skipped_ticks=self.skipped_ticks,
                        healthy=bool(self.enabled and age is not None and age <= max(300, 3*self.seconds) and self.failures < 3),
                        next_full_verify_at=self.next_full.isoformat())


def _stop():
    if _collector is not None:
        _collector.event.set()
        if _collector.thread.is_alive(): _collector.thread.join(timeout=10)
        with _collector.lock: _collector.enabled = False


def start(cache_factory, seconds, full_verify_at='03:00'):
    global _collector
    with _lifecycle:
        _stop()
        if _collector is not None and _collector.thread.is_alive():
            raise RuntimeError('上一自动采集线程仍未结束，不能重复启动')
        _collector = None
        if seconds <= 0: return
        _collector = _Collector(cache_factory, seconds, full_verify_at)
        _collector.thread.start()


def stop():
    with _lifecycle: _stop()


def status():
    collector = _collector
    if collector is not None: return collector.status()
    return dict(enabled=False, interval_seconds=0, last_run_at=None, last_result=None,
                consecutive_failures=0, healthy=False, next_full_verify_at=None)

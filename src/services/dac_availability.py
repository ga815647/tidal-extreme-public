"""Shared physical DAC availability proof for foreground control pages."""

from collections import deque
import logging
from math import isfinite
from threading import Condition, Thread
from time import monotonic


logger = logging.getLogger(__name__)


class DacAvailabilityWatch:
    """Share event-driven proof, with timed retries while proof is unavailable."""

    def __init__(self, probe, publish, interval=7):
        self._interval = float(interval)
        if not isfinite(self._interval) or self._interval <= 0:
            raise ValueError("DAC availability interval must be positive and finite")
        self._freshness_window = self._interval + 4.0
        self._probe = probe
        self._publish = publish
        self._condition = Condition()
        self._demand = 0
        self._generation = 0
        self._next_probe = None
        self._inflight_generation = None
        self._last_probe = None
        self._worker = None
        self._topology_signature = None
        self._verified = None
        self._verified_until = 0.0
        self._notices = deque()
        self._notifying = False

    def subscribe(self):
        with self._condition:
            if self._demand == 0:
                now = monotonic()
                if self._topology_signature is None or not self._proof_is_fresh(now):
                    self._next_probe = now
            self._demand += 1
            if self._worker is None:
                self._worker = Thread(target=self._run, name="dac-availability", daemon=True)
                self._worker.start()
            self._condition.notify()

    def unsubscribe(self):
        with self._condition:
            if self._demand == 0:
                return
            self._demand -= 1
            if self._demand == 0:
                self._generation += 1
                self._next_probe = None
                if self._topology_signature is None:
                    self._verified = None
                    self._verified_until = 0.0
                self._notices.clear()
                self._condition.notify()

    def observe_topology(self, signature, *, changed=False):
        """Discard proof across a topology change.

        A None signature means no healthy observer is available. In that mode
        verification continues at the shared polling cadence.
        """
        with self._condition:
            now = monotonic()
            reproof = changed or signature != self._topology_signature
            self._topology_signature = signature
            deliver = reproof and self._invalidate_locked(now)
        if deliver:
            self._deliver_notices()

    def invalidate(self):
        with self._condition:
            deliver = self._invalidate_locked(monotonic())
        if deliver:
            self._deliver_notices()

    def request_proof(self, *, fresh=False):
        """Reconcile a visible demand or replace unknown proof on playback start."""
        with self._condition:
            if not self._demand or (not fresh and self._verified is not None):
                return
            now = monotonic()
            if self._next_probe is not None and self._next_probe <= now:
                return
            if fresh and (self._inflight_generation == self._generation or
                          (self._last_probe is not None and self._last_probe[0] == self._generation
                           and now - self._last_probe[1] < 2)):
                return
            deliver = self._invalidate_locked(now)
        if deliver:
            self._deliver_notices()

    def _invalidate_locked(self, now):
        self._generation += 1
        had_proof = self._verified is not None
        self._verified = None
        self._verified_until = 0.0
        if self._demand:
            self._next_probe = now
            self._condition.notify()
        return had_proof and self._demand and self._queue_notice(None)

    def sample(self):
        with self._condition:
            if not self._proof_is_fresh(monotonic()):
                return None
            return dict(self._verified)

    def _proof_is_fresh(self, now):
        return self._verified is not None and (self._topology_signature is not None or now < self._verified_until)

    def _queue_notice(self, proof):
        # The condition must already be held. One caller drains the ordered
        # notifications without holding it while calling the service.
        self._notices.append(dict(proof) if proof is not None else None)
        if self._notifying:
            return False
        self._notifying = True
        return True

    def _deliver_notices(self):
        while True:
            with self._condition:
                if not self._notices:
                    self._notifying = False
                    return
                proof = self._notices.popleft()
            try:
                self._publish(proof)
            except Exception:
                logger.warning("DAC availability publication failed", exc_info=True)

    def _run(self):
        while True:
            with self._condition:
                while not self._demand or self._next_probe is None:
                    self._condition.wait()
                started_at = monotonic()
                if started_at < self._next_probe:
                    self._condition.wait(self._next_probe - started_at)
                    continue
                self._next_probe = started_at + self._interval
                generation = self._generation
                self._inflight_generation = generation
                self._last_probe = generation, started_at

            try:
                result = self._probe()
                proof = dict(result) if isinstance(result, dict) else None
            except Exception:
                logger.debug("DAC availability probe failed", exc_info=True)
                proof = None

            with self._condition:
                self._inflight_generation = None
                if not self._demand or generation != self._generation:
                    continue
                now = monotonic()
                recovered = proof is not None and not self._proof_is_fresh(now)
                changed = proof != self._verified or recovered
                self._verified = proof
                self._verified_until = now + self._freshness_window if proof is not None else 0.0
                if self._topology_signature is not None:
                    self._next_probe = None
                deliver = changed and self._queue_notice(proof)
            if deliver:
                self._deliver_notices()

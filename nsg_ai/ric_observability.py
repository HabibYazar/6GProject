"""Local monotonic telemetry for the Fast-tier guarded xApp.

No credentials or raw KPM payloads are retained. Measured latencies are
client-observed (WebSocket control send -> ACK, trigger KPM -> restored KPM),
NOT radio-layer E2AP processing times. Receive gaps cannot prove source age.
"""

from dataclasses import dataclass, field
from math import ceil, isfinite


def _quantile(samples: list[float], fraction: float) -> float | None:
    if not samples:
        return None
    values = sorted(samples)
    # Nearest rank: p95 on a small N doesn't interpolate away worst-case delays.
    return round(values[max(0, ceil(fraction * len(values)) - 1)], 3)


@dataclass
class RicTelemetry:
    received_kpm: int = 0
    accepted_kpm: int = 0
    duplicate_or_old_kpm: int = 0
    invalid_kpm: int = 0
    gap_rejected_kpm: int = 0
    missing_ticks: int = 0
    max_receive_gap_ms: float = 0.0
    ack_succeeded: int = 0
    ack_rejected: int = 0
    ack_timeouts: int = 0
    ack_unmatched: int = 0
    kpm_timeouts: int = 0
    ack_latency_ms: list[float] = field(default_factory=list)
    recovery_ms: list[float] = field(default_factory=list)
    _last_tick: int | None = None
    _last_received_at: float | None = None
    _recovery_started_at: float | None = None
    _recovery_targets: set[str] = field(default_factory=set)

    def accept_kpm(self, report: dict, now: float, max_gap_s: float) -> bool:
        """Reject non-increasing tick and one sample after excessive receive gap.

        A *receive gap* is observable locally; original sampling timestamps are
        not available in the current protocol. The next fresh frame can resume.
        """
        self.received_kpm += 1
        if not isinstance(report, dict):
            self.invalid_kpm += 1
            return False
        tick = report.get("tick")
        if isinstance(tick, bool) or not isinstance(tick, int) or tick < 0:
            self.invalid_kpm += 1
            return False
        if self._last_tick is not None and tick <= self._last_tick:
            self.duplicate_or_old_kpm += 1
            return False
        if self._last_tick is not None:
            self.missing_ticks += max(0, tick - self._last_tick - 1)
        self._last_tick = tick
        gap = None
        if self._last_received_at is not None:
            gap = max(0.0, now - self._last_received_at)
            self.max_receive_gap_ms = max(self.max_receive_gap_ms, gap * 1000)
        self._last_received_at = now
        if gap is not None and gap > max_gap_s:
            self.gap_rejected_kpm += 1
            return False
        self.accepted_kpm += 1
        return True

    def record_ack(self, sent_at: float, received_at: float, success: bool) -> None:
        latency = max(0.0, received_at - sent_at) * 1000
        if isfinite(latency):
            self.ack_latency_ms.append(latency)
        if success:
            self.ack_succeeded += 1
        else:
            self.ack_rejected += 1

    def note_recovery(self, report: dict, owned_sleeping: set[str], now: float,
                      surge_threshold: float) -> None:
        """Measure from first surge KPM to later KPM showing owned cells awake."""
        if self._recovery_started_at is None and owned_sleeping:
            anomalies = report.get("anomalies") or {}
            try:
                demand = float(anomalies.get("demand_multiplier", 1.0))
            except (TypeError, ValueError, AttributeError):
                return
            if isfinite(demand) and demand >= surge_threshold:
                self._recovery_targets = set(owned_sleeping)
                self._recovery_started_at = now
        if self._recovery_started_at is None:
            return
        cells = report.get("cells") or []
        online = {c.get("id") for c in cells if isinstance(c, dict)
                  and c.get("active") is True and c.get("faulted") is False}
        if self._recovery_targets and self._recovery_targets <= online:
            ms = max(0.0, now - self._recovery_started_at) * 1000
            self.recovery_ms.append(ms)
            self._recovery_started_at = None
            self._recovery_targets.clear()

    def report(self) -> dict:
        return {
            "note": "Client-observed timings; receive gaps are not radio-source timestamps",
            "kpm": {
                "received": self.received_kpm,
                "accepted": self.accepted_kpm,
                "duplicate_or_old": self.duplicate_or_old_kpm,
                "invalid": self.invalid_kpm,
                "gap_rejected": self.gap_rejected_kpm,
                "missing_ticks": self.missing_ticks,
                "max_receive_gap_ms": round(self.max_receive_gap_ms, 3),
                "stream_timeouts": self.kpm_timeouts,
            },
            "control": {
                "acked": self.ack_succeeded,
                "rejected": self.ack_rejected,
                "timed_out": self.ack_timeouts,
                "unmatched_ack": self.ack_unmatched,
                "ack_latency_ms_p50": _quantile(self.ack_latency_ms, 0.50),
                "ack_latency_ms_p95": _quantile(self.ack_latency_ms, 0.95),
                "ack_samples": len(self.ack_latency_ms),
            },
            "recovery": {
                "trigger_to_restored_kpm_ms_p50": _quantile(self.recovery_ms, 0.50),
                "trigger_to_restored_kpm_ms_p95": _quantile(self.recovery_ms, 0.95),
                "samples": len(self.recovery_ms),
                "pending": self._recovery_started_at is not None,
            },
        }
"""Conservative rule-based energy xApp for the Fast-tier RIC.

A small, testable controller: it owns only its own successful sleep commands.
The caller should pass each KPM frame to decide(), issue the returned command,
then pass the corresponding control_ack to observe_ack(). No network or LLM.
"""

from dataclasses import dataclass, field
from math import isfinite


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


@dataclass
class GuardedEnergyXApp:
    min_online_cells: int = 2
    idle_confirmation_windows: int = 2
    max_idle_prb_pct: float = 20.0
    congestion_prb_pct: float = 90.0
    minimum_qos_score: float = 90.0
    surge_recovery_threshold: float = 1.5
    _idle_streaks: dict[str, int] = field(default_factory=dict, init=False)
    _managed_sleeping: set[str] = field(default_factory=set, init=False)
    _last_tick: int | None = field(default=None, init=False)

    def decide(self, kpm: dict) -> list[dict]:
        """Return at most one safe control command for each new KPM tick."""
        if not isinstance(kpm, dict):
            return []
        tick = kpm.get("tick")
        if not isinstance(tick, int) or tick < 0:
            return []
        if self._last_tick is not None and tick <= self._last_tick:
            return []
        self._last_tick = tick

        cells = kpm.get("cells")
        if not isinstance(cells, list) or not cells:
            return []
        if any(not isinstance(c, dict) or not isinstance(c.get("id"), str)
               for c in cells):
            return []
        by_id = {c["id"]: c for c in cells}
        if len(by_id) != len(cells):
            return []
        active = [c for c in cells if c.get("active") is True]
        telemetry_missing = any(
            c.get("faulted") is not False
            or _number(c.get("connected_ues")) is None
            or _number(c.get("prb_used_pct")) is None
            for c in active
        )

        anomalies = kpm.get("anomalies") or {}
        if not isinstance(anomalies, dict):
            return []
        demand = _number(anomalies.get("demand_multiplier", 1.0))
        if demand is None:
            return []

        overloaded = any(
            (prb is None or prb >= self.congestion_prb_pct)
            for c in active
            for prb in [_number(c.get("prb_used_pct"))]
        )
        slices = kpm.get("slices") or []
        if not isinstance(slices, list):
            return []
        low_qos = any(
            _number(s.get("throughput_mbps")) is not None
            and _number(s.get("throughput_mbps")) > 0
            and (_number(s.get("qos_score")) is None or
                 _number(s.get("qos_score")) < self.minimum_qos_score)
            for s in slices if isinstance(s, dict)
        )
        needs_recovery = (
            telemetry_missing or demand >= self.surge_recovery_threshold
            or overloaded or low_qos
            or len(active) < self.min_online_cells
        )

        if needs_recovery:
            self._idle_streaks.clear()
            # Only undo sleeps that THIS policy successfully applied.
            for cid in sorted(self._managed_sleeping):
                c = by_id.get(cid)
                if c and c.get("faulted") is False and c.get("active") is False:
                    return [{"action": "cell_power", "cell": cid, "state": "on"}]
            return []

        if len(active) <= self.min_online_cells or self._managed_sleeping:
            return []

        candidates = []
        for c in active:
            cid = c["id"]
            connected = _number(c.get("connected_ues"))
            prb = _number(c.get("prb_used_pct"))
            safe_idle = (
                c.get("faulted") is False
                and connected == 0
                and prb is not None
                and 0 <= prb <= self.max_idle_prb_pct
            )
            if not safe_idle:
                self._idle_streaks.pop(cid, None)
                continue
            self._idle_streaks[cid] = self._idle_streaks.get(cid, 0) + 1
            if self._idle_streaks[cid] >= self.idle_confirmation_windows:
                candidates.append(cid)

        if not candidates:
            return []
        # One sleep at a time; keep >= min_online_cells on.
        cid = max(candidates)
        return [{"action": "cell_power", "cell": cid, "state": "off"}]

    def observe_ack(self, command: dict, ack: dict) -> None:
        """Remember only successful actions, so a failed RC never owns a cell."""
        if not isinstance(command, dict) or not isinstance(ack, dict):
            return
        if ack.get("success") is not True or command.get("action") != "cell_power":
            return
        cid = command.get("cell")
        if not isinstance(cid, str):
            return
        if command.get("state") == "off":
            self._managed_sleeping.add(cid)
            self._idle_streaks.clear()
        elif command.get("state") == "on":
            self._managed_sleeping.discard(cid)
            self._idle_streaks.clear()

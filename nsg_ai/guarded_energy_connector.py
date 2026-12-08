"""External guarded energy xApp for a shared Fast-tier RIC session.

KPM freshness and control ACK deadlines are client-side safeguards. A timed-out
ACK is ambiguous: NEVER blindly retry a control command on the same session.
The connector does not connect to Open WebUI, databases or LLM providers.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from urllib.parse import urlsplit

import websockets

from ric_observability import RicTelemetry
from safe_energy_xapp import GuardedEnergyXApp


class GuardedEnergyConnector:
    def __init__(self, session_id: str, *, url: str = "ws://127.0.0.1:8000/ws/e2",
                 token: str | None = None, label: str = "guarded-energy-xapp",
                 ack_timeout_s: float = 2.0, kpm_timeout_s: float = 12.0,
                 max_receive_gap_s: float = 10.0):
        if not re.fullmatch(r"[0-9a-f]{8}", session_id):
            raise ValueError("session_id must be an 8-character lowercase hex ID")
        parsed = urlsplit(url)
        if parsed.scheme not in ("ws", "wss") or parsed.path != "/ws/e2":
            raise ValueError("This connector only supports the Fast-tier /ws/e2 endpoint")
        if not parsed.hostname:
            raise ValueError("A WebSocket hostname is required")
        if parsed.scheme == "ws" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("Remote connections require encrypted wss://")
        if any(v <= 0 for v in (ack_timeout_s, kpm_timeout_s, max_receive_gap_s)):
            raise ValueError("Timeouts and maximum receive gap must be positive")
        self.session_id = session_id
        self.url = url
        self.token = token
        self.label = label
        self.policy = GuardedEnergyXApp()
        self.pending: dict | None = None
        self.kpm_count = 0
        self.acked = 0
        self.rejected = 0
        self.ack_timeout_s = float(ack_timeout_s)
        self.kpm_timeout_s = float(kpm_timeout_s)
        self.max_receive_gap_s = float(max_receive_gap_s)
        self.telemetry = RicTelemetry()

    def report(self) -> dict:
        return {
            "kpm": self.kpm_count,
            "accepted": self.acked,
            "rejected": self.rejected,
            "owned_sleeping": sorted(self.policy._managed_sleeping),
            "metrics": self.telemetry.report(),
        }

    async def run(self, *, max_kpm: int | None = None) -> dict:
        """Join an existing RIC session; control at most one outstanding action.

        No retry, reconnection, or automatic session creation. Graceful shutdown
        attempts to wake only successfully acknowledged xApp-owned cells.
        """
        if max_kpm is not None and max_kpm < 1:
            raise ValueError("max_kpm must be positive")
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        loop = asyncio.get_running_loop()
        pending_sent_at: float | None = None
        last_kpm_at: float | None = None
        # `max_size` bounds the remote JSON frame; nothing is written to disk.
        async with websockets.connect(
            self.url, additional_headers=headers, open_timeout=5,
            close_timeout=3, proxy=None, max_size=16 * 1024 * 1024,
        ) as ws:
            await ws.send(json.dumps({"join": self.session_id, "label": self.label}))
            try:
                while True:
                    now = loop.time()
                    # Incoming roster/events must not postpone a missing KPM.
                    kpm_left = self.kpm_timeout_s if last_kpm_at is None else (
                        self.kpm_timeout_s - (now - last_kpm_at))
                    ack_left = None
                    if self.pending is not None and pending_sent_at is not None:
                        ack_left = self.ack_timeout_s - (now - pending_sent_at)
                    if ack_left is not None and ack_left <= 0:
                        self.telemetry.ack_timeouts += 1
                        raise RuntimeError("Control ACK timeout: action status unknown; no retry")
                    if kpm_left <= 0:
                        self.telemetry.kpm_timeouts += 1
                        raise RuntimeError("KPM stream stalled; no further control issued")
                    receive_timeout = min(
                        [kpm_left] + ([ack_left] if ack_left is not None else []))
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=receive_timeout)
                    except asyncio.TimeoutError:
                        # Both deadlines may be close: prefer the expired ACK.
                        now = loop.time()
                        if (self.pending is not None and pending_sent_at is not None
                                and now - pending_sent_at >= self.ack_timeout_s):
                            self.telemetry.ack_timeouts += 1
                            raise RuntimeError("Control ACK timeout: action status unknown; no retry") from None
                        self.telemetry.kpm_timeouts += 1
                        raise RuntimeError("KPM stream stalled; no further control issued") from None
                    msg = json.loads(raw)
                    if not isinstance(msg, dict):
                        continue
                    kind = msg.get("type")
                    if kind == "error":
                        raise RuntimeError("RIC session rejected the xApp connection: "
                                           + str(msg.get("message", "unknown error")))
                    if kind == "control_ack":
                        if self.pending is None or msg.get("action") != self.pending.get("action"):
                            self.telemetry.ack_unmatched += 1
                            continue
                        self.telemetry.record_ack(
                            pending_sent_at, loop.time(), msg.get("success") is True)
                        self.policy.observe_ack(self.pending, msg)
                        if msg.get("success") is True:
                            self.acked += 1
                        else:
                            self.rejected += 1
                        self.pending = None
                        pending_sent_at = None
                    elif kind == "kpm":
                        now = loop.time()
                        last_kpm_at = now
                        self.kpm_count += 1
                        fresh = self.telemetry.accept_kpm(
                            msg, now, self.max_receive_gap_s)
                        if fresh:
                            self.telemetry.note_recovery(
                                msg, self.policy._managed_sleeping, now,
                                self.policy.surge_recovery_threshold)
                        if fresh and self.pending is None:
                            cmds = self.policy.decide(msg)
                            if cmds:
                                self.pending = cmds[0]
                                await ws.send(json.dumps(self.pending))
                                pending_sent_at = loop.time()
                    if max_kpm is not None and self.kpm_count >= max_kpm:
                        if self.pending is None:
                            break
            finally:
                # A missing ACK is ambiguous: avoid an unacknowledged second
                # command in this path. Operator must inspect the RIC view.
                if self.pending is None:
                    for cid in sorted(self.policy._managed_sleeping):
                        command = {"action": "cell_power", "cell": cid, "state": "on"}
                        try:
                            await ws.send(json.dumps(command))
                            until = loop.time() + 2.0
                            while loop.time() < until:
                                reply = json.loads(await asyncio.wait_for(
                                    ws.recv(), timeout=max(0.01, until - loop.time())))
                                if (reply.get("type") == "control_ack"
                                        and reply.get("action") == "cell_power"):
                                    self.policy.observe_ack(command, reply)
                                    break
                        except Exception:
                            # Disconnected owners and broken links are not fixable
                            # from an already-ended session. Never claim success.
                            pass
        return self.report()


def main() -> None:
    parser = argparse.ArgumentParser(description="Guarded Energy xApp for NSG Fast-tier")
    parser.add_argument("--session", required=True, help="8-character session ID from RIC Test")
    parser.add_argument("--url", default="ws://127.0.0.1:8000/ws/e2",
                        help="Fast-tier WebSocket endpoint, local by default")
    args = parser.parse_args()
    token = os.environ.get("NSG_XAPP_TOKEN") or None
    connector = GuardedEnergyConnector(args.session, url=args.url, token=token)
    print("Guarded xApp joined Fast-tier session; stop with Ctrl+C", flush=True)
    try:
        print(json.dumps(asyncio.run(connector.run()), indent=2))
    except KeyboardInterrupt:
        print("Stopped. If forcibly disconnected, inspect cell state in the RIC UI.")


if __name__ == "__main__":
    main()
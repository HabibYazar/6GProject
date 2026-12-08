"""External guarded energy xApp for the NSG Fast-tier shared RIC session.

Usage: python nsg_ai/guarded_energy_connector.py --session <8-hex-session-id>

Policy decisions are deterministic, require no LLM, and run on the user's machine.
An existing browser-owned Fast-tier session is required. This connector does NOT
create a session or touch the ns-3 Slow-tier endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from urllib.parse import urlsplit

import websockets

from safe_energy_xapp import GuardedEnergyXApp


class GuardedEnergyConnector:
    def __init__(self, session_id: str, *, url: str = "ws://127.0.0.1:8000/ws/e2",
                 token: str | None = None, label: str = "guarded-energy-xapp"):
        if not re.fullmatch(r"[0-9a-f]{8}", session_id):
            raise ValueError("session_id must be an 8-character lowercase hex ID")
        parsed = urlsplit(url)
        if parsed.scheme not in ("ws", "wss") or parsed.path != "/ws/e2":
            raise ValueError("This connector only supports the Fast-tier /ws/e2 endpoint")
        if not parsed.hostname:
            raise ValueError("A WebSocket hostname is required")
        if parsed.scheme == "ws" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("Remote connections require encrypted wss://")
        self.session_id = session_id
        self.url = url
        self.token = token
        self.label = label
        self.policy = GuardedEnergyXApp()
        self.pending: dict | None = None
        self.kpm_count = 0
        self.acked = 0
        self.rejected = 0

    async def run(self, *, max_kpm: int | None = None) -> dict:
        """Join, observe KPM, issue at most one command at a time, track ACKs.

        A graceful stop attempts to wake only cells successfully slept by this
        connector; the owner closing the session can still interrupt cleanup.
        """
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        async with websockets.connect(
            self.url, additional_headers=headers, open_timeout=5,
            close_timeout=3, proxy=None,
        ) as ws:
            await ws.send(json.dumps({"join": self.session_id, "label": self.label}))
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    kind = msg.get("type")
                    if kind == "error":
                        raise RuntimeError("RIC session rejected the xApp connection: "
                                           + str(msg.get("message", "unknown error")))
                    if kind == "control_ack" and self.pending is not None:
                        self.policy.observe_ack(self.pending, msg)
                        if msg.get("success") is True:
                            self.acked += 1
                        else:
                            self.rejected += 1
                        self.pending = None
                    elif kind == "kpm":
                        self.kpm_count += 1
                        if self.pending is None:
                            cmds = self.policy.decide(msg)
                            if cmds:
                                self.pending = cmds[0]
                                await ws.send(json.dumps(self.pending))
                        if max_kpm is not None and self.kpm_count >= max_kpm:
                            # Do not terminate with an unacknowledged command.
                            if self.pending is None:
                                break
            finally:
                # Best-effort rollback: a disconnected owner or failed network
                # can prevent it. Never wake cells this connector does not own.
                for cid in sorted(self.policy._managed_sleeping):
                    command = {"action": "cell_power", "cell": cid, "state": "on"}
                    try:
                        await ws.send(json.dumps(command))
                        until = asyncio.get_running_loop().time() + 2
                        while asyncio.get_running_loop().time() < until:
                            reply = json.loads(await asyncio.wait_for(
                                ws.recv(), timeout=max(0.01, until - asyncio.get_running_loop().time())
                            ))
                            if reply.get("type") == "control_ack" and reply.get("action") == "cell_power":
                                self.policy.observe_ack(command, reply)
                                break
                    except Exception:
                        # A lost session cannot be restored over that socket.
                        pass
        return {"kpm": self.kpm_count, "accepted": self.acked,
                "rejected": self.rejected, "owned_sleeping": sorted(self.policy._managed_sleeping)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Guarded Energy xApp for NSG Fast-tier")
    parser.add_argument("--session", required=True, help="8-character session ID from RIC Test")
    parser.add_argument("--url", default="ws://127.0.0.1:8000/ws/e2",
                        help="Fast-tier WebSocket endpoint, local by default")
    args = parser.parse_args()
    token = os.environ.get("NSG_XAPP_TOKEN") or None  # Never put a token in a source file.
    connector = GuardedEnergyConnector(args.session, url=args.url, token=token)
    print("Guarded xApp joined Fast-tier session; stop with Ctrl+C", flush=True)
    try:
        print(asyncio.run(connector.run()))
    except KeyboardInterrupt:
        print("Stopped. In case of a forced disconnect, check cell state in the RIC UI.")


if __name__ == "__main__":
    main()
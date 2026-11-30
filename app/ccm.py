"""Ethernet CFM / CCM continuity-check drill for the QinQ console.

The drill models the two maintenance endpoints (MEPs) of one service:

    access end (本端)  ── selected bound access port ──┐
                                                       ├── QinQ switch model
    uplink end (上联端) ── configured double tag (S,C) ┘

Both ends try to send one CCM per second, starting at drill second 1.  A CCM
sent by the access end is pushed through the *snapshotted* active binding and
is received by the uplink end only when the resulting (S,C) pair equals the
double tag configured for the uplink end.  A CCM sent by the uplink end is a
downlink double-tagged frame and reaches the access end only when the QinQ
switch delivers it to the selected port (active binding or a still-retained
old pair).

Why a separate simulator?
-------------------------
The live :class:`app.engine.Switch` keeps forwarding on its own monotonic
clock and event log.  The CCM drill must be advanced explicitly in
milliseconds, must not disturb ordinary frame injection, and must be
reproducible (one large fast-forward == many small steps).  It therefore
copies only the initial conditions - the selected port's current binding and
the remaining retention of its old pairs - and then runs entirely in its own
virtual millisecond clock, state and event log.

Alarm model
-----------
Each end tracks:

* ``local_loss`` (本端断流 / LOC): no valid CCM received for 3.5 s since the
  drill started or since the last valid CCM.  A valid CCM clears it at once.
* ``remote_rdi`` (远端通报 / RDI received): the peer's RDI bit, updated *only*
  by a valid received CCM.  It is held at the last value when no CCM arrives.

The RDI bit carried by an outgoing CCM is the sender's own ``local_loss``
state at send time.  When both ends send in the same tick, both RDI values
are snapshotted *before* either frame is delivered ("同刻互发以收包前为准").
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

Pair = Tuple[int, int]

SEND_INTERVAL_MS = 1000          # first CCM at second 1, then every second
LOC_TIMEOUT_MS = 3500            # 3.5 s without a valid CCM -> local loss
MAX_ADVANCE_MS = 3_600_000       # one hour of virtual time per API call
MAX_EVENTS = 500
MAX_ALARMS = 500

DIRECTIONS = ("uplink", "downlink")


class CcmError(Exception):
    """Business-rule violation surfaced to the CCM API."""

    def __init__(self, message: str, code: str = "error", status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


def _pair_dict(pair: Optional[Pair]) -> Optional[dict]:
    if pair is None:
        return None
    return {"svid": pair[0], "cvid": pair[1]}


@dataclass
class RetainedPair:
    """An old pair of the selected port, observed when the drill started."""

    svid: int
    cvid: int
    expires_at_ms: int  # in drill time

    @property
    def pair(self) -> Pair:
        return (self.svid, self.cvid)


@dataclass
class EndState:
    """One maintenance endpoint's continuity state."""

    name: str                       # "access" (本端) / "uplink" (上联端)
    local_loss: bool = False        # 本端断流 / LOC
    loc_since_ms: Optional[int] = None
    remote_rdi: bool = False        # 远端通报: RDI learned from valid CCMs
    remote_since_ms: Optional[int] = None
    last_rx_ms: int = 0             # drill start counts as the initial reference
    ever_received: bool = False
    tx_count: int = 0
    rx_count: int = 0
    last_tx_ms: Optional[int] = None

    @property
    def loc_deadline_ms(self) -> int:
        return self.last_rx_ms + LOC_TIMEOUT_MS


class CcmDrill:
    """Deterministic, virtual-time CCM drill.  All public methods are safe."""

    def __init__(self, port: str, access_pair: Pair, uplink_pair: Pair,
                 retained: Optional[List[Tuple[int, int, int]]] = None):
        self._lock = threading.RLock()
        self.port = port
        self.access_pair: Pair = (int(access_pair[0]), int(access_pair[1]))
        self.uplink_pair: Pair = (int(uplink_pair[0]), int(uplink_pair[1]))
        # (svid, cvid, remaining_ms) captured from the live engine at start.
        self.retained: List[RetainedPair] = [
            RetainedPair(int(s), int(c), max(0, int(ms)))
            for s, c, ms in (retained or [])
        ]
        self.expired: Dict[Pair, int] = {}
        self.now_ms = 0
        # Direction names describe the frame's travel direction:
        #   uplink   = access -> uplink   (access end's CCMs)
        #   downlink = uplink -> access   (uplink end's CCMs)
        self.uplink_ok = True
        self.downlink_ok = True
        self.access = EndState("access")
        self.uplink = EndState("uplink")
        self.alarms: List[dict] = []
        self.events: List[dict] = []
        self._alarm_seq = 0
        self._log(
            "drill_started",
            port=port,
            access_pair=list(self.access_pair),
            uplink_pair=list(self.uplink_pair),
            retained=[
                {"svid": r.svid, "cvid": r.cvid, "remaining_ms": r.expires_at_ms}
                for r in self.retained
            ],
        )

    # ------------------------------------------------------------------ util
    def _log(self, kind: str, **data) -> None:
        self.events.append({"at_ms": self.now_ms, "kind": kind, **data})
        if len(self.events) > MAX_EVENTS:
            del self.events[: len(self.events) - MAX_EVENTS]

    def _alarm(self, end: EndState, alarm: str, value: bool, at_ms: int,
               reason: str) -> None:
        self._alarm_seq += 1
        self.alarms.append({
            "seq": self._alarm_seq,
            "at_ms": at_ms,
            "end": end.name,
            "alarm": alarm,
            "value": bool(value),
            "reason": reason,
        })
        if len(self.alarms) > MAX_ALARMS:
            del self.alarms[: len(self.alarms) - MAX_ALARMS]

    def _assert_loc(self, end: EndState, at_ms: int) -> None:
        end.local_loss = True
        end.loc_since_ms = at_ms
        self._alarm(end, "local_loss", True, at_ms, "3.5s_without_ccm")
        self._log("loc_assert", end=end.name)

    def _clear_loc(self, end: EndState, at_ms: int) -> None:
        end.local_loss = False
        end.loc_since_ms = None
        self._alarm(end, "local_loss", False, at_ms, "ccm_received")
        self._log("loc_clear", end=end.name)

    def _set_remote(self, end: EndState, value: bool, at_ms: int) -> None:
        if end.remote_rdi == value:
            return
        end.remote_rdi = value
        end.remote_since_ms = at_ms if value else None
        self._alarm(end, "remote_rdi", value, at_ms, "rdi_in_ccm")
        self._log("rdi_change", end=end.name, value=bool(value))

    # --------------------------------------------------------------- advance
    def advance(self, ms: int) -> dict:
        """Advance the drill clock by ``ms`` milliseconds, processing events
        strictly in virtual-time order so that step size never changes the
        outcome."""
        try:
            step = int(ms)
        except (TypeError, ValueError):
            raise CcmError("advance ms must be an integer", code="bad_advance")
        with self._lock:
            if step < 0:
                raise CcmError("advance ms must be >= 0", code="bad_advance")
            if step > MAX_ADVANCE_MS:
                raise CcmError(
                    f"advance limited to {MAX_ADVANCE_MS} ms per call",
                    code="advance_too_large",
                )
            target = self.now_ms + step
            if target == self.now_ms:
                return self.to_dict()
            self._log("advance", ms=step, target_ms=target)
            while self.now_ms < target:
                self._advance_to(self._next_event_ms(target))
            return self.to_dict()

    def _next_event_ms(self, target: int) -> int:
        candidates = [
            target,
            (self.now_ms // SEND_INTERVAL_MS + 1) * SEND_INTERVAL_MS,
        ]
        for end in (self.access, self.uplink):
            if not end.local_loss:
                candidates.append(end.loc_deadline_ms)
        for ret in self.retained:
            candidates.append(ret.expires_at_ms)
        future = [t for t in candidates if t > self.now_ms]
        return min(future)  # target > now, so this list is never empty

    def _advance_to(self, at_ms: int) -> None:
        self.now_ms = at_ms

        # Retention expiry uses the same boundary rule as the switch engine:
        # now >= deadline means expired.  It is processed before any send at
        # the same instant, so a CCM arriving exactly on the deadline is lost.
        kept: List[RetainedPair] = []
        for ret in self.retained:
            if at_ms >= ret.expires_at_ms:
                self.expired[ret.pair] = at_ms
                self._log("retention_expired", svid=ret.svid, cvid=ret.cvid)
            else:
                kept.append(ret)
        self.retained = kept

        # Alarm deadlines are evaluated before this instant's sends and
        # receipts: RDI at a send uses the state as of "before receiving".
        for end in (self.access, self.uplink):
            if not end.local_loss and at_ms >= end.loc_deadline_ms:
                self._assert_loc(end, at_ms)

        if at_ms > 0 and at_ms % SEND_INTERVAL_MS == 0:
            self._tick(at_ms)

    def _tick(self, at_ms: int) -> None:
        # Snapshot both RDI bits *before* delivering either frame so that
        # simultaneous mutual sends cannot see each other's packet.
        rdi_access = self.access.local_loss
        rdi_uplink = self.uplink.local_loss
        self._send_access(at_ms, rdi_access)
        self._send_uplink(at_ms, rdi_uplink)

    def _send_access(self, at_ms: int, rdi: bool) -> None:
        end = self.access
        end.tx_count += 1
        end.last_tx_ms = at_ms
        self._log("ccm_tx", end="access", direction="uplink",
                  rdi=int(rdi), pair=list(self.access_pair))
        if not self.uplink_ok:
            self._log("ccm_link_down", end="access", direction="uplink")
            return
        # QinQ uplink rule: the access frame is pushed with the active pair.
        if self.access_pair != self.uplink_pair:
            self._log("ccm_not_received", end="uplink",
                      reason="UPLINK_PAIR_MISMATCH",
                      sent_pair=list(self.access_pair),
                      expected_pair=list(self.uplink_pair))
            return
        self._receive(self.uplink, at_ms, rdi, source="access")

    def _send_uplink(self, at_ms: int, rdi: bool) -> None:
        end = self.uplink
        end.tx_count += 1
        end.last_tx_ms = at_ms
        self._log("ccm_tx", end="uplink", direction="downlink",
                  rdi=int(rdi), pair=list(self.uplink_pair))
        if not self.downlink_ok:
            self._log("ccm_link_down", end="uplink", direction="downlink")
            return
        pair = self.uplink_pair
        delivered = pair == self.access_pair or any(
            ret.pair == pair for ret in self.retained
        )
        if not delivered:
            reason = "OLD_PAIR_EXPIRED" if pair in self.expired else "NO_SUCH_PAIR"
            self._log("ccm_drop", end="uplink", reason=reason,
                      pair=list(pair))
            return
        self._receive(self.access, at_ms, rdi, source="uplink")

    def _receive(self, end: EndState, at_ms: int, peer_rdi: bool,
                 source: str) -> None:
        end.last_rx_ms = at_ms
        end.ever_received = True
        end.rx_count += 1
        self._log("ccm_rx", end=end.name, from_end=source,
                  rdi=int(peer_rdi))
        if end.local_loss:
            self._clear_loc(end, at_ms)
        # Only a valid received CCM may refresh the remote alarm.
        self._set_remote(end, bool(peer_rdi), at_ms)

    # ----------------------------------------------------------------- links
    def set_link(self, direction: str, up: bool) -> dict:
        """Break or restore one direction at the current drill instant."""
        with self._lock:
            direction = self.normalize_direction(direction)
            if direction not in DIRECTIONS:
                raise CcmError(
                    f"direction must be one of {DIRECTIONS}", code="bad_direction"
                )
            attr = "uplink_ok" if direction == "uplink" else "downlink_ok"
            value = bool(up)
            if getattr(self, attr) != value:
                setattr(self, attr, value)
                self._log("link_change", direction=direction, up=value)
            return self.to_dict()

    @staticmethod
    def normalize_direction(direction: str) -> str:
        """Accept the direction names used in the UI as well as the wire names.

        The panel labels the two buttons from an end's point of view:
            "上联端收"  = access end sends   = frame direction ``uplink``
            "本端收"    = uplink end sends   = frame direction ``downlink``
        """
        aliases = {
            "uplink": "uplink",
            "access->uplink": "uplink",
            "上联端收": "uplink",
            "downlink": "downlink",
            "uplink->access": "downlink",
            "本端收": "downlink",
        }
        return aliases.get(direction, direction)

    # ------------------------------------------------------------------ view
    def _end_dict(self, end: EndState) -> dict:
        return {
            "name": end.name,
            "local_loss": end.local_loss,
            "local_loss_since_ms": end.loc_since_ms,
            "remote_rdi": end.remote_rdi,
            "remote_since_ms": end.remote_since_ms,
            "last_rx_ms": end.last_rx_ms,
            "ever_received": end.ever_received,
            "loc_deadline_ms": end.loc_deadline_ms,
            "tx_count": end.tx_count,
            "rx_count": end.rx_count,
            "last_tx_ms": end.last_tx_ms,
            # The RDI bit this end would put in its next CCM.
            "next_rdi": int(end.local_loss),
        }

    def to_dict(self) -> dict:
        with self._lock:
            now = self.now_ms
            return {
                "running": True,
                "port": self.port,
                "now_ms": now,
                "send_interval_ms": SEND_INTERVAL_MS,
                "loc_timeout_ms": LOC_TIMEOUT_MS,
                "access_pair": _pair_dict(self.access_pair),
                "uplink_pair": _pair_dict(self.uplink_pair),
                "links": {
                    "uplink": self.uplink_ok,      # access -> uplink
                    "downlink": self.downlink_ok,  # uplink -> access
                },
                "retained": [
                    {
                        "svid": ret.svid,
                        "cvid": ret.cvid,
                        "expires_at_ms": ret.expires_at_ms,
                        "remaining_ms": max(0, ret.expires_at_ms - now),
                    }
                    for ret in self.retained
                ],
                "expired": [
                    {"svid": s, "cvid": c, "at_ms": at}
                    for (s, c), at in self.expired.items()
                ],
                "ends": {
                    "access": self._end_dict(self.access),
                    "uplink": self._end_dict(self.uplink),
                },
                "alarms": list(self.alarms),
                "events": list(self.events),
            }

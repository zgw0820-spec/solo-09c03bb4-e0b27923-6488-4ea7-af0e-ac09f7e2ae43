"""End-to-end CCM drill against a *running* server (docker compose or uvicorn).

Usage:
    python3 scripts/ccm_drill.py --base http://127.0.0.1:8000

Scenarios:
    A. healthy run (CCMs every second, no alarms)
    B. break only the downlink  -> 本端(access) local loss, uplink end RDI
       restore downlink         -> local loss clears, RDI clears next cycle
    C. break only the uplink    -> 上联端(uplink) local loss, access end RDI
    D. old pair expiry          -> downlink CCMs stop on the drill clock,
                                   access end reports 本端断流, reason kept
    E. fast-forward vs stepwise -> identical alarm timelines
    F. ordinary frame injection untouched by the CCM drill
Exit code 0 only if every check passes.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def http(method: str, url: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def access_frame(cvid: int | None) -> str:
    body = "ffffffffffff" + "001122334455"
    if cvid is not None:
        body += f"8100{cvid:04x}"
    return body + "0800" + "deadbeef"


class CcmDrill:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.failures: list[str] = []
        self.steps: list[tuple[bool, str]] = []

    def check(self, ok: bool, label: str) -> bool:
        self.steps.append((bool(ok), label))
        print(("  PASS  " if ok else "  FAIL  ") + label)
        if not ok:
            self.failures.append(label)
        return bool(ok)

    def post(self, path: str, body: dict):
        return http("POST", self.base + path, body)

    def bind(self, port: str, svid: int, cvid: int, **kw):
        body = {"port": port, "svid": svid, "cvid": cvid, **kw}
        status, resp = self.post("/api/bind", body)
        assert status == 200, (status, resp)
        return resp

    def start(self, port: str, svid: int, cvid: int) -> dict:
        status, resp = self.post("/api/ccm/start",
                                 {"port": port, "svid": svid, "cvid": cvid})
        assert status == 200, (status, resp)
        return resp["drill"]

    def advance(self, ms: int) -> dict:
        status, resp = self.post("/api/ccm/advance", {"ms": ms})
        assert status == 200, (status, resp)
        return resp["drill"]

    def link(self, direction: str, up: bool) -> dict:
        status, resp = self.post("/api/ccm/link",
                                 {"direction": direction, "up": up})
        assert status == 200, (status, resp)
        return resp["drill"]

    @staticmethod
    def alarms(drill: dict) -> list[tuple]:
        return [(a["at_ms"], a["end"], a["alarm"], a["value"])
                for a in drill["alarms"]]

    @staticmethod
    def end(drill: dict, name: str) -> dict:
        return drill["ends"][name]

    # ------------------------------------------------------------------
    def run(self) -> int:
        print(f"CCM drill against {self.base}")
        self.post("/api/reset", {})

        print("\n[1] healthy run: both ends send each second from second 1")
        self.bind("P1", 100, 10)
        self.bind("P2", 200, 10)
        drill = self.start("P1", 100, 10)
        self.check(drill["access_pair"] == {"svid": 100, "cvid": 10},
                   "drill snapshotted P1's current binding as the access pair")
        drill = self.advance(5000)
        self.check(drill["now_ms"] == 5000, "virtual clock advanced to 5000 ms")
        self.check(self.end(drill, "access")["tx_count"] == 5
                   and self.end(drill, "access")["rx_count"] == 5,
                   "access end sent/received 5 CCMs in 5 s")
        self.check(self.end(drill, "uplink")["tx_count"] == 5
                   and self.end(drill, "uplink")["rx_count"] == 5,
                   "uplink end sent/received 5 CCMs in 5 s")
        self.check(drill["alarms"] == [], "no alarms while both directions are up")

        print("\n[2] break only the downlink (uplink -> access)")
        drill = self.link("downlink", False)
        self.check(drill["links"]["downlink"] is False
                   and drill["links"]["uplink"] is True,
                   "only the downlink is broken")
        drill = self.advance(3500)
        acc, up = self.end(drill, "access"), self.end(drill, "uplink")
        self.check(acc["local_loss"] is True and acc["local_loss_since_ms"] == 8500,
                   "本端断流 asserted on the access end 3.5 s after its last CCM")
        self.check(up["local_loss"] is False,
                   "上联端 still hears the access end -> no local loss there")
        self.check((8500, "access", "local_loss", True) in self.alarms(drill),
                   "access local-loss raise at 8500 ms")
        drill = self.advance(1000)
        up = self.end(drill, "uplink")
        self.check(up["remote_rdi"] is True and up["remote_since_ms"] == 9000,
                   "remote RDI raised on the uplink end by the access CCM at 9000 ms")
        self.check(self.end(drill, "access")["remote_rdi"] is False,
                   "access end holds no remote RDI (it received no CCM)")

        print("\n[3] restore the downlink")
        drill = self.link("downlink", True)
        drill = self.advance(1000)
        self.check(self.end(drill, "access")["local_loss"] is False,
                   "本端断流 cleared by the first valid CCM at 10000 ms")
        self.check(self.end(drill, "uplink")["remote_rdi"] is True,
                   "RDI is not cleared by the same instant's send (pre-receive state)")
        drill = self.advance(1000)
        self.check(self.end(drill, "uplink")["remote_rdi"] is False,
                   "remote RDI cleared at 11000 ms when the CCM reports RDI=0")

        print("\n[4] break only the uplink (access -> uplink)")
        drill = self.link("uplink", False)
        drill = self.advance(3500)
        acc, up = self.end(drill, "access"), self.end(drill, "uplink")
        self.check(up["local_loss"] is True and up["local_loss_since_ms"] == 14500,
                   "上联端 local loss at 14500 ms (last CCM 11000 + 3.5 s)")
        self.check(acc["local_loss"] is False,
                   "本端 still receives downlink CCMs -> no local loss")
        drill = self.advance(1000)
        self.check(self.end(drill, "access")["remote_rdi"] is True,
                   "本端 shows 远端通报 from the uplink end's RDI at 15000 ms")
        drill = self.link("uplink", True)
        drill = self.advance(2000)
        self.check(self.end(drill, "uplink")["local_loss"] is False,
                   "上联端 local loss cleared after restore")
        self.check(self.end(drill, "access")["remote_rdi"] is False,
                   "本端 remote RDI cleared after the RDI=0 CCM")
        self.check(self.end(drill, "access")["local_loss"] is False
                   and self.end(drill, "uplink")["local_loss"] is False,
                   "both directions healthy again")

        print("\n[5] ordinary frame injection is untouched by the CCM drill")
        status, fwd = self.post("/api/forward",
                                {"ingress": "P1", "frame": access_frame(10)})
        self.check(status == 200 and fwd["decision"]["output_tags"]["outer"]["vid"] == 100,
                   "ordinary uplink forwarding still uses the live binding")
        _, live_events = http("GET", self.base + "/api/events?limit=200")
        kinds = {e["kind"] for e in live_events["events"]}
        self.check("ccm_tx" not in kinds and "loc_assert" not in kinds,
                   "CCM events are kept in their own log, not the switch log")

        print("\n[6] old pair expires on the drill clock")
        self.post("/api/reset", {})
        self.bind("P1", 100, 10)
        self.bind("P1", 300, 30, retention_seconds=5)
        drill = self.start("P1", 100, 10)
        retained = drill["retained"]
        self.check(len(retained) == 1 and (retained[0]["svid"], retained[0]["cvid"]) == (100, 10),
                   "drill captured old pair (100,10) with its remaining retention")
        remaining = retained[0]["remaining_ms"]
        self.check(4_000 <= remaining <= 5_000,
                   f"remaining retention snapshot is ~5 s (got {remaining} ms)")
        drill = self.advance(3000)
        self.check(self.end(drill, "access")["rx_count"] == 3,
                   "downlink CCMs on the retained old pair arrive at 1/2/3 s")
        drill = self.advance(max(0, remaining - 3000) + 1)
        self.check(drill["retained"] == [], "old pair left retention at its deadline")
        drill = self.advance(1501)  # sends at 5 s and 6 s now use the new pair
        drops = [e for e in drill["events"] if e["kind"] == "ccm_drop"]
        self.check(bool(drops) and drops[-1]["reason"] == "OLD_PAIR_EXPIRED",
                   "later downlink CCMs drop with OLD_PAIR_EXPIRED on the drill clock")
        drill = self.advance(4000)
        acc = self.end(drill, "access")
        self.check(acc["local_loss"] is True,
                   "本端断流 follows the last valid CCM received on the old pair")
        self.check(self.end(drill, "uplink")["local_loss"] is True,
                   "上联端 never received the access end's new-pair CCMs -> local loss too")

        print("\n[7] fast-forward and stepwise advancement agree")
        self.post("/api/reset", {})
        self.bind("P1", 100, 10)

        def links(drill_obj):
            return self.link("downlink", False)

        fast = links(self.start("P1", 100, 10))
        fast = self.advance(21_000)
        fast_alarms = self.alarms(fast)
        fast_ends = {k: {kk: vv for kk, vv in fast["ends"][k].items()
                         if kk != "loc_deadline_ms"} for k in ("access", "uplink")}
        fast_meaningful = [e for e in fast["events"] if e["kind"] != "advance"]

        self.post("/api/ccm/stop", {})
        slow = links(self.start("P1", 100, 10))
        for piece in [7, 333, 900, 1, 1759, 5000, 1000, 4000, 8000]:
            slow = self.advance(piece)
        self.check(slow["now_ms"] == 21_000 and slow["now_ms"] == fast["now_ms"],
                   "both runs reached the same virtual time")
        self.check(self.alarms(slow) == fast_alarms,
                   "identical alarm timelines from one fast-forward and many steps")
        slow_ends = {k: {kk: vv for kk, vv in slow["ends"][k].items()
                         if kk != "loc_deadline_ms"} for k in ("access", "uplink")}
        self.check(slow_ends == fast_ends, "identical end states (counters, alarms, timestamps)")
        slow_meaningful = [e for e in slow["events"] if e["kind"] != "advance"]
        self.check(slow_meaningful == fast_meaningful,
                   "identical event sequences apart from advance bookkeeping")

        print("\n[8] status after stop")
        status, resp = self.post("/api/ccm/stop", {})
        self.check(status == 200 and resp == {"ok": True, "running": False},
                   "drill can be stopped cleanly")

        total = len(self.steps)
        print(f"\n{total - len(self.failures)}/{total} checks passed")
        if self.failures:
            print("FAILED:")
            for f in self.failures:
                print("  -", f)
            return 1
        return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    args = ap.parse_args()
    return CcmDrill(args.base).run()


if __name__ == "__main__":
    sys.exit(main())

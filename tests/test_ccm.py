"""Ethical-CCM drill tests: local loss vs remote RDI, retention, determinism.

Requirement map:
    test_*_no_alarm              -> 两端每秒发 CCM，正常时无告警
    test_*_local_loss            -> 3.5 秒收不到有效 CCM 报本端断流
    test_*_clear                -> 收到有效 CCM 即清除本端断流
    test_*_remote_rdi            -> RDI 只由收到的有效 CCM 更新
    test_*_same_tick_rdi         -> 同刻互发以收包前为准
    test_*_direction             -> 单向断流时区分本端断流与远端通报
    test_*_retention             -> 旧组合随演练时间到期
    test_*_deterministic         -> 快进与逐步推进结果一致
"""

from __future__ import annotations

from app.ccm import LOC_TIMEOUT_MS, CcmDrill


def mk(access=(100, 10), uplink=(100, 10), retained=None) -> CcmDrill:
    return CcmDrill("P1", access, uplink, retained)


def alarms(drill: CcmDrill) -> list[tuple[int, str, str, bool]]:
    return [(a["at_ms"], a["end"], a["alarm"], a["value"])
            for a in drill.alarms]


def state_at(drill: CcmDrill) -> dict:
    data = drill.to_dict()
    return {
        "access": {k: v for k, v in data["ends"]["access"].items()},
        "uplink": {k: v for k, v in data["ends"]["uplink"].items()},
        "alarms": alarms(drill),
    }


# ------------------------------------------------------------------- healthy
def test_both_ends_send_every_second_from_second_one_and_stay_quiet():
    drill = mk()
    assert drill.now_ms == 0
    drill.advance(1000)
    assert drill.access.tx_count == 1 and drill.uplink.tx_count == 1
    assert drill.access.rx_count == 1 and drill.uplink.rx_count == 1
    drill.advance(9000)
    assert drill.access.tx_count == 10 and drill.access.rx_count == 10
    assert drill.alarms == []
    assert drill.access.local_loss is False and drill.uplink.local_loss is False
    assert drill.access.remote_rdi is False and drill.uplink.remote_rdi is False


def test_nothing_is_sent_before_the_first_second():
    drill = mk()
    drill.advance(999)
    assert drill.access.tx_count == 0 and drill.uplink.tx_count == 0
    assert drill.alarms == []


# ------------------------------------------------------------- local loss
def test_downlink_break_raises_access_local_loss_after_3_5s():
    drill = mk()
    drill.advance(5000)
    drill.set_link("downlink", False)  # uplink -> access broken
    drill.advance(3500)                 # access last received at 5000 -> 8500
    assert drill.access.local_loss is True
    assert drill.access.loc_since_ms == 5000 + LOC_TIMEOUT_MS
    # The uplink end still hears the access end: no local loss there.
    assert drill.uplink.local_loss is False
    assert alarms(drill) == [(8500, "access", "local_loss", True)]


def test_local_loss_deadline_counts_from_drill_start_without_any_ccm():
    drill = mk()
    drill.set_link("downlink", False)
    drill.advance(3499)
    assert drill.access.local_loss is False
    drill.advance(1)
    assert drill.access.local_loss is True
    assert drill.alarms[0]["at_ms"] == LOC_TIMEOUT_MS


def test_valid_ccm_clears_local_loss_immediately():
    drill = mk()
    drill.advance(5000)
    drill.set_link("downlink", False)
    drill.advance(3500)
    assert drill.access.local_loss is True
    drill.set_link("downlink", True)     # restore at 8500
    drill.advance(1000)                  # first valid CCM at 9000 clears it
    assert drill.access.local_loss is False
    assert ("access", "local_loss", False) in [
        (a["end"], a["alarm"], a["value"]) for a in drill.alarms
    ]
    assert drill.access.last_rx_ms == 9000


def test_loss_reasserts_after_a_later_silence():
    drill = mk()
    drill.advance(5000)
    drill.set_link("downlink", False)
    drill.advance(3500)             # asserts at 8500
    assert drill.access.local_loss is True
    drill.set_link("downlink", True)
    drill.advance(1000)             # clears at 9000
    assert drill.access.local_loss is False
    drill.set_link("downlink", False)   # break again at 9000
    drill.advance(3500)             # 12500
    assert drill.access.local_loss is True
    vals = [a for a in alarms(drill) if a[1:] == ("access", "local_loss", True)]
    assert [v[0] for v in vals] == [8500, 12500]


# ------------------------------------------------------------------- remote
def test_remote_rdi_follows_peer_local_loss_only_via_valid_ccm():
    drill = mk()
    drill.advance(5000)
    drill.set_link("downlink", False)   # access loses the uplink end's CCMs
    drill.advance(4000)                 # access LOC at 8500; next send 9000
    assert drill.access.local_loss is True
    # The access end's CCM at 9000 carries RDI=1 and reaches the uplink end.
    assert drill.uplink.remote_rdi is True
    assert drill.uplink.remote_since_ms == 9000
    # Access's own remote alarm stays clear: nothing was received.
    assert drill.access.remote_rdi is False
    assert alarms(drill) == [
        (8500, "access", "local_loss", True),
        (9000, "uplink", "remote_rdi", True),
    ]


def test_remote_rdi_holds_its_value_when_no_ccm_is_received():
    drill = mk()
    drill.advance(5000)
    drill.set_link("downlink", False)
    drill.advance(4000)          # uplink learns RDI=1 at 9000
    assert drill.uplink.remote_rdi is True
    drill.set_link("uplink", False)   # cut the other way at 9000
    drill.advance(10000)
    # Nothing reaches the uplink end any more -> the old RDI is held, no flap.
    assert drill.uplink.remote_rdi is True
    assert drill.uplink.local_loss is True


def test_remote_rdi_clears_when_peer_ccm_reports_no_loss():
    drill = mk()
    drill.advance(5000)
    drill.set_link("downlink", False)
    drill.advance(4000)              # uplink.remote_rdi True at 9000
    drill.set_link("downlink", True)
    drill.advance(1000)              # 10000: access receives, clears LOC
    assert drill.access.local_loss is False
    # 10000's access CCM still carried RDI=1 (state snapshot before receive),
    # so the remote alarm clears one cycle later.
    assert drill.uplink.remote_rdi is True
    drill.advance(1000)              # 11000 CCM carries RDI=0
    assert drill.uplink.remote_rdi is False
    assert drill.uplink.remote_since_ms is None
    assert (11000, "uplink", "remote_rdi", False) in alarms(drill)


def test_same_tick_rdi_uses_state_before_receiving():
    """Both ends lose the other direction for the same interval: each sends
    RDI=1 in the same tick before either packet is processed."""
    drill = mk()
    drill.set_link("uplink", False)
    drill.set_link("downlink", False)
    drill.advance(3500)
    assert drill.access.local_loss and drill.uplink.local_loss
    # Both sends at 4000 are lost; no remote alarms can ever arrive.
    drill.advance(1000)
    assert drill.access.remote_rdi is False and drill.uplink.remote_rdi is False
    # Restore both at 4000: CCMs at 5000 cross; each still carries RDI=1.
    drill.set_link("uplink", True)
    drill.set_link("downlink", True)
    drill.advance(1000)
    assert drill.access.local_loss is False and drill.uplink.local_loss is False
    assert drill.access.remote_rdi is True
    assert drill.uplink.remote_rdi is True
    assert drill.access.remote_since_ms == 5000
    assert drill.uplink.remote_since_ms == 5000
    drill.advance(1000)
    assert drill.access.remote_rdi is False and drill.uplink.remote_rdi is False


def test_uplink_break_raises_uplink_local_loss_and_flips_access_remote():
    drill = mk()
    drill.advance(5000)
    drill.set_link("uplink", False)      # access -> uplink broken
    drill.advance(3500)
    assert drill.uplink.local_loss is True
    assert drill.access.local_loss is False
    drill.advance(1000)                  # uplink CCM at 9000 carries RDI=1
    assert drill.access.remote_rdi is True
    assert drill.uplink.remote_rdi is False


# ---------------------------------------------------------------- retention
def test_retained_old_pair_expires_on_drill_clock():
    drill = mk(access=(300, 30), uplink=(100, 10),
               retained=[(100, 10, 3400)])
    drill.advance(3000)          # CCMs at 1s,2s,3s still reach the access end
    assert drill.access.rx_count == 3
    assert drill.access.local_loss is False
    drill.advance(400)           # expiry at 3400, before the 4s send
    assert drill.retained == []
    assert drill.expired[(100, 10)] == 3400
    drill.advance(600)           # 4s send is dropped: OLD_PAIR_EXPIRED
    assert drill.access.rx_count == 3
    drops = [e for e in drill.events if e["kind"] == "ccm_drop"]
    assert drops and drops[-1]["reason"] == "OLD_PAIR_EXPIRED"
    drill.advance(3100)          # access last rx 3000 -> LOC at 6500
    assert drill.access.local_loss is True
    # The uplink end never received anything (access sends its new pair).
    assert drill.uplink.local_loss is True
    assert ("uplink", 3500) in [(a["end"], a["at_ms"]) for a in drill.alarms]


def test_retention_boundary_expiry_wins_same_instant_loss_reason():
    drill = mk(access=(300, 30), uplink=(100, 10),
               retained=[(100, 10, 4000)])
    drill.advance(4000)
    # 4000 ms send: the pair expires at 4000 and expiry is processed first.
    assert drill.expired[(100, 10)] == 4000
    drop = [e for e in drill.events if e["kind"] == "ccm_drop"][-1]
    assert drop["reason"] == "OLD_PAIR_EXPIRED"


def test_uplink_pair_mismatch_never_reaches_uplink_end():
    drill = mk(access=(300, 30), uplink=(100, 10))
    drill.advance(1000)
    assert drill.uplink.rx_count == 0
    assert drill.access.rx_count == 0
    ev = [e for e in drill.events if e["kind"] == "ccm_not_received"]
    assert ev and ev[0]["reason"] == "UPLINK_PAIR_MISMATCH"


# ------------------------------------------------------------ determinism
def test_fast_forward_and_stepwise_agree():
    def build():
        return mk(access=(300, 30), uplink=(100, 10),
                  retained=[(100, 10, 3400)])

    fast = build()
    fast.set_link("downlink", False)
    fast.advance(21_000)

    slow = build()
    slow.set_link("downlink", False)
    remaining = 21_000
    for piece in [7, 333, 900, 1, 1759, 5000, 1000, 4000, 8000]:
        if remaining <= 0:
            break
        step = min(piece, remaining)
        slow.advance(step)
        remaining -= step
    assert remaining == 0

    assert state_at(fast)["alarms"] == state_at(slow)["alarms"]
    for key in ("access", "uplink"):
        f = state_at(fast)[key]
        s = state_at(slow)[key]
        f.pop("loc_deadline_ms"), s.pop("loc_deadline_ms")
        assert f == s

    def meaningful(drill):
        return [e for e in drill.events if e["kind"] != "advance"]

    assert meaningful(fast) == meaningful(slow)


def test_advance_rejects_negative_and_huge_steps():
    import pytest

    from app.ccm import CcmError

    drill = mk()
    with pytest.raises(CcmError):
        drill.advance(-1)
    with pytest.raises(CcmError):
        drill.advance(3_600_001)
    assert drill.now_ms == 0


# ------------------------------------------------------------------- links
def test_bad_direction_is_rejected():
    import pytest

    from app.ccm import CcmError

    drill = mk()
    with pytest.raises(CcmError) as exc:
        drill.set_link("sideways", False)
    assert exc.value.code == "bad_direction"


def test_direction_aliases_name_the_receiving_end():
    drill = mk()
    drill.set_link("上联端收", False)   # access -> uplink
    assert drill.uplink_ok is False and drill.downlink_ok is True
    drill.set_link("本端收", False)     # uplink -> access
    assert drill.downlink_ok is False
    drill.set_link("access->uplink", True)
    assert drill.uplink_ok is True

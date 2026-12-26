from datetime import datetime, timedelta

import pytest

from engine import TZ, Engine, RuleError, parse_amount, parse_rate, parse_when


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 6, 9, 0, tzinfo=TZ)

    def __call__(self):
        return self.t

    def adv(self, **kw):
        self.t += timedelta(**kw)


def setup(n=3, ref=25):
    c = Clock()
    e = Engine(cfg=dict(ref_price_kg=ref), clock=c)
    ids = []
    for k in range(n):
        bid, code = e.add_butcher(f"B{k}", "06", "ar")
        e.link_butcher(code, 1000 + k)
        e.deposit_add(bid, 1_000_000, "test", "owner")
        ids.append(bid)
    return e, c, ids


def new_lot(e, c, w=500, hours=2, reserve=None, preg=0):
    return e.create_lot("FR123", "old cow", w, c() + timedelta(hours=hours), 2, [("photo", "x")], "staff", reserve,
                        preg)


def test_parsers():
    now = datetime(2026, 12, 6, 15, 0, tzinfo=TZ)
    assert parse_when("3h", now) == now + timedelta(hours=3)
    assert parse_when("18:00", now).hour == 18
    assert parse_when("10h30", now).day == 7
    assert parse_amount("12 500 dh") == 12500
    assert parse_rate("24,5 dh/kg") == 24.5
    with pytest.raises(RuleError):
        parse_rate("12000")
    with pytest.raises(RuleError):
        parse_amount("abc")


def test_auto_reserve_and_sealed_award():
    e, c, (a, b, d) = setup()
    lid = new_lot(e, c)                       # reserve = 25*0.9 = 22.5 DH/kg
    assert e.lot(lid)["reserve"] == 22.5
    e.place_bid(lid, a, 21)
    e.place_bid(lid, b, 23)
    e.place_bid(lid, b, 23.5)                # revision: latest counts
    e.place_bid(lid, d, 24)
    c.adv(hours=2)
    with pytest.raises(RuleError):
        e.place_bid(lid, a, 30)            # too late
    r = e.close_lot(lid)
    assert r["status"] == "awarded" and r["award"]["butcher_id"] == d
    assert [x["amount"] for x in r["ranking"]] == [24, 23.5, 21]


def test_no_sale_below_reserve_then_override():
    e, c, (a, b, _) = setup()
    lid = new_lot(e, c)
    e.place_bid(lid, a, 18)
    c.adv(hours=3)
    assert e.close_lot(lid)["status"] == "no_sale"
    aw = e.force_award(lid, "owner", "market weak")
    assert aw["butcher_id"] == a and aw["below_reserve"] == 1
    assert any("below reserve" in f for f in e.flags())


def test_decline_timeout_cascade_and_suspension():
    e, c, (a, b, d) = setup()
    lid = new_lot(e, c)
    e.place_bid(lid, a, 25)
    e.place_bid(lid, b, 24)
    c.adv(hours=2)
    e.close_lot(lid)
    nxt, _ = e.decline_award(lid, a)
    assert nxt["butcher_id"] == b
    c.adv(minutes=61)
    exp = e.expired_awards()
    assert exp and exp[0]["butcher_id"] == b
    nxt, _ = e.decline_award(lid, b, "timeout")
    assert nxt is None and e.lot(lid)["status"] == "no_sale"
    # a has 1 point; two no-shows push them over 4
    for _ in range(2):
        l2 = new_lot(e, c)
        e.place_bid(l2, a, 26)
        c.adv(hours=2)
        e.close_lot(l2)
        e.confirm_award(l2, a)
        _, _, susp = e.mark_noshow(l2, "staff")
    assert susp is True
    assert a not in [x["id"] for x in e.eligible_butchers()]


def test_reliability_penalises_refund_claimers():
    e, c, (a, b, _) = setup()
    # a wins, then claws back 30% through a claim
    lid = new_lot(e, c)
    e.place_bid(lid, a, 24)
    c.adv(hours=2)
    e.close_lot(lid)
    e.confirm_award(lid, a)
    e.mark_picked(lid, 500, 12000, "staff")
    cid = e.add_claim(lid, 3600, "sick liver", "staff")
    e.decide_claim(cid, True, "owner")
    assert e.reliability(a) < 1.0
    # next lot: a bids slightly more than b but b wins on effective price
    l2 = new_lot(e, c)
    e.place_bid(l2, a, 24.5)
    e.place_bid(l2, b, 24)
    c.adv(hours=2)
    r = e.close_lot(l2)
    assert r["award"]["butcher_id"] == b
    sc = {s["name"]: s for s in e.scorecard()}
    assert sc["B0"]["net"] == 8400 and sc["B0"]["realization_pct"] == 70


def test_gate_discount_and_late_pickup_flags():
    e, c, (a, _, _) = setup()
    lid = new_lot(e, c)
    e.place_bid(lid, a, 24)
    c.adv(hours=2)
    e.close_lot(lid)
    e.confirm_award(lid, a)
    c.adv(hours=30)
    res = e.mark_picked(lid, 500, 11000, "staff")
    assert res["late"] and res["discount"] == 1000
    assert any("gate" in f for f in e.flags())
    assert e.strike_points(a) == 1


def test_collusion_flags():
    e, c, (a, b, d) = setup()
    order = [a, b, d, a, b, d]
    for w in order:
        lid = new_lot(e, c)                   # reserve 22.5
        for x in (a, b, d):
            e.place_bid(lid, x, 22.6 if x == w else 17)
        c.adv(hours=2)
        e.close_lot(lid)
        e.confirm_award(lid, w)
        e.mark_picked(lid, 500, 11300, "staff")
    f = " ".join(e.flags())
    assert "Cover bidding" in f
    assert "take turns" in f
    assert "reserve leak" in f
    assert "Identical bids" in f


def test_audit_chain_detects_tampering():
    e, c, (a, _, _) = setup()
    lid = new_lot(e, c)
    e.place_bid(lid, a, 24)
    ok, n = e.verify_audit()
    assert ok and n > 3
    e.x("UPDATE audit SET payload='{\"amount\": 1}' WHERE action='bid'")
    assert e.verify_audit()[0] is False


def test_invite_code_single_use():
    e, c, _ = setup(0)
    bid, code = e.add_butcher("X")
    assert e.link_butcher(code, 55)
    assert e.link_butcher(code, 56) is None


def test_pregnancy_deduction_on_weighbridge_weight():
    e, c, (a, _, _) = setup()
    lid = new_lot(e, c, preg=7)
    e.place_bid(lid, a, 24)
    c.adv(hours=2)
    e.close_lot(lid)
    e.confirm_award(lid, a)
    r = e.mark_picked(lid, 500, 11040, "staff", ticket="569")
    assert r["billable"] == 460 and r["due"] == 11040 and r["discount"] == 0


def test_death_window_one_hour_after_exit():
    e, c, (a, b, _) = setup()
    for butcher, delay, ok in [(a, 50, True), (b, 75, False)]:
        lid = new_lot(e, c)
        e.place_bid(lid, butcher, 24)
        c.adv(hours=2)
        e.close_lot(lid)
        e.confirm_award(lid, butcher)
        e.mark_picked(lid, 500, 12000, "staff")
        r = e.report_death(lid, c() + timedelta(minutes=delay), "staff")
        assert r["within"] is ok
    pend = e.pending_claims()
    assert len(pend) == 1 and pend[0]["kind"] == "death"
    e.decide_claim(pend[0]["id"], True, "owner")
    assert e.reliability(a) == 1.0          # in-window death is not held against the butcher
    assert {s["name"]: s for s in e.scorecard()}["B0"]["deaths"] == 1


def test_attendance_window_late_strike():
    e, c, (a, _, _) = setup()
    lid = new_lot(e, c)
    e.place_bid(lid, a, 24)
    c.adv(hours=2)
    e.close_lot(lid)
    e.confirm_award(lid, a)
    c.adv(hours=2, minutes=30)              # agreed max is 2 h
    assert e.overdue_pickups()
    assert e.mark_picked(lid, 500, 12000, "staff")["late"]


def test_tracking_arrival_return_and_slaughter():
    c = Clock()
    e = Engine(cfg=dict(ref_price_kg=25, farms=[("khlot", 35.10, -6.10)], abattoirs=[("larache", 35.19, -6.15)]),
               clock=c)
    ids = []
    for k in range(2):
        bid, code = e.add_butcher(f"B{k}")
        e.link_butcher(code, 100 + k)
        e.deposit_add(bid, 1_000_000, "test", "owner")
        ids.append(bid)
    a, b = ids
    # trip 1: arrives (geofence), leaves, slaughtered at the abattoir
    lid = new_lot(e, c)
    e.place_bid(lid, a, 24)
    c.adv(hours=2)
    e.close_lot(lid)
    e.confirm_award(lid, a)
    assert e.add_ping(100, 35.20, -6.20, True)[1] is None          # on the road
    c.adv(minutes=40)
    assert e.add_ping(100, 35.101, -6.101, True)[1] == "arrived"   # inside 400 m
    c.adv(minutes=30)
    e.mark_picked(lid, 500, 12000, "staff")
    c.adv(minutes=30)
    e.add_ping(100, 35.19, -6.15, True)
    r = e.mark_slaughtered(lid, "butcher")
    assert r["place"].startswith("larache")
    assert e.tracking_award(100) is None and e.add_ping(100, 1, 1, True) == (None, None)
    # trip 2: no sharing after exit, death -> flagged; carcass back -> returned
    l2 = new_lot(e, c)
    e.place_bid(l2, b, 24)
    c.adv(hours=2)
    e.close_lot(l2)
    e.confirm_award(l2, b)
    c.adv(minutes=25)
    gaps = e.tracking_gaps()
    assert gaps and gaps[0][1] is True                            # never started
    e.mark_picked(l2, 500, 12000, "staff")
    d = e.report_death(l2, c() + timedelta(minutes=30), "staff")
    assert d["within"] and d["positions"] == 0
    assert any("no location shared" in f for f in e.flags())
    assert e.add_ping(101, 35.1001, -6.1001, True)[1] == "returned"
    s = e.track_summary(lid)
    assert s["points"] == 3 and s["url"].startswith("https://www.google.com/maps/dir/")
    assert {x["name"]: x for x in e.scorecard()}["B0"]["tracked_pct"] == 100


def test_death_refund_refused_without_tracking_when_required():
    e, c, (a, _, _) = setup()
    e.cfg["death_needs_track"] = True
    lid = new_lot(e, c)
    e.place_bid(lid, a, 24)
    c.adv(hours=2)
    e.close_lot(lid)
    e.confirm_award(lid, a)
    e.mark_picked(lid, 500, 12000, "staff")
    assert e.report_death(lid, c() + timedelta(minutes=20), "staff")["within"] is False


def test_butcher_assigns_driver_who_must_share_location():
    c = Clock()
    e = Engine(cfg=dict(ref_price_kg=25, farms=[("khlot", 35.10, -6.10)]), clock=c)
    a, code = e.add_butcher("Boss")
    e.link_butcher(code, 100)
    e.deposit_add(a, 50000, "cash", "owner")
    with pytest.raises(RuleError):
        e.add_driver(a, "Said", "0611")               # CIN is mandatory
    did, dcode = e.add_driver(a, "Said", "0611", cin="k 123456", plate="8724-a-60")
    assert e.driver(did)["cin"] == "K123456"
    assert e.link_driver(dcode, 100) is None          # a butcher can't also be a driver
    assert e.link_driver(dcode, 200)["name"] == "Said"
    other, oc = e.add_butcher("Other")
    e.link_butcher(oc, 300)
    lid = new_lot(e, c)
    e.place_bid(lid, a, 24)
    c.adv(hours=2)
    e.close_lot(lid)
    with pytest.raises(RuleError):
        e.assign_pickup(lid, a, did)                  # must confirm first
    e.confirm_award(lid, a)
    od, oc2 = e.add_driver(other, "X", cin="AB1234")
    e.link_driver(oc2, 400)
    with pytest.raises(RuleError):
        e.assign_pickup(lid, a, od)                   # not his driver
    aw = e.assign_pickup(lid, a, did)
    assert aw["tracker_tg"] == 200 and e.carrier(aw)[0] == "Said"
    assert e.carrier_id(aw)["cin"] == "K123456" and e.carrier_id(aw)["plate"] == "8724-A-60"
    assert e.add_ping(100, 35.101, -6.101, True) == (None, None)   # butcher's own phone no longer counts
    assert e.add_ping(200, 35.101, -6.101, True)[1] == "arrived"
    c.adv(minutes=10)
    assert not e.tracking_gaps()
    c.adv(minutes=15)
    assert e.tracking_gaps()[0][0]["tracker_tg"] == 200


def test_guarantee_deposit_limits_bids_awards_and_loading():
    c = Clock()
    e = Engine(cfg=dict(ref_price_kg=20), clock=c)
    a, ca = e.add_butcher("A", cin="K11111")
    b, cb = e.add_butcher("B")
    e.link_butcher(ca, 1)
    e.link_butcher(cb, 2)
    e.deposit_add(a, 13000, "cheque", "owner")
    e.deposit_add(b, 30000, "cash", "owner")
    l1 = new_lot(e, c, w=500)                 # value = rate x 500
    with pytest.raises(RuleError):
        e.place_bid(l1, a, 27)                # 13 500 > 13 000 credit
    assert e.max_rate(a, e.lot(l1)) == 26
    e.place_bid(l1, a, 26)                    # 13 000 ok
    l2 = new_lot(e, c, w=500)
    e.place_bid(l2, a, 25)                    # still ok: nothing won yet
    e.place_bid(l2, b, 24)
    c.adv(hours=2)
    assert e.close_lot(l1)["award"]["butcher_id"] == a
    r2 = e.close_lot(l2)                      # A's credit is now used by lot 1 -> goes to B
    assert r2["award"]["butcher_id"] == b and not r2["ranking"][0]["covered"]
    e.confirm_award(l1, a)
    w = e.weigh(l1, 540)                      # heavier than estimated: 14 040 > 13 000
    assert not w["ok"] and w["short"] == 1040
    with pytest.raises(RuleError):
        e.mark_picked(l1, 540, 14040, "staff")
    e.allow_over_credit(l1, "owner", "paid cash in full")
    e.mark_picked(l1, 540, 13000, "staff")    # 1 040 short -> receivable
    assert e.unpaid(a) == 1040 and e.available(a) == 11960
    e.add_payment(l1, 1040, "staff")
    assert e.unpaid(a) == 0 and e.available(a) == 13000


def test_credit_drop_after_win_alert_topup_or_cancel():
    c = Clock()
    e = Engine(cfg=dict(ref_price_kg=20), clock=c)
    a, ca = e.add_butcher("A")
    b, cb = e.add_butcher("B")
    e.link_butcher(ca, 1)
    e.link_butcher(cb, 2)
    e.deposit_add(a, 12000, "cash", "owner")
    e.deposit_add(b, 50000, "cash", "owner")
    lid = new_lot(e, c, w=500)
    e.place_bid(lid, a, 24)                   # 12 000, exactly covered
    e.place_bid(lid, b, 23)
    c.adv(hours=2)
    e.close_lot(lid)
    e.confirm_award(lid, a)
    assert e.check_credit() == []
    e.deposit_add(a, -2000, "used for old debt", "owner")
    ev = e.check_credit()
    assert ev[0][0] == "short" and ev[0][2] == 2000
    assert ev[0][1]["topup_by"] == ev[0][1]["pickup_by"]   # deadline = pickup time
    assert e.check_credit() == []             # no repeat alert
    e.deposit_add(a, 2000, "top-up", "staff")
    assert e.check_credit()[0][0] == "covered"
    w = e.weigh(lid, 560)                     # heavier: 13 440 > 12 000
    assert not w["ok"]
    ev = e.check_credit()
    assert ev[0][2] == 1440
    c.adv(hours=3)                            # deadline passes without top-up
    (aw, nxt, _), = e.expired_topups()
    assert aw["butcher_id"] == a and nxt["butcher_id"] == b
    assert e.strike_points(a) == 1


def test_staff_roles_vet_gate_cash_ledger_and_exit():
    c = Clock()
    e = Engine(cfg=dict(ref_price_kg=20), clock=c)
    sid, code = e.add_staff("cashier", "Omar Radi")
    e.link_staff(code, 501)
    vid, vcode = e.add_staff("vet", "Dr Ben Fettah")
    e.link_staff(vcode, 502)
    gid, gcode = e.add_staff("guard", "Gate Khlot", "khlot")
    e.link_staff(gcode, 503)
    with pytest.raises(RuleError):
        e.add_staff("boss", "X")
    assert e.staff_tg(("guard",), farm="khlot") == {503} and e.staff_tg(("guard",), farm="bergha") == set()
    a, ca = e.add_butcher("A")
    e.link_butcher(ca, 1)
    assert e.link_staff(e.add_staff("cashier", "dup")[1], 1) is None   # a butcher can't be staff
    e.deposit_add(a, 30000, "cash at office", "tg:501")
    # manager posts -> waits for vet -> bidding time starts at approval
    lid = e.create_lot("T1", "lame", 500, c() + timedelta(minutes=60), 2, [("photo", "x")], "tg:9", farm="khlot",
                       needs_vet=True)
    with pytest.raises(RuleError):
        e.place_bid(lid, a, 24)
    c.adv(minutes=25)
    assert e.vet_overdue()[0]["id"] == lid
    e.vet_decide(lid, True, "tg:502")
    assert e.dt(e.lot(lid)["bid_deadline"]) == c() + timedelta(minutes=60)
    e.place_bid(lid, a, 24)
    c.adv(minutes=61)
    e.close_lot(lid)
    e.confirm_award(lid, a)
    e.mark_picked(lid, 500, 11000, "tg:501", ticket="570")
    e.attach_ticket(lid, "photo1", "tg:501")
    c.adv(minutes=10)
    ex = e.guard_exit(lid, "tg:503")
    assert ex["exit_at"] == ex["guard_exit"]                     # death window counts from real exit
    e.add_payment(lid, 1000, "tg:501")
    e.bank(501, 40000, "BMCE 123", "tg:supervisor")
    rep = e.cash_report()
    omar = rep["people"][501]
    assert omar["sale"] == 11000 and omar["deposit"] == 30000 and omar["balance"] == 1000 and omar["on_hand"] == 2000
    assert rep["cows"] == 1 and rep["no_ticket"] == [] and rep["no_exit"] == []
    d = e.report_death(lid, c() + timedelta(minutes=20), "tg:501")
    cl = e.vet_check_claim(d["claim_id"], True, "carcass seen, bloat", "tg:502")
    assert cl["vet_status"] == "ok"
    # vet refusal
    l2 = e.create_lot("T2", "x", 500, c() + timedelta(minutes=30), 2, [("photo", "x")], "tg:9", needs_vet=True)
    assert e.vet_decide(l2, False, "tg:502", "under antibiotic withdrawal")["status"] == "rejected"


def test_butcher_seizure_claim_with_evidence():
    e, c, (a, b, _) = setup()
    lid = new_lot(e, c)
    e.place_bid(lid, a, 24)
    c.adv(hours=2)
    e.close_lot(lid)
    e.confirm_award(lid, a)
    e.mark_picked(lid, 500, 12000, "staff")
    with pytest.raises(RuleError):
        e.add_butcher_claim(lid, b, "seizure", 1000, "liver", "butcher:b")     # not his cow
    with pytest.raises(RuleError):
        e.add_butcher_claim(lid, a, "seizure", 50000, "all", "butcher:a")      # more than paid
    cid = e.add_butcher_claim(lid, a, "seizure", 2500, "foie + poumons saisis", "tg:1000")
    e.add_claim_media(cid, "photo", "P1", "tg:1000")
    e.add_claim_media(cid, "document", "CERT", "tg:1000")
    assert [m["kind"] for m in e.claim_media(cid)] == ["photo", "document"]
    e.vet_check_claim(cid, True, "certificate matches", "tg:vet")
    e.decide_claim(cid, True, "owner")
    assert e.reliability(a) == 1.0          # vet-confirmed seizure is not held against him
    assert {s["name"]: s for s in e.scorecard()}["B0"]["seizures"] == 1
    c.adv(hours=49)
    with pytest.raises(RuleError):
        e.add_butcher_claim(lid, a, "seizure", 100, "late", "tg:1000")

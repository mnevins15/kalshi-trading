"""One order that the exchange lists twice: in its live list and in its archive. Kalshi documents that overlap ("a record can
appear in both"), and nothing says that the two copies are written alike. Its fee is the case that matters: one contract at
$0.15 costs 0.008925 before the rounding and 0.0090 after it, and Kalshi does not say which of its records show which.

A copy is held against the order's fills, never against the other copy, wherever the two may rightly differ. What these
tests hold: a correct Stage B proof is not called invalid for it by any of the commands that judge one; a copy that is
only behind concludes nothing; and everything that cannot be a rounding is a contradiction as before. Every request goes to
the strict stand-in exchange; the fees, the order and the fills are made up."""
from __future__ import annotations

import gc
import json
from decimal import Decimal as D

import pytest

from test_prodcheck_review import Host
from kalshi_trading import kalshi_client as kc
from kalshi_trading import ledger as L
from kalshi_trading.modes import pilot_recovery, prodcheck
from kalshi_trading.modes import stage_b_recovery as rec


def proven(tmp_path, monkeypatch, *, count="1", depth=None, **venue):
    """A migrated server whose Stage B filled at $0.15 and is proven, fees in a direct member's unit ($0.0001)."""
    h = Host(tmp_path, monkeypatch)
    h.k.fee_step = D("0.0001")
    h.k.asks[h.T] = depth or [(D("0.15"), D("5"))]
    for k, v in venue.items():
        setattr(h.k, k, v)
    h.switch(True)
    h.on()
    h.stops(False)
    rc, p = h.preview_now("0.15", count=count)
    assert rc == 0, p
    h.executed = h.execute("kt-exec", p["approval_phrase"])
    h.stops(True)
    h.off()
    h.switch(False)
    return h


def twice(h, route, **changes):
    """Every record of the order is in both tiers; `route`'s copies read so."""
    h.k.archived[h.k.orders[-1]["order_id"]] = "both"
    h.k.view = lambda r, rows: [dict(x, **{k: v for k, v in changes.items()}) for x in rows] if r == route else rows


def stands(h) -> dict:
    gc.collect()
    led = L.Ledger(str(h.new_db), readonly=True)
    try:
        return dict(halted=bool(led.halted()), passed=bool(prodcheck.stage_b_passed(led)), invalid=rec.current_invalidation(led) is not None)
    finally:
        led.close()


SOUND = dict(halted=False, passed=True, invalid=False)


def recheck(h):
    """The owner's command: (exit code, its verdict, why)."""
    rc, out, err = h.run("kt-exec", "prodcheck", "recheck")
    d = json.loads(out[out.index("{"):out.rindex("}") + 1])
    return rc, d["verdict"], " ".join(d["material"] + d["incomplete"])


def pilots(h) -> str:
    gc.collect()
    try:
        return prodcheck.recheck_before_pilot(h.connect("prod"), str(h.new_dir), moment="preview")["verdict"]
    except prodcheck.CheckRefused as e:
        return str(e)


ORDERS = ("/portfolio/orders", "/historical/orders")
FILLS = ("/portfolio/fills", "/historical/fills")


@pytest.mark.parametrize("route, changes", [(r, c) for r in ORDERS for c in (dict(taker_fees_dollars="0.008925"), dict(taker_fees_dollars=None),
                                                                            dict(taker_fill_cost_dollars=None))]
                         + [(r, dict(fee_cost="0.008925")) for r in FILLS])
def test_a_fee_that_one_list_shows_before_its_rounding_leaves_the_proof_valid(tmp_path, monkeypatch, route, changes):
    """For the owner's recheck and for the pilot's own check alike, and again when only the archive has the order."""
    h = proven(tmp_path, monkeypatch)
    assert h.executed[0] == 0 and (h.k.orders[-1]["taker_fees_dollars"], h.k.fills[-1]["fee_cost"]) == ("0.0090", "0.0090")
    twice(h, route, **changes)
    assert recheck(h)[:2] == (0, "valid") and pilots(h) == "valid" and stands(h) == SOUND
    h.k.archived[h.k.orders[-1]["order_id"]] = "archive"
    assert recheck(h)[:2] == (0, "valid") and stands(h) == SOUND


@pytest.mark.parametrize("route, changes, says", [(r, dict(taker_fees_dollars="0.0000"), "its other copy agrees with them") for r in ORDERS]
                         + [(r, dict(taker_fill_cost_dollars="0.1400"), "its other copy agrees with them") for r in ORDERS]
                         + [(r, dict(fee_cost="0.0000"), "shows its fee in one list and none in the other: one of them is behind") for r in FILLS])
def test_a_copy_that_is_behind_its_other_one_concludes_nothing(tmp_path, monkeypatch, route, changes, says):
    """No verdict against the proof and none for it: the pilot is refused, and the next reading decides."""
    h = proven(tmp_path, monkeypatch)
    twice(h, route, **changes)
    rc, verdict, why = recheck(h)
    assert (rc, verdict) == (1, "incomplete") and says in why and "is incomplete" in pilots(h) and stands(h) == SOUND
    h.k.view = None
    assert recheck(h)[:2] == (0, "valid") and pilots(h) == "valid"


@pytest.mark.parametrize("route, changes, says", [
    ("/historical/orders", dict(fill_count_fp="0.00"), "differs between the live list and the archive: its filled is not the same"),
    ("/historical/orders", dict(yes_price_dollars="0.1400"), "its yes_price is not the same"),
    ("/portfolio/orders", dict(outcome_side="no"), "its side is not the same"),
    ("/historical/orders", dict(type="market"), "type market"),
    ("/portfolio/orders", dict(type="market"), "type market"),
    ("/historical/fills", dict(yes_price_dollars="0.1400"), "its paid is not the same"),
    ("/historical/fills", dict(fee_cost="0.0189"), "its fee reads 0.0090 and 0.0189"),
    ("/portfolio/fills", dict(count_fp="2.00"), "its count is not the same"),
])
def test_what_no_rounding_explains_is_a_contradiction_as_before(tmp_path, monkeypatch, route, changes, says):
    h = proven(tmp_path, monkeypatch)
    twice(h, route, **changes)
    rc, verdict, why = recheck(h)
    assert (rc, verdict) == (1, "invalid") and says in why and stands(h) == dict(halted=True, passed=False, invalid=True)


NEVER = "was listed twice and its"                       # of what never changes
MOVED = "the list changed while it was read"


@pytest.mark.parametrize("route, changes, verdict, says", [
    *[(r, c, "invalid", NEVER) for r in ORDERS for c in (dict(client_order_id="another"), dict(yes_price_dollars="0.1400"), dict(initial_count_fp="2.00"),
                                                         dict(outcome_side="no"), dict(subaccount_number=1))],
    *[(r, c, "invalid", NEVER) for r in FILLS for c in (dict(yes_price_dollars="0.1400"), dict(count_fp="2.00"))],
    *[(r, c, "incomplete", MOVED) for r in ORDERS for c in (dict(fill_count_fp="0.00"), dict(status="canceled"))],
    *[(r, dict(fee_cost="0.0000"), "incomplete", MOVED) for r in FILLS]])
def test_two_unlike_copies_in_one_list_are_a_list_that_moved_only_in_what_can_move(tmp_path, monkeypatch, route, changes, verdict, says):
    """An order's filled count, its status and a fee may have changed between two pages. Its price, size and id never do."""
    h = proven(tmp_path, monkeypatch)
    if route.startswith("/historical"):
        h.k.archived[h.k.orders[-1]["order_id"]] = "archive"
    h.k.view = lambda r, rows: rows + [dict(x, **changes) for x in rows] if r == route else rows
    rc, got, why = recheck(h)
    assert (rc, got) == (1, verdict) and says in why and stands(h) == (SOUND if verdict == "incomplete" else dict(halted=True, passed=False, invalid=True))


@pytest.mark.parametrize("route, changes, verdict, says", [
    *[(r, dict(subaccount_number=1), "invalid", "states subaccount 1") for r in FILLS],
    *[(r, dict(market_ticker="KXOTHER-27JAN01-T9"), "invalid", "names two markets") for r in FILLS],
    *[(r, dict(subaccount_number="abc"), "incomplete", "unreadable subaccount_number") for r in FILLS],
    *[(r, dict(remaining_count_fp=n), "incomplete", why) for r in ORDERS for n, why in (("1.00", "its own counts do not agree"), ("-1.00", "its own counts do not agree"),
                                                                                       ("abc", "remaining_count_fp is not a number"))],
    *[(r, c, "valid", "") for r in FILLS for c in (dict(subaccount_number=0, market_ticker="KXHIGHNY-27JAN01-T50"), dict(side="no", action="sell"))],
    *[(r, c, "valid", "") for r in ORDERS for c in (dict(side="no", action="sell"), dict(remaining_count_fp=None), dict(taker_fees_dollars=None, taker_fill_cost_dollars=None))]])
def test_what_a_record_states_of_itself_is_held_against_the_order(tmp_path, monkeypatch, route, changes, verdict, says):
    """In either list, and alone. The deprecated `side` and `action` are not held against `outcome_side`: how Kalshi fills them for an
    order of the present form is not stated. What a record leaves out is no contradiction where the other records state it."""
    h = proven(tmp_path, monkeypatch)
    twice(h, route, **changes)
    rc, got, why = recheck(h)
    assert (rc, got) == (0 if verdict == "valid" else 1, verdict) and says in why
    assert stands(h) == (dict(halted=True, passed=False, invalid=True) if verdict == "invalid" else SOUND)


def test_a_fill_that_the_archive_gives_to_another_order_too_is_a_contradiction(tmp_path, monkeypatch):
    """The archive's fills cannot be asked for by order, so other orders' are passed over, but not one with this fill's own id."""
    h = proven(tmp_path, monkeypatch)
    other = dict(h.k.fills[-1], order_id="ord-other")
    h.k.view = lambda r, rows: [dict(other, fill_id="fill-other")] if r == "/historical/fills" else rows
    assert recheck(h)[:2] == (0, "valid")
    h.k.view = lambda r, rows: [other] if r == "/historical/fills" else rows
    rc, verdict, why = recheck(h)
    assert (rc, verdict) == (1, "invalid") and "and, in the archive, for another one too" in why


def test_a_record_without_an_outcome_side_is_read_by_the_two_deprecated_fields():
    """"buy-yes and sell-no produce 'yes'; buy-no and sell-yes produce 'no'" (documented)."""
    fill = dict(fill_id="f", order_id="o", ticker="T", count_fp="1.00", fee_cost="0.0100", yes_price_dollars="0.1500", no_price_dollars="0.8500")
    for side, action, outcome in (("yes", "buy", "yes"), ("no", "sell", "yes"), ("no", "buy", "no"), ("yes", "sell", "no"), ("yes", None, "yes")):
        assert rec.parse_fill(dict(fill, side=side, action=action), "live").side == outcome
        assert rec.parse_fill(dict(fill, side=side, action=action, outcome_side="yes"), "live").side == "yes"


def test_both_copies_against_the_fills_is_the_order_against_its_own_record(tmp_path, monkeypatch):
    """Each copy is judged by itself, and here none agrees: the two saying the same thing makes it no less a contradiction."""
    h = proven(tmp_path, monkeypatch)
    h.k.archived[h.k.orders[-1]["order_id"]] = "both"
    h.k.view = lambda r, rows: [dict(x, taker_fees_dollars="0.0200") for x in rows] if r in ORDERS else rows
    rc, verdict, why = recheck(h)
    assert verdict == "invalid" and "now reports fees of 0.0200; the record holds 0.0090" in why


def test_several_fills_may_each_be_rounded_and_no_more_than_that(tmp_path, monkeypatch):
    """Two fills: each copy may be off by less than a unit, and the order's total by less than one for each of them."""
    h = proven(tmp_path, monkeypatch, count="2", depth=[(D("0.14"), D("1")), (D("0.15"), D("1"))])
    fees = [D(f["fee_cost"]) for f in h.k.fills[-2:]]
    exact = [D("0.07") * p * (1 - p) for p in (D("0.14"), D("0.15"))]
    assert all(0 <= f - e < D("0.0001") for f, e in zip(fees, exact))
    h.k.archived[h.k.orders[-1]["order_id"]] = "both"
    by_price = {"0.1400": exact[0], "0.1500": exact[1]}
    h.k.view = lambda r, rows: ([dict(x, fee_cost=str(by_price[x["yes_price_dollars"]])) for x in rows] if r == "/historical/fills" else
                                [dict(x, taker_fees_dollars=str(sum(exact))) for x in rows] if r == "/historical/orders" else rows)
    assert recheck(h)[:2] == (0, "valid") and pilots(h) == "valid"
    h.k.view = lambda r, rows: [dict(x, taker_fees_dollars=str(sum(fees) - D("0.0002"))) for x in rows] if r == "/historical/orders" else rows
    assert recheck(h)[:2] == (1, "incomplete") and stands(h) == SOUND          # two units: no rounding of two fills, and only one copy says it


@pytest.mark.parametrize("apart, verdict", [("0.000099", "valid"), ("-0.000099", "valid"), ("0.0001", "invalid"), ("-0.0001", "invalid")])
def test_the_fee_of_one_of_two_fills_may_be_off_by_less_than_a_unit(tmp_path, monkeypatch, apart, verdict):
    """What the order gives back to one fill is a whole unit at the most, and its own rounding up is less than one."""
    h = proven(tmp_path, monkeypatch, count="2", depth=[(D("0.14"), D("1")), (D("0.15"), D("1"))])
    h.k.archived[h.k.orders[-1]["order_id"]] = "both"
    last = h.k.fills[-1]["fill_id"]
    h.k.view = lambda r, rows: [dict(x, fee_cost=str(D(x["fee_cost"]) + D(apart))) if x["fill_id"] == last else x for x in rows] if r == "/historical/fills" else rows
    assert recheck(h)[1] == verdict


def test_from_three_fills_on_more_than_one_unit_can_come_back_at_once():
    """Kalshi's rule reckoned for an order whose first fills owe less than a unit: what is due back to them is held until a fill
    that owes enough ("capped so the fill's net fee cannot be negative"). The fee before the rounding and after it, of the same fill."""
    unit, kept, sides = D("0.0001"), D(0), []
    for trade, rounding in ((D("0.000001"), D("0.000098")), (D("0.000001"), D("0.000098")), (D("0.000001"), D("0.000098")), (D("0.008901"), D("0.000099"))):
        kept, gross = kept + rounding, trade + rounding
        back = min(kept // unit, gross // unit) * unit
        kept -= back
        sides.append((trade, gross - back))
    assert [abs(a - b) for a, b in sides] == [D("0.000098")] * 3 + [D("0.000201")]
    row = lambda i, fee, tier: rec.VenueFill(f"f{i}", "o", "T", "yes", D("0.01"), D("0.15"), fee, None, tier, {})  # noqa: E731
    fills = [rec.joined(row(i, a, "live"), row(i, b, "archive"), rec.FILL_FIELDS, "x") for i, (a, b) in enumerate(sides)]
    assert [f.fee for f in rec.one_fee(fills)] == [max(a, b) for a, b in sides]


@pytest.mark.parametrize("fee", ["0.0090", "0.008925"])
def test_an_order_whose_answer_was_lost_is_closed_from_two_copies_as_from_one(tmp_path, monkeypatch, fee):
    """`prodcheck recover` offers the same end and the same proof, and charges the larger of the two figures."""
    h = Host(tmp_path, monkeypatch)
    h.k.fee_step = D("0.0001")
    h.k.asks[h.T] = [(D("0.15"), D("5"))]
    h.k.lose_ack_after_create = True
    h.k.faults[("*", "GET", "/portfolio/fills")] = 503
    assert h.attempt("0.15")[0] != 0
    h.k.faults.clear()
    twice(h, "/historical/orders", taker_fees_dollars=fee)
    rc, out, err = h.run("kt-exec", "prodcheck", "recover")
    d = json.loads(out[out.index("{"):out.rindex("}") + 1])
    assert d["to_apply"], out + err
    gc.collect()
    led = L.Ledger(str(h.new_db), writer=True)
    try:
        look = rec.inspect(h.connect("prod"), led)
        assert (look.after["status"], D(look.after["actual_fee"]), D(look.after["charged"])) == (L.FILLED, D("0.0090"), D("0.1590"))
        assert look.proof and not look.contradiction
        rec.apply(h.connect("prod"), led, plan=look.code, by="test")
        assert rec.proof(led)["proven"] and led.halted() and not prodcheck.stage_b_passed(led)   # the halt is the owner's to clear
        assert [D(i["charged"]) for i in led.intents()] == [D("0.1590")]
    finally:
        led.close()


def test_reinstating_reads_two_copies_of_one_order_as_one(tmp_path, monkeypatch):
    """An invalidation that an earlier build made of such a pair (this one makes none) can be reviewed and taken back while
    both copies are still listed: the order's records agree with each other, whichever way each was rounded."""
    h = proven(tmp_path, monkeypatch)
    twice(h, "/historical/orders", taker_fees_dollars="0.008925")
    h.write(lambda led: rec.invalidate(led, ["made up by this test"], {}, by="test"))
    assert stands(h) == dict(halted=True, passed=False, invalid=True)
    rc, verdict, _ = recheck(h)
    assert (rc, verdict) == (1, "invalid")                                                     # it stands until the owner takes it back
    gc.collect()
    led = L.Ledger(str(h.new_db), readonly=True)
    try:
        r = rec.review(h.connect("prod"), led)
        assert r["cannot_reinstate"] == [] and r["plan"]["fee"] == "0.0090" and r["plan"]["add_fills"] == []
    finally:
        led.close()


def test_the_pilots_recovery_judges_two_copies_by_the_same_functions(tmp_path, monkeypatch):
    """`pilot_recovery.read` joins with `joined` and `one_fee` too (its own tests hold the rest: tests/test_pilot_recovery.py)."""
    h = proven(tmp_path, monkeypatch)
    api = lambda: kc.RecoveryClient(h.connect("prod"))  # noqa: E731
    for route in FILLS:                                     # the larger of the two fees, whichever list shows it
        twice(h, route, fee_cost="0.008925")
        got = pilot_recovery.read(api(), h.T)
        assert [(f.fee, len(f.also)) for f in got.fills.values()] == [(D("0.0090"), 1)]
    twice(h, "/historical/fills", fee_cost="0.0000")
    with pytest.raises(rec.Incomplete, match="one of them is behind"):
        pilot_recovery.read(api(), h.T)
    twice(h, "/historical/fills", subaccount_number=1)      # and a fill of another subaccount is refused where it is judged
    got = pilot_recovery.read(api(), h.T)
    with pytest.raises(rec.Inconsistent, match="states subaccount 1"):
        rec.check_fills(list(got.fills.values()), *got.orders.values(), dict(economic_limit="0.15", ticker=h.T, side="yes", intent_id="i"), [])

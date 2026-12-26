"""An invented options provider, equivalent to the venue's own trade objects, through the existing interface: the live
record (`option_record.Record`), its hand-over, and the ten columns the frozen rule reads (`sources.deribit_trade_row`,
`e018.options.COLS`). Prompt 23, section 3; the one-page specification is docs/OPTIONS_PROVIDER_MINIMUM.md.

Every payload below is INVENTED and modelled on no real distributor's API. It differs from the venue's documented
trade object only in the ways a licensed distributor might: field names, units, how numbers are written, the spelling
of an instrument, and how a block trade is marked. `to_venue_form` is the smallest change such a distributor would
need, written here for the invented shape only. Nothing is opened, and no source module names a provider."""
import math
from decimal import Decimal

import pytest
from test_option_record import MIN, START, T0, trade

from kalshi_trading import option_record as orec
from kalshi_trading.strategy_a import sources

MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
BLOCK_KEYS = ("trade_id", "rfq_id", "delayed")


def provided(ts, n, *, expiry="2027-02-26", strike="90000", right="C", iv="0.525", index="97012.5", size="0.1", side="B",
             premium="0.0525", block=None):
    """One trade as the invented provider sends it: exchange time in ms, the venue's trade id and per-instrument sequence,
    iv as a FRACTION written as decimal text, sizes and prices as decimal text, the side as B or S, and an explicit
    block marker on every trade."""
    return {"exchange_time_ms": ts, "exchange_trade_id": str(20_000_000 + n), "instrument_seq": n, "underlying": "BTC",
            "expiry": expiry, "strike": strike, "right": right, "iv_fraction": iv, "index_usd": index, "size_btc": size,
            "aggressor": side, "premium_btc": premium,
            "block": {"trade_id": None, "rfq_id": None, "delayed": False} if block is None else block}


def venue_name(expiry: str, strike: str, right: str) -> str:
    y, m, d = expiry.split("-")
    return f"BTC-{int(d)}{MONTHS[int(m) - 1]}{y[2:]}-{strike}-{right}"     # the spelling the tests take for the venue's


def to_venue_form(p: dict) -> dict:
    """The invented provider's trade as the venue's documented trade object, field for field. Exact: numbers come from
    their decimal text, so a percent is the same float the venue sends. It REFUSES rather than defaults: a field the
    provider left out stays absent, so the record refuses the trade, and a trade without its explicit block marker is
    not mapped at all, because an absent block id would make a block trade a screen trade."""
    b = p.get("block")
    if not isinstance(b, dict) or any(k not in b for k in BLOCK_KEYS):
        raise ValueError("no explicit block marker on this trade: not mapped (an absent block id would make it a screen trade)")
    out = {}
    plain = {"exchange_time_ms": "timestamp", "exchange_trade_id": "trade_id", "instrument_seq": "trade_seq"}
    for k, v in plain.items():
        if k in p:
            out[v] = p[k]
    if all(k in p for k in ("expiry", "strike", "right")) and p.get("underlying") == "BTC":
        out["instrument_name"] = venue_name(p["expiry"], p["strike"], p["right"])
    if "iv_fraction" in p:
        out["iv"] = float(Decimal(p["iv_fraction"]) * 100)                 # 0.525 -> 52.5 exactly; never recomputed
    for k, v in {"index_usd": "index_price", "size_btc": "amount", "premium_btc": "price"}.items():
        if k in p:
            out[v] = float(Decimal(p[k]))
    if "aggressor" in p:
        out["direction"] = {"B": "buy", "S": "sell"}.get(p["aggressor"], p["aggressor"])
    if b["trade_id"] is not None:
        out["block_trade_id"] = b["trade_id"]
    if b["rfq_id"] is not None:
        out["block_rfq_id"] = b["rfq_id"]
    if b["delayed"]:
        out["block_delayed"] = True
    return out


def both(n_trades=10):
    """The same invented executions in both forms: two expiries (one with a one-digit day), one block trade."""
    venue, prov = [], []
    for n in range(1, n_trades + 1):
        ts = T0 - 30 * MIN + n * MIN
        expiry, name = ("2027-02-05", "BTC-5FEB27-90000-C") if n % 3 == 0 else ("2027-02-26", "BTC-26FEB27-90000-C")
        blk = {"trade_id": "BLOCK-7", "rfq_id": 41, "delayed": False} if n == 4 else None
        v = trade(ts, n, inst=name, **({"block_trade_id": "BLOCK-7", "block_rfq_id": 41} if n == 4 else {}))
        venue.append(v)
        prov.append(provided(ts, n, expiry=expiry, block=blk))
    return venue, prov


def handed_rows(rows):
    r = orec.Record(START)
    assert r.answer(START, T0 - 6 * MIN, rows, T0 - 5 * MIN - 30_000)
    return r, [sources.deribit_trade_row(t) for t, _ in r.take()]


# ------------------------------------------------------------------------------------------ equivalence
def test_an_equivalent_provider_mapped_field_for_field_hands_the_frozen_rule_the_very_same_rows():
    venue, prov = both()
    mapped = [to_venue_form(p) for p in prov]
    assert [orec.compared(m) for m in mapped] == [orec.compared(v) for v in venue]      # every field the rule or the record compares
    rv, rows_v = handed_rows(venue)
    rp, rows_p = handed_rows(mapped)
    assert rows_p == rows_v and len(rows_v) == 10                                         # the ten columns, value for value
    assert rows_v[3][8:] == ["BLOCK-7", 41] and all(r[8] is None and r[9] is None for i, r in enumerate(rows_v) if i != 3)
    assert {r[7] for r in rows_v} == {sources.deribit_trade_row(venue[2])[7], sources.deribit_trade_row(venue[0])[7]}
    assert rv.health(T0 - 5 * MIN).ok and rp.health(T0 - 5 * MIN).ok and rp.counts == rv.counts
    # one execution once, whichever form brought it: the venue's copy on the stream and the mapped copy in the answer
    r = orec.Record(START)
    r.stream(1, venue, T0 - 6 * MIN)
    assert r.answer(START, T0 - 6 * MIN, mapped, T0 - 5 * MIN - 30_000) and len(r.take()) == 10 and r.open_faults() == []


def test_a_late_block_publication_and_a_late_screen_trade_keep_their_meaning_through_the_mapping():
    venue, prov = both()
    rp, _ = handed_rows([to_venue_form(p) for p in prov])
    late_block = provided(T0 - 25 * MIN + 30_000, 50, block={"trade_id": "BLOCK-9", "rfq_id": 42, "delayed": True})
    late_screen = provided(T0 - 25 * MIN + 40_000, 51)
    assert rp.answer(START, T0 - 2 * MIN, [to_venue_form(p) for p in prov] + [to_venue_form(late_block)], T0 - MIN)
    assert rp.counts["block trades published after their window was confirmed"] == 1
    assert rp.open_faults() == []                                                         # a late block changes no value: not a fault
    rp.stream(2, [to_venue_form(late_screen)], T0 - MIN + 500)                            # a screen trade the record lacks
    assert not rp.health(T0 - MIN + 600).ok                                               # blocks until a clean answer holds it


# ------------------------------------------------------------------------------------------ what a mapping can get wrong
def test_a_scale_change_in_binary_floating_point_or_another_spelling_is_a_conflict_and_exact_text_is_not():
    venue, prov = both(1)
    venue, prov = [dict(venue[0], iv=57.0)], [provided(prov[0]["exchange_time_ms"], 1, iv="0.57")]
    assert orec.compared(to_venue_form(prov[0])) == orec.compared(venue[0])            # exact from the decimal text
    assert 0.57 * 100 == 56.99999999999999 and float(Decimal("0.57") * 100) == 57.0   # the binary product is another value
    careless = dict(to_venue_form(prov[0]), iv=0.57 * 100)
    assert orec.invalid(careless) is None and orec.compared(careless) != orec.compared(venue[0])
    r = orec.Record(START)
    r.stream(1, venue, T0 - 6 * MIN)
    assert r.answer(START, T0 - 6 * MIN, [careless], T0 - 5 * MIN - 30_000)            # one trade with two values: held back
    assert r.take() == [] and "differs from the record" in r.health(T0 - 5 * MIN).reason
    # the fraction passed through unscaled is refused as the wrong units
    assert orec.invalid(dict(to_venue_form(prov[0]), iv=0.57)) == "iv (below 1: a fraction, not percent)"
    # two spellings of one instrument parse to the same expiry, but are two instruments to the record
    other = dict(venue[0], instrument_name="BTC-05FEB27-90000-C")
    assert sources.deribit_trade_row(other)[7] == sources.deribit_trade_row(dict(venue[0], instrument_name="BTC-5FEB27-90000-C"))[7]
    assert orec.compared(other) != orec.compared(dict(venue[0], instrument_name="BTC-5FEB27-90000-C"))


def test_a_field_check_cannot_tell_a_recomputed_iv_or_a_receipt_time_from_the_venue_s_own_only_the_overlap_can():
    venue, prov = both(1)
    recomputed = dict(to_venue_form(prov[0]), iv=52.4)                                   # a distributor's own model value
    restamped = dict(to_venue_form(prov[0]), timestamp=venue[0]["timestamp"] + 180)      # its receipt time, not the exchange's
    for wrong in (recomputed, restamped):
        assert orec.invalid(wrong) is None                                                # valid as a row
        assert orec.compared(wrong) != orec.compared(venue[0])                            # different to the overlapping capture
    assert math.isclose(recomputed["iv"], venue[0]["iv"], rel_tol=0.01)                   # however close


@pytest.mark.parametrize("left_out, field", [
    ("exchange_time_ms", "timestamp"), ("exchange_trade_id", "trade_id"), ("instrument_seq", "trade_seq"),
    ("iv_fraction", "iv"), ("index_usd", "index_price"), ("size_btc", "amount"), ("aggressor", "direction"),
    ("expiry", "instrument_name"), ("strike", "instrument_name"), ("right", "instrument_name"),
])
def test_each_missing_field_blocks_the_input_and_nothing_stands_in_its_place(left_out, field):
    _venue, prov = both()
    rows = [to_venue_form(p) for p in prov]
    rows[5] = to_venue_form({k: v for k, v in prov[5].items() if k != left_out})
    assert orec.invalid(rows[5]) is not None and orec.invalid(rows[5]).startswith(field)
    r = orec.Record(START)
    assert not r.answer(START, T0 - 6 * MIN, rows, T0 - 5 * MIN - 30_000)              # not clean: none of it joins the record
    h = r.health(T0 - 5 * MIN)
    assert not h.ok and r.take() == []
    assert "realized" not in str(orec.invalid(rows[5]))


@pytest.mark.parametrize("block", [None, {}, {"trade_id": None, "rfq_id": None}, "no"])
def test_a_trade_without_an_explicit_block_marker_is_not_mapped_at_all(block):
    p = provided(T0 - 10 * MIN, 1)
    if block is None:
        del p["block"]
    else:
        p["block"] = block
    with pytest.raises(ValueError, match="no explicit block marker"):
        to_venue_form(p)


def test_no_source_module_names_a_provider_and_the_interface_is_the_record_and_the_ten_columns():
    import pathlib
    root = pathlib.Path(orec.__file__).parent
    src = "\n".join(p.read_text() for p in root.rglob("*.py"))
    assert "to_venue_form" not in src and "exchange_trade_id" not in src and "iv_fraction" not in src
    assert orec.COMPARED[:3] == ("timestamp", "trade_seq", "instrument_name")
    assert len(sources.deribit_trade_row(trade(T0 - 10 * MIN, 1))) == 10

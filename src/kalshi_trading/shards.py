"""One exchange shard, looked at before anything is approved, reserved or armed: does it take orders, and is the money
for them on it? One rule, for Stage B (`modes/prodcheck.py`) and for the BTC pilot (`modes/pilot.py`).

THE MONEY. Kalshi keeps an account's money per exchange shard, and an order sent through the API "is not funded from your
other balances: its subaccount must already hold enough on the market's shard, or the order is rejected"
(docs/KALSHI_API_NOTES.md, "Exchange shards"). So the balance of the whole account says nothing about one market.

WHETHER IT TAKES ORDERS. A market's own `status` comes from a copy that "can lag the exchange by a few seconds", and a
pause of the exchange is another thing than a pause of a market: an order sent in one is refused with a 409, which this
engine takes as unknown (docs/KALSHI_API_NOTES.md, "Market status"). So the exchange's own status is asked as well.

Nothing is guessed: a shard the exchange's answers do not tell, a status or a balance that cannot be read, or one that
only one of an answer's two statements covers (`KalshiClient.get_balance`) all refuse. The data key reads both, the balance
for subaccount 0 and in dollars; this engine never moves money between shards."""
from __future__ import annotations

from decimal import Decimal

from .engine import NotYet
from .exchange import ExchangeError, RateLimited


class NotReady(Exception):
    """The market's shard is not shown to take orders, or the money on it to be enough: why, in plain words."""


def of(m) -> int:
    """The shard market `m` trades on, as the exchange's own answers tell it (`kalshi_client._shard`)."""
    shard = getattr(m, "exchange_index", None)
    if type(shard) is not int:
        raise NotReady("the exchange shard this market trades on could not be told from the exchange's answers "
                       f"(exchange_index: {getattr(m, 'shard_note', '') or 'not shown'}). An order sent through the API is paid "
                       "only from the market's own shard, so without it the money there cannot be checked, and this "
                       "is refused")
    return shard


def _flags(row) -> tuple[bool, bool]:
    """What one status record says of taking orders: two documented flags, each true or false and nothing else."""
    got = tuple(row.get(k) if isinstance(row, dict) else None for k in ("exchange_active", "trading_active"))
    if any(type(v) is not bool for v in got):
        raise ValueError("a flag of it is not there, or is neither true nor false")
    return got


def takes_orders(api, shard: int) -> None:
    """Returns only when the exchange's own status says that shard `shard` takes orders now: active, and trading. One
    request, the data key's.

    The answer's flags at the top are shard 0's ("The top-level fields above reflect the default exchange index (0)"), and its
    list (`exchange_index_statuses`) has a record for every shard; it is "Absent when the per-index breakdown is
    unavailable", which leaves every other shard's state unknown. Both are asked where both speak of the shard. A false
    flag refuses whatever its reason, and is not called a pause for certain: "an index other than 0 whose status request
    failed or timed out is reported with all of its flags `false`. Read the status again before treating a single `false`
    reading for one index as a pause"."""
    what = f"whether the exchange takes orders on shard {shard}, where this market trades,"
    try:
        d = api.exchange_status()
        said = [_flags(d)] if shard == 0 else []
        rows = d.get("exchange_index_statuses")
        if rows is not None:
            if not isinstance(rows, list) or any(type(r.get("exchange_index")) is not int for r in rows):
                raise ValueError("its list of every shard is not one that can be read")
            mine = [r for r in rows if r["exchange_index"] == shard]
            if len(mine) != 1:
                raise ValueError(f"its list of every shard has {len(mine)} records of this one")
            said.append(_flags(mine[0]))
        if not said:
            raise ValueError("it shows no record of this shard (the list of every shard is not in the answer)")
    except ExchangeError as e:
        raise NotReady(f"{what} could not be read ({type(e).__name__}: {e}). That says nothing about a pause, and it is not the same as "
                       "open, so this is refused. Run the same command again later") from e
    except (ValueError, AttributeError) as e:
        why = str(e) if type(e) is ValueError else "a record of it cannot be read"
        raise NotReady(f"{what} could not be told from the exchange's own status: {why}. That is not the same as open, so this is refused") from e
    if not all(active and trading for active, trading in said):
        which = "the exchange is not active" if any(not active for active, _ in said) else "trading is paused"
        raise NotReady(f"the exchange's own status says that shard {shard}, where this market trades, takes no orders now: {which}. An order "
                       "sent now would be refused. Kalshi documents a pause every Thursday from 3:00 to 5:00 AM New York time, and "
                       "can pause at any other time; for a shard other than 0 the same answer can also mean that Kalshi could not "
                       "read its status. Look at Kalshi's website, and run the same command again later")


def covers(api, shard: int, need: Decimal, what: str) -> None:
    """Returns only when the account's available balance on `shard` is read and covers `need` (`what`: its name for the
    owner). One request, the data key's; the amount itself is shown to nobody."""
    there = f"the account's available balance on exchange shard {shard}, where this market trades,"
    try:
        available = api.get_balance(exchange_index=shard)
    except (RateLimited, NotYet) as e:
        raise NotReady(f"{there} was not read: the balance limit of one request a second was in the way ({type(e).__name__}: {e}). "
                        "That says nothing about the money. Wait a few seconds and run the same command again") from e
    except ExchangeError as e:
        raise NotReady(f"{there} could not be read ({type(e).__name__}: {e}). That is not the same as enough, so this is refused") from e
    if not isinstance(available, Decimal) or available < need:
        raise NotReady(f"{there} does not cover {what} of ${need}. An order sent through the API is not funded from the account's "
                        "other shards, so the exchange would refuse it. Kalshi's website shows each shard's balance and moves "
                        "money between them (the account's exchange indexes page); this engine never moves money. Money that was "
                        "moved or paid in a moment ago can take a while to show: then run the same command again later")


def ready(api, shard: int, need: Decimal, what: str) -> None:
    """Both, in this order: the shard takes orders, then the money on it covers `need`. Two requests, or `NotReady`."""
    takes_orders(api, shard)
    covers(api, shard, need, what)

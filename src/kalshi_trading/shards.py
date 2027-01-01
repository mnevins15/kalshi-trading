"""The money on a market's own exchange shard, looked at before anything is approved, reserved or armed: one rule, for
Stage B (`modes/prodcheck.py`) and for the BTC pilot (`modes/pilot.py`).

Kalshi keeps an account's money per exchange shard, and an order sent through the API "is not funded from your other
balances: its subaccount must already hold enough on the market's shard, or the order is rejected"
(docs/KALSHI_API_NOTES.md, "Exchange shards"). So the balance of the whole account says nothing about one market. Nothing
is guessed: a shard the exchange's answers do not tell, a balance that cannot be read, or one that only one of the
answer's two statements covers (`KalshiClient.get_balance`) all refuse. The data key reads it, for subaccount 0, in
dollars; this engine never moves money between shards."""
from __future__ import annotations

from decimal import Decimal

from .engine import NotYet
from .exchange import ExchangeError, RateLimited


class NotFunded(Exception):
    """The money on the market's shard is not shown to be enough: why, in plain words."""


def of(m) -> int:
    """The shard market `m` trades on, as the exchange's own answers tell it (`kalshi_client._shard`)."""
    shard = getattr(m, "exchange_index", None)
    if type(shard) is not int:
        raise NotFunded("the exchange shard this market trades on could not be told from the exchange's answers "
                        f"(exchange_index: {getattr(m, 'shard_note', '') or 'not shown'}). An order sent through the API is paid "
                        "only from the market's own shard, so without it the money there cannot be checked, and this "
                        "is refused")
    return shard


def covers(api, shard: int, need: Decimal, what: str) -> None:
    """Returns only when the account's available balance on `shard` is read and covers `need` (`what`: its name for the
    owner). One request, the data key's; the amount itself is shown to nobody."""
    there = f"the account's available balance on exchange shard {shard}, where this market trades,"
    try:
        available = api.get_balance(exchange_index=shard)
    except (RateLimited, NotYet) as e:
        raise NotFunded(f"{there} was not read: the balance limit of one request a second was in the way ({type(e).__name__}: {e}). "
                        "That says nothing about the money. Wait a few seconds and run the same command again") from e
    except ExchangeError as e:
        raise NotFunded(f"{there} could not be read ({type(e).__name__}: {e}). That is not the same as enough, so this is refused") from e
    if not isinstance(available, Decimal) or available < need:
        raise NotFunded(f"{there} does not cover {what} of ${need}. An order sent through the API is not funded from the account's "
                        "other shards, so the exchange would refuse it. Kalshi's website shows each shard's balance and moves "
                        "money between them (the account's exchange indexes page); this engine never moves money. Money that was "
                        "moved or paid in a moment ago can take a while to show: then run the same command again later")

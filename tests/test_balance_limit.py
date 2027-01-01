"""Kalshi's balance limit against the commands a person runs.

The balance endpoint has its own limit: one request a second at the Basic tier, no burst, and the documentation does
not say whether per key or per account (`docs/KALSHI_API_NOTES.md`; taken as the account's, `request_budget`). Since
the shard funding check, Stage B's review, preview and execute each ask the balance twice: the execution key's own
read, then the data key's read of the money on the market's exchange shard. The independent review of that change
found the preview and the execute asking both inside one second, so that on any fast link the exchange's limit
refused the second, every time: Stage B could not have been run at all (it failed closed: nothing stored, the attempt
unused). It also found the review's own wait measured from the first request's START, so that a second connection made
faster than the first brought the two under a second at the exchange.

Here the project's model of a Basic account (`request_budget.FakeBasicAccount`: a 429 from an empty bucket) stands in
front of the strict stand-in, on one made-up clock that the balance spacing reads and that its waits move."""
import http.client
import time

import pytest

from kalshi_trading import kalshi_client as kc
from kalshi_trading.exchange import ExchangeError
from kalshi_trading.modes import request_budget as rb
from kalshi_trading.modes import sender as sender_mode

from test_account_reads import NOTHING, armed_host, record, writes
from test_prodcheck_review import Host

BALANCE = "/portfolio/balance"
SPACING = kc.BalanceSpacing                                    # the real class: the rig puts a function in its place


class Clock:
    """Milliseconds, ahead of the machine's own monotonic clock (the rig's Stage A wrote the stamp file with that one)."""

    def __init__(self):
        self.t = time.monotonic() * 1000 + 60_000.0

    def __call__(self):
        return self.t


class Setup:
    """A connection that takes time to make before a balance request is written: `ms` for each one, in turn."""

    takes_handoff = True

    def __init__(self, inner, clock, ms):
        self.inner, self.clock, self.ms, self.n = inner, clock, list(ms), 0

    def __call__(self, method, h, path, headers, body, handoff=None):
        if BALANCE in path:
            self.clock.t += self.ms[self.n % len(self.ms)]
            self.n += 1
        return self.inner(method, h, path, headers, body, handoff)


@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


def behind_basic(host, monkeypatch, *, latency_ms=0.0, shared=True, setup_ms=None):
    clock = Clock()
    basic = rb.FakeBasicAccount(host.k, clock, latency_ms=latency_ms, shared=shared)
    host.transport = basic if setup_ms is None else Setup(basic, clock, setup_ms)
    rig = kc.BalanceSpacing                                # the rig's: its sleeps are recorded, not slept

    class Waits(list):
        def append(self, s):
            clock.t += s * 1000                            # a wait moves the made-up clock, as a sleep moves the real one
            super().append(s)
    host.waited = Waits()
    monkeypatch.setattr(kc, "BalanceSpacing", lambda path, **kw: rig(path, **dict(kw, mono=lambda: int(clock.t * 1_000_000))))
    return basic, clock


def balance_reads(basic, since=0):
    return [(x["key"][:4], x["ok"], x["t_ms"]) for x in basic.log[since:] if x["bucket"] == "balance"]


def refused_by_the_limit(basic, since=0):
    return [x for x in basic.log[since:] if not x["ok"]]


def apart(reads):
    return [round(b[2] - a[2]) for a, b in zip(reads, reads[1:])]


# ------------------------------------------------------------------------------------------------------ the commands
@pytest.mark.parametrize("latency_ms", [0, 20, 60, 100, 140, 400])
def test_a_preview_and_an_execute_pass_a_one_a_second_balance_limit_at_any_speed(host, monkeypatch, latency_ms):
    """The blocker: at 20 to 140 ms a request the second balance read came inside the first one's second and was
    refused, at the preview and again at every execute."""
    armed_host(host)
    basic, clock = behind_basic(host, monkeypatch, latency_ms=latency_ms)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    reads = balance_reads(basic)
    assert [(k, ok) for k, ok, _t in reads] == [("exec", True), ("data", True)] and not refused_by_the_limit(basic)
    assert apart(reads)[0] >= kc.OWNER_BALANCE_SPACING_MS + latency_ms       # from the ANSWER of the first
    n, m = len(basic.log), len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])           # at once: the preview's second read is a moment old
    assert rc == 0, out + err
    reads = balance_reads(basic)
    assert [(k, ok) for k, ok, _t in reads] == [("exec", True), ("data", True)] * 2 and not refused_by_the_limit(basic, n)
    assert all(gap >= kc.OWNER_BALANCE_SPACING_MS + latency_ms for gap in apart(reads))
    assert [x[1] for x in writes(host, m)] == ["POST"] and record(host)["intents"] == ["FILLED"]


@pytest.mark.parametrize("spaced", [True, False])
def test_buckets_counted_for_each_key_alone_pass_as_well(host, monkeypatch, spaced):
    """If the exchange counts each key by itself, one preview asks each once and meets no limit either way. The execute
    right after it is what needs the spacing: unspaced, the execution key asks twice within its own second."""
    armed_host(host)
    basic, clock = behind_basic(host, monkeypatch, latency_ms=20, shared=False)
    if not spaced:
        monkeypatch.setattr(kc, "OWNER_BALANCE_SPACING_MS", 0)
    rc, p = host.preview_now("0.15")
    assert rc == 0 and not refused_by_the_limit(basic), p
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert (rc == 0) is spaced and (not refused_by_the_limit(basic)) is spaced, out + err
    assert [x[1] for x in writes(host, n)] == (["POST"] if spaced else [])


@pytest.mark.parametrize("latency_ms", [20, 60, 100, 120])       # at 140 the seven requests between the two reads take longer than the second
def test_unspaced_the_same_preview_is_refused_by_the_limit_and_says_to_wait_and_run_again(host, monkeypatch, latency_ms):
    """What the commands did before: the two balance reads as fast as the link allows. The exchange's limit refuses
    the second. Nothing is stored; and the refusal says that this is the limit and not the money."""
    armed_host(host)
    basic, clock = behind_basic(host, monkeypatch, latency_ms=latency_ms)
    monkeypatch.setattr(kc, "OWNER_BALANCE_SPACING_MS", 0)
    rc, text = host.preview_now("0.15")
    assert rc == 2 and [(k, ok) for k, ok, _t in balance_reads(basic)] == [("exec", True), ("data", False)]
    assert "balance limit of one request a second" in text and "run the same command again" in text
    assert "That says nothing about the money" in text and "the one attempt is not used" in text
    assert record(host) == NOTHING and not writes(host)


def test_the_execution_keys_own_read_refused_by_the_limit_says_so_too(host, monkeypatch):
    """Another process of the account asked the balance a moment before (nothing on this machine knows of it)."""
    armed_host(host)
    basic, clock = behind_basic(host, monkeypatch, latency_ms=20)
    basic._bucket("account", "balance", clock() / 1000).take(1.0, clock() / 1000)      # the second is taken at the exchange
    rc, text = host.preview_now("0.15")
    assert rc == 2 and "rate limit (HTTP 429)" in text and "says nothing against the key" in text
    assert "run the same command again" in text and record(host) == NOTHING and not writes(host)


@pytest.mark.parametrize("setup_ms", [(80, 30), (900, 0), (0, 900), (2_500, 0)])
def test_the_second_read_waits_from_the_answer_of_the_first_whatever_the_connections_take(host, monkeypatch, setup_ms):
    """The review, and a preview: the first balance read's connection takes longer to make than the second's."""
    basic, clock = behind_basic(host, monkeypatch, latency_ms=60, setup_ms=setup_ms)
    rc, out, err = host.review(limit="0.15")
    assert rc == 0, out + err
    reads = balance_reads(basic)
    assert [(k, ok) for k, ok, _t in reads] == [("exec", True), ("data", True)]
    assert apart(reads)[0] >= kc.OWNER_BALANCE_SPACING_MS
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    assert all(ok for _k, ok, _t in balance_reads(basic)) and all(gap >= kc.OWNER_BALANCE_SPACING_MS for gap in apart(balance_reads(basic)))


def test_spaced_from_the_start_of_the_first_a_faster_second_connection_is_refused(host, monkeypatch):
    """The review as it was: one second, counted from when the first request was released."""
    basic, clock = behind_basic(host, monkeypatch, latency_ms=60, setup_ms=(80, 30))
    monkeypatch.setattr(kc, "owner_balance_spacing", lambda path: kc.BalanceSpacing(path))
    rc, out, err = host.review(limit="0.15")
    reads = balance_reads(basic)
    assert rc == 2 and [(k, ok) for k, ok, _t in reads] == [("exec", True), ("data", False)] and apart(reads)[0] < 1_000
    assert "balance limit of one request a second" in out and "Nothing was stored" in out


def test_stage_a_and_the_commands_after_it_are_spaced_from_one_another(host, monkeypatch):
    """Pasted one after the other with nothing between them: both keys' Stage A, a review, then (switched on) a
    preview. Six balance reads, none inside the second of the one before it."""
    basic, clock = behind_basic(host, monkeypatch, latency_ms=0)
    for role in ("data", "execution"):
        rc, out, err = host.run("kt-exec", "prod", "read-check", "--key", role, "--ticker", host.T)
        assert rc == 0, out + err
    rc, out, err = host.review(limit="0.15")
    assert rc == 0, out + err
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    reads = balance_reads(basic)
    assert [k for k, _ok, _t in reads] == ["data", "exec", "exec", "data", "exec", "data"]
    assert all(ok for _k, ok, _t in reads) and all(gap >= kc.OWNER_BALANCE_SPACING_MS for gap in apart(reads))
    assert not refused_by_the_limit(basic)


@pytest.mark.parametrize("what", ["a directory", "not text", "a folder that takes no file"])
def test_a_stamp_file_that_cannot_be_used_is_named_and_nothing_is_said_against_the_key(host, monkeypatch, what):
    """It is a file of this machine. The refusal said "it may have been deleted, its private half may not match" of the
    execution key, and sent its reader to look for another one (found by the second independent review)."""
    armed_host(host)
    stamp = host.new_dir / sender_mode.BALANCE_STAMP
    stamp.unlink(missing_ok=True)
    if what == "a directory":
        stamp.mkdir()
    elif what == "not text":
        stamp.write_bytes(b"\xff\xfe\x00 12")
    else:                                                  # root may write anywhere, so the refusal of the disk is made up
        opened = kc.os.open
        monkeypatch.setattr(kc.os, "open", lambda path, *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device"))
                            if str(path) == str(stamp) else opened(path, *a, **k))
    n = len(host.k.log)
    rc, text = host.preview_now("0.15")
    assert rc == 2 and "balance.stamp" in text and "cannot be used" in text, text
    assert "says nothing against the key" in text and "do not replace it" in text
    assert "may have been deleted" not in text and "private half" not in text
    assert record(host) == NOTHING and not writes(host) and not [x for x in host.k.log[n:] if BALANCE in x[2]]


def test_the_data_keys_read_of_the_shard_names_the_unusable_file_as_well(host, monkeypatch):
    """The second balance read of a preview meets it: the same words, and nothing about the money."""
    armed_host(host)
    stamp, real, seen = host.new_dir / sender_mode.BALANCE_STAMP, SPACING.take, []

    def take(self):
        seen.append(1)
        if len(seen) == 2:
            stamp.unlink(missing_ok=True)
            stamp.mkdir()
        return real(self)
    monkeypatch.setattr(SPACING, "take", take)
    rc, text = host.preview_now("0.15")
    assert rc == 2 and len(seen) == 2 and "cannot be used" in text and "does not cover" not in text, text
    assert record(host) == NOTHING and not writes(host)


@pytest.mark.parametrize("fault", [OSError("connection reset by peer"), TimeoutError("timed out"), http.client.IncompleteRead(b"{")],
                         ids=["reset", "a time limit", "an answer that broke off"])
def test_a_connection_that_fails_at_the_execution_keys_own_read_says_nothing_against_the_key(host, fault):
    armed_host(host)
    inner = host.transport or host.k

    class Cut:
        takes_handoff = getattr(inner, "takes_handoff", False)

        def __call__(self, method, h, path, *a, **k):
            if BALANCE in path:
                raise fault
            return inner(method, h, path, *a, **k)
    host.transport = Cut()
    rc, text = host.preview_now("0.15")
    assert rc == 2 and "got no answer" in text and "says nothing against the key" in text, text
    assert "may have been deleted" not in text and record(host) == NOTHING and not writes(host)


@pytest.mark.parametrize("status,body", [(500, b"oops"), (502, b"<html>Bad gateway</html>"), (503, b'{"error": {"code": "exchange_is_paused"}}'),
                                         (400, b'{"error": {"code": "invalid_parameters"}}'), (200, b"<html>"), (200, b"{}"), (200, b"[]")],
                         ids=["500", "502", "503", "400", "200, no JSON", "200, no balance", "200, a list"])
def test_an_answer_that_is_not_about_the_key_says_nothing_against_it(host, status, body):
    """An outage of the exchange, or an answer that accepted the key and holds no balance (the second independent review)."""
    armed_host(host)
    host.k.raw[("GET", BALANCE)] = lambda q: (status, body)
    rc, text = host.preview_now("0.15")
    assert rc == 2 and "was answered, but not with a balance" in text and "says nothing against the key: do not replace it" in " ".join(text.split()), text
    assert ("HTTP" in text) is (status != 200) and "may have been deleted" not in text and "private half" not in text
    assert record(host) == NOTHING and not writes(host)


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_key_the_exchange_does_refuse_is_still_called_that(host, status):
    """The other side of it: an answer that does speak against the key keeps its words."""
    armed_host(host)
    host.k.raw[("GET", BALANCE)] = lambda q: (status, b'{"error": {"code": "authentication_error"}}')
    rc, text = host.preview_now("0.15")
    assert rc == 2 and "may have been deleted" in text and f"HTTP {status}" in text and "nothing against" not in text, text
    assert record(host) == NOTHING and not writes(host)


def test_stage_a_refused_by_the_limit_leaves_a_failed_check_that_holds_stage_b_until_it_passes_again(host, monkeypatch):
    """What the runbook has to say of it: a Stage A that met the limit is stored as failed, over the one that had passed.
    The next preview or execute refuses, names the check, and is good again once the check has passed again."""
    armed_host(host)
    rc, p = host.preview_now("0.15")
    assert rc == 0, p
    basic, clock = behind_basic(host, monkeypatch, latency_ms=20)
    basic._bucket("account", "balance", clock() / 1000).take(1.0, clock() / 1000)
    rc, out, err = host.run("kt-exec", "prod", "read-check", "--key", "execution", "--ticker", host.T)
    assert rc == 1 and "STAGE A: FAILED" in out and "rate limit (HTTP 429)" in out, out + err
    n = len(host.k.log)
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 2 and "of the execution key has not passed" in err and "prod read-check --key execution" in err, out + err
    assert "The approval you typed was not used." in out and not writes(host, n)
    clock.t += 5_000
    rc, out, err = host.run("kt-exec", "prod", "read-check", "--key", "execution", "--ticker", host.T)
    assert rc == 0, out + err
    rc, out, err = host.execute("kt-exec", p["approval_phrase"])
    assert rc == 0 and [x[1] for x in writes(host, n)] == ["POST"], out + err


# -------------------------------------------------------------------------------------------------- the spacing itself
class Mono:
    def __init__(self):
        self.ns = 10_000_000_000

    def __call__(self):
        return self.ns


def spacing(tmp_path, mono, waits, **kw):
    return kc.BalanceSpacing(str(tmp_path / "balance.stamp"), mono=mono, sleep=lambda s: (waits.append(s), setattr(mono, "ns", mono.ns + int(s * 1e9))),
                             boot_id="boot", **kw)


def test_a_persons_command_spaces_by_more_than_the_limit_from_the_answer_and_never_refuses_its_own_wait(tmp_path):
    sp = kc.owner_balance_spacing(str(tmp_path / "balance.stamp"))
    assert sp.from_answer and sp.spacing_ns == kc.OWNER_BALANCE_SPACING_MS * 1_000_000 > 1_000_000_000
    assert sp.wait_s * 1000 >= kc.OWNER_BALANCE_SPACING_MS          # the whole spacing can be waited out: no NotYet of its own making


def test_from_the_answer_the_next_request_waits_from_when_this_one_ended(tmp_path):
    mono, waits = Mono(), []
    sp = spacing(tmp_path, mono, waits, spacing_ms=1_250, wait_s=1.5, from_answer=True)
    sp.take()                                            # the first: nothing to wait for
    mono.ns += 300_000_000                               # its connection and its answer took 300 ms
    sp.answered()
    mono.ns += 100_000_000
    other = spacing(tmp_path, mono, waits, spacing_ms=1_250, wait_s=1.5, from_answer=True)     # another process of this boot
    other.take()
    assert waits == [pytest.approx(1.15)]                # 1,250 ms from the answer, of which 100 had passed
    assert sp.unstamped == 0


def test_the_senders_spacing_is_as_it_was_one_second_from_the_request_and_an_answer_moves_nothing(tmp_path):
    mono, waits = Mono(), []
    sp = spacing(tmp_path, mono, waits)                  # as `modes/sender.py` makes it
    assert not sp.from_answer and sp.spacing_ns == 1_000_000_000 and sender_mode.BALANCE_STAMP == "balance.stamp"
    sp.take()
    before = (tmp_path / "balance.stamp").read_text()
    mono.ns += 300_000_000
    sp.answered()
    assert (tmp_path / "balance.stamp").read_text() == before
    sp.take()
    assert waits == [pytest.approx(0.7)]                 # the rest of one second from the first REQUEST


def test_an_answer_whose_time_cannot_be_written_raises_nothing(tmp_path):
    sp = kc.BalanceSpacing(str(tmp_path / "no-such-folder" / "balance.stamp"), from_answer=True, boot_id="boot")
    sp.answered()
    assert sp.unstamped == 1


def test_a_balance_read_that_fails_moves_the_stamp_as_an_answer_does(tmp_path):
    mono, waits = Mono(), []

    def transport(method, h, path, headers, body):
        mono.ns += 400_000_000                           # it hung for 400 ms and then broke
        raise OSError("connection reset")
    api = kc.KalshiClient("prod", "prod-key-x-sub0", "data-key-0001", lambda m: "sig", transport=transport)
    api.balance_spacing = spacing(tmp_path, mono, waits, spacing_ms=1_250, wait_s=1.5, from_answer=True)
    with pytest.raises(ExchangeError):
        api.get_balance()
    assert (tmp_path / "balance.stamp").read_text().split() == ["boot", str(mono.ns)]     # the moment it failed
    with pytest.raises(ExchangeError):
        api.get_balance()
    assert waits == [pytest.approx(1.25)]                # the second try waited from the first one's end

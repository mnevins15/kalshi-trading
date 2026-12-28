"""One BTC pilot order on the local fake exchange, for tests/systemd/stage_b_operator.sh (CI only): what the isolated
sender leaves behind when it is killed after the exchange took its order and before the answer came.

    python -I pilot_order.py STATE        (as kt-exec, in a unit with kt-exec-run's own properties for a command that signs)

The records and the order are made by the engine's own code, as the sender makes them: both keys from the unit's
credentials, their Stage A on file and the binding proven at the exchange (`pilot_keys`), the run's own preview row and its
one use, the pilot's own record, the permit, the write gate, the key guard and the capped session (`pilot.session`), then
one decision. NOT the sender's: its gates (release, model, shadow record, approval phrase) are not met on this machine and
are not asked here, and the decision is made up. tests/test_sender_e2e.py runs the real sender, whole."""
import json
import os
import sys
import time
from decimal import Decimal

sys.path.insert(0, "/opt/kt-ci/src")
from kalshi_trading import cli, kalshi_client, keyscope, pilot_record  # noqa: E402
from kalshi_trading import ledger as L  # noqa: E402
from kalshi_trading.engine import WritePermit  # noqa: E402
from kalshi_trading.fees import FeeBook, FeeSchedule  # noqa: E402
from kalshi_trading.modes import pilot, pilot_keys  # noqa: E402
from kalshi_trading.strategy import Decision  # noqa: E402

BTC, RUN = "KXBTC15M-31JAN051515-15", "pilot-00000000000000c2"
state, now = sys.argv[1], int(time.time() * 1000)
end = now + 900_000
cli.execution_settings(cli.parser().parse_args(["pilot", "preview", "--ticker", BTC]), os.environ)
api = kalshi_client.connect("prod", role=keyscope.EXECUTION)
local = pilot_keys.records(state, api, until_ms=end)
pilot_keys.prove(api, local, moment="arm")
led = L.Ledger(os.path.join(state, "pilot.db"), writer=True)
row = dict(run_id=RUN, kind=pilot.KIND, preview_hash="made up for this test", account=api.account, env="prod")
led.create_authorization(**row, expires_ts=end, preview=dict(run_id=RUN, ticker=BTC, end_ts=end, rehearsal=False, key_binding=pilot_keys.shown(local)))
led.consume_authorization(**row)
led.set_meta("pilot_armed", json.dumps(dict(run_id=RUN, ticker=BTC, armed_ts=now, end_ts=end, rehearsal=False)))
pilot_record.armed(led, run_id=RUN, ticker=BTC, account=api.account, env="prod", preview_hash="made up for this test",
                   caps={"pilot": pilot.PILOT_TOTAL_CAP, "market": pilot.PER_MARKET_CAP}, ts=now, rehearsal=False)
permit = WritePermit("prod", api.account, "pilot", frozenset([BTC]), authorization_run_id=RUN)
api.bind_permit(permit)
api.open_write_gate(local["execution"], now)
fees = FeeBook([FeeSchedule("KXBTC15M", Decimal("0.07"), "made up for this test", "2026-12-01", verified=True)], membership_confirmed=True)
guard = pilot_keys.Guard(api, state, local, journal=lambda kind, body: None)
session = pilot.session(api, led, fees, permit, dict(run_id=RUN, ticker=BTC, end_ts=end, account=api.account), model_pin="made up",
                        stop_file=os.path.join(state, "STOP"), required_margin=pilot.REQUIRED_MARGIN, expected_user_id=local["user_id"], pre_send=guard)
time.sleep(1.5)                  # a pilot is armed at least two seconds before its opening; one balance read a second is allowed
out = session.on_decision(Decision(int(time.time() * 1000), BTC, {}, None, side="yes", count=Decimal(1), limit=Decimal("0.55"), fair_value=Decimal("0.70")))
print("pilot order probe: ended by itself with", out.status, out.reason, flush=True)      # not expected: it is killed while it waits

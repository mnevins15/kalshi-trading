import hashlib
import io
import json
import os
import stat
import unicodedata
import zipfile

import pytest

from kalshi_trading import importer as im
from kalshi_trading.strategy import ModelNotAvailable, approved_pin, load_strategy


def build(tmp_path, files=None, manifest=None, extra=None, name="h.zip"):
    files = files if files is not None else {"STRATEGY.md": b"# s", "frozen/model.json": b"{}",
                                             "reference/strategy_a_reference/decision.py": b"import pickle\nx = eval('1')\n"}
    if manifest is None:
        manifest = {"files": [{"path": p, "sha256": hashlib.sha256(b).hexdigest(), "bytes": len(b)} for p, b in files.items()]}
    path = tmp_path / name
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for p, b in files.items():
            z.writestr(p, b)
        if manifest is not False:
            z.writestr("MANIFEST.json", json.dumps(manifest))
        for item in extra or []:
            if isinstance(item, zipfile.ZipInfo):
                z.writestr(item, b"target")
            else:
                z.writestr(item[0], item[1])
    return str(path), im.sha256_file(str(path))


def test_good_archive_imports_pending_review_then_approval_pins_digest(tmp_path):
    z, digest = build(tmp_path)
    art = str(tmp_path / "artifacts")
    os.makedirs(art)
    rec = im.import_archive(z, f"EXPECTED_SHA256={digest}", art)
    assert rec["status"] == "EXTRACTED_PENDING_REVIEW" and rec["manifest_ok"]
    assert any("pickle" in f for f in rec["static_review"]["findings"])
    assert any("eval" in f for f in rec["static_review"]["findings"])
    f = os.path.join(rec["extracted_to"], "reference/strategy_a_reference/decision.py")
    assert not os.stat(f).st_mode & (stat.S_IXUSR | stat.S_IWUSR)
    assert approved_pin(art) is None
    with pytest.raises(ModelNotAvailable):
        load_strategy("strategy-a", {}, art)                 # imported but unapproved: still disabled
    with pytest.raises(im.ImportRejected):
        im.import_archive(z, digest, art)                    # never extracts over an existing directory
    pin = im.approve(art, digest, "owner")
    assert pin["outer_sha256"] == digest and approved_pin(art)["version"] == "strategy-a-v1"
    with pytest.raises(ModelNotAvailable, match="parity"):
        load_strategy("strategy-a", {}, art)                 # approved, but parity not verified: still disabled


def test_digest_mismatch_or_missing_digest_never_opens_archive(tmp_path, monkeypatch):
    z, digest = build(tmp_path)
    monkeypatch.setattr(zipfile, "ZipFile", lambda *a, **k: (_ for _ in ()).throw(AssertionError("archive opened")))
    for bad in ("0" * 64, "", "not a digest", digest + " " + "1" * 64):
        with pytest.raises(im.ImportRejected):
            im.import_archive(z, bad, str(tmp_path / "artifacts"))
    assert not os.path.exists(tmp_path / "artifacts")


def _link():
    zi = zipfile.ZipInfo("frozen/link.py")
    zi.external_attr = (stat.S_IFLNK | 0o777) << 16
    return zi


@pytest.mark.parametrize("extra,why", [
    ([("../evil.py", b"x")], "unsafe"), ([("/abs.py", b"x")], "unsafe"), ([("frozen/../../e.py", b"x")], "unsafe"),
    ([("frozen\\e.py", b"x")], "unsafe"), ([("frozen/MODEL.JSON", b"{}")], "duplicate"),
    ([_link()], "regular"), ([("surprise/x.py", b"x")], "unexpected content"),
    ([("frozen/model.pkl", b"x")], "unexpected file type"), ([("frozen/a.so", b"x")], "unexpected file type"),
    ([("frozen/bomb.json", b"0" * (3 * 1024 * 1024))], "expansion"),
])
def test_unsafe_archives_rejected_before_anything_is_written(tmp_path, extra, why):
    z, digest = build(tmp_path, extra=extra)
    art = tmp_path / "artifacts"
    with pytest.raises(im.ImportRejected, match=why):
        im.import_archive(z, digest, str(art))
    assert not art.exists() or os.listdir(art) == []
    assert not (tmp_path / "evil.py").exists()


def test_too_many_entries_and_missing_manifest_rejected(tmp_path):
    z, digest = build(tmp_path, files={f"frozen/f{i}.txt": b"x" for i in range(im.MAX_ENTRIES + 1)})
    with pytest.raises(im.ImportRejected, match="entry count"):
        im.import_archive(z, digest, str(tmp_path / "a1"))
    z, digest = build(tmp_path, manifest=False, name="nm.zip")
    with pytest.raises(im.ImportRejected, match="MANIFEST"):
        im.import_archive(z, digest, str(tmp_path / "a2"))


@pytest.mark.parametrize("case", ["tampered", "unlisted", "absent"])
def test_manifest_must_cover_and_match_every_payload(tmp_path, case):
    files = {"STRATEGY.md": b"# s", "frozen/model.json": b"{}"}
    man = {p: hashlib.sha256(b).hexdigest() for p, b in files.items()}
    if case == "tampered":
        man["frozen/model.json"] = "0" * 64
    elif case == "unlisted":
        del man["frozen/model.json"]
    else:
        man["frozen/gone.json"] = "1" * 64
    z, digest = build(tmp_path, files=files, manifest={"sha256": man, "outer": {"sha256": "2" * 64}})
    art = str(tmp_path / "artifacts")
    os.makedirs(art)
    with pytest.raises(im.ImportRejected, match="manifest"):
        im.import_archive(z, digest, art)
    with pytest.raises(im.ImportRejected):
        im.approve(art, digest, "owner")                     # a rejected import can never be approved
    assert approved_pin(art) is None


def test_manifest_shapes():
    h = "a" * 64
    assert im.manifest_hashes({"files": {"a/b.py": h}}) == {"a/b.py": h}
    assert im.manifest_hashes([{"name": "a/b.py", "digest": h.upper()}]) == {"a/b.py": h}
    assert im.manifest_hashes({"a/b.py": {"sha256": h, "size": 3}}) == {"a/b.py": h}
    with pytest.raises(im.ImportRejected):
        im.manifest_hashes([{"path": "a.py", "sha256": h}, {"path": "a.py", "sha256": "b" * 64}])


# ------------------------------------------------------------------ an operational handoff: read masked first, opened one file at a time
README = (b"# Collector operations\n\n## The frozen test\n\n"
          b"The frozen test runs December 8-28, 2026 and is read on December 30.\n"
          b"Window constants: 2026-12-08 .. 2026-12-28, START = \"2026-12-08T00:00:00Z\", padded start 1796601600.\n\n"
          b"## Recordings\n\n"
          b"Development recordings begin 2026-10-01 09:15 and end 2026-11-30 21:40.\n"
          b"The collector reconnects after 5 s, doubling to 60 s.\n")
OPS = {"README.md": README, "docs/RECONNECT.md": b"Reconnect after 5 s, then 10 s.\n",
       "collector/feeds.py": b"import socket\nVENUES = {'coinbase': 'wss://example.invalid'}\nBACKOFF_S = 0.5\n",
       "deploy/collector.service": b"[Service]\nExecStart=/usr/bin/true\nRestartSec=5\n", "config/collector.yaml": b"depth: 100\n"}


def handoff(tmp_path, files=None, **kw):
    return build(tmp_path, files=dict(OPS if files is None else files), **kw)


def on_disk(folder):
    return sorted(os.path.relpath(os.path.join(d, f), folder) for d, _, fs in os.walk(folder) for f in fs)


def everything_under(folder) -> bytes:
    out = b""
    for d, _, fs in os.walk(folder):
        for f in fs:
            with open(os.path.join(d, f), "rb") as fh:
                out += fh.read()
    return out


def numerals(text: str) -> int:
    return sum(1 for c in text if unicodedata.category(c)[0] == "N")


def imported(tmp_path, files=None, **kw):
    z, digest = handoff(tmp_path, files, **kw)
    art = str(tmp_path / "artifacts")
    return z, digest, art, im.import_handoff(z, digest, art)


def test_an_operational_handoff_is_written_with_every_numeral_masked_and_can_never_become_a_model(tmp_path):
    files = dict(OPS, **{"samples/books.csv": b"t,bid\n1,2\n", "bin/tool": b"\x7fELF\x00\x01", "config/.env": b"A=1\n",
                         "notes/latin.txt": "caf\xe9".encode("latin-1")})
    z, digest = handoff(tmp_path, files)
    art = str(tmp_path / "artifacts")
    os.makedirs(art)
    rec = im.import_handoff(z, f"EXPECTED_SHA256={digest}", art)
    dest = os.path.join(art, "ops-handoff-" + digest[:16])
    assert (rec["status"], rec["kind"], rec["extracted_to"]) == ("EXTRACTED_MASKED_FOR_READING", "operational-handoff", dest)
    assert rec["masked_copies"] == os.path.join(dest, "masked") and rec["open_copies"] == os.path.join(dest, "open")
    assert rec["manifest"].startswith("verified") and rec["entries"] == len(files) + 1
    assert on_disk(dest) == sorted("masked/" + p for p in [*OPS, "MANIFEST.json"])        # documents, source text, configuration only
    for f in on_disk(dest):
        path = os.path.join(dest, f)
        assert not os.stat(path).st_mode & (stat.S_IXUSR | stat.S_IWUSR | stat.S_IXGRP | stat.S_IXOTH)
        with open(path, encoding="utf-8") as fh:
            assert numerals(fh.read()) == 0, f                                         # not one numeral, in any file
    with open(os.path.join(dest, "masked", "README.md"), encoding="utf-8") as fh:
        assert fh.read() == "".join("#" if c.isdigit() else c for c in README.decode())  # the same text, numerals replaced
    left = {x["path"]: x["why"] for x in rec["left_in_the_archive"]}
    assert set(left) == {"samples/books.csv", "bin/tool", "config/.env", "notes/latin.txt"}
    assert "not a document" in left["samples/books.csv"] and "not a document" in left["config/.env"] and "UTF-8" in left["notes/latin.txt"]
    assert all(len(x["sha256"]) == 64 and x["bytes"] > 0 for x in rec["left_in_the_archive"])
    readme = next(w for w in rec["written"] if w["path"] == "README.md")
    assert (readme["kind"], readme["lines"], readme["lines_naming_the_period"], readme["instants"]) == ("prose", 11, 3, 1)
    assert readme["period_lines"] == [[3, 3], [5, 6]]                                   # which masked lines name the period
    assert readme["numerals"] == numerals(README.decode()) and rec["files_naming_the_period"] == ["README.md"]
    assert rec["left_because_the_path_names_the_period"] == 0 and rec["left_because_of_a_credential"] == 0
    assert any("collector/feeds.py" in f and "socket" in f for f in rec["python"]["findings"])          # parsed, listed, never run
    with open(os.path.join(art, f"HANDOFF_RECORD-{digest[:16]}.json")) as fh:
        assert json.load(fh) == rec
    assert b"2026-12" not in everything_under(art)                                      # the period's dates are nowhere, record included
    # it is not a model and cannot become one
    with pytest.raises(im.ImportRejected, match="no import record"):
        im.approve(art, digest, "owner")
    assert approved_pin(art) is None and not os.path.exists(os.path.join(art, "approved"))
    with pytest.raises(ModelNotAvailable):
        load_strategy("strategy-a", {}, art)
    with pytest.raises(im.ImportRejected, match="already exists"):
        im.import_handoff(z, digest, art)                                               # never over an earlier extraction


def test_a_handoff_whose_digest_differs_is_never_opened(tmp_path, monkeypatch):
    z, digest = handoff(tmp_path)
    monkeypatch.setattr(zipfile, "ZipFile", lambda *a, **k: (_ for _ in ()).throw(AssertionError("archive opened")))
    for bad in ("0" * 64, "", "not a digest", digest + " " + "1" * 64, digest[:-1] + ("0" if digest[-1] != "0" else "1")):
        with pytest.raises(im.ImportRejected):
            im.import_handoff(z, bad, str(tmp_path / "artifacts"))
        with pytest.raises(im.ImportRejected):
            im.open_handoff_file(z, bad, str(tmp_path / "artifacts"), "README.md", "the masked copy is documentation only")
    assert not os.path.exists(tmp_path / "artifacts")


def test_every_numeral_of_every_script_is_masked():
    text = "digits 0123456789, fullwidth \uff11\uff12, arabic-indic \u0661\u0662, devanagari \u0967, superscript \u00b2, half \u00bd, roman \u216b, circled \u2460\n"
    out = im.mask_numerals(text)
    assert numerals(out) == 0 and out.count("#") == numerals(text) and out.startswith("digits ##########, fullwidth ##, arabic-indic ##")
    assert im.mask_numerals("no numbers here\n") == "no numbers here\n"


# December 2026 written every way a log, a recording, a ticker or code may write it (most from an independent review)
DECEMBER_2026 = [
    '{"ts":"2026-12-10T14:03:22.123456Z","px":97012.5}', "2026-12-10t14:03:22z px 97012.5", "2026-12-10T14:03:22+00:00 px=97012.5",
    "20261210T140322Z px=97012.5", "20261210140322 px=97012.5", "20261210140322123 px=97012.5", "20261210140322123,57,59",
    "dt=2026121014 px=97012.5", "2026-W50-4T14:03:22Z px=97012.5", "2026-344T14:03:22Z px=97012.5", "2026-12-10T140322Z yes 57",
    "2026-12-9 14:03:22 px=97012.5", "2026-12-10 9:03:22 yes 57", "2026-12-10   14:03:22   57", "2026-12-10\t14:03:22\t57\t59",
    "2026-12-10,14:03:22,57,59", "2026-12-10,14:15:00,KXBTC15M,settled,yes", "| 2026-12-10 | 14:03:22 | 57 | 59 |",
    '{"date":"2026-12-10","time":"14:03:22","yes_bid":57}', "2026-12-10 at 14:03:22 the yes bid was 57", "2026-12-10_14:03:22 px 57",
    "rec_2026-12-10_14-03-22.jsonl 57 rows", "14:03:22 2026-12-10 yes 57 no 44", "2026.12.10 14:03:22 px 97012.5",
    "10.12.2026 14:03:22 px 97012.5", "12-10-2026 14:03:22 px 97012.5", "10-12-2026 14:03:22 px 97012.5", "10/12/2026 14:03:22 px 97012.5",
    "15/12/2026 14:03:22 px 97012.5", "12/10/26 14:03:22 px 97012.5", "26-12-10 14:03:22 px 97012.5", "261210 14:03:22 px 97012.5",
    "12/10 14:03:22 px 97012.5", "12-10 14:03:22.123 I/collector: px 97012.5", "20261210 14:03:22 yes 57", "52=20261210-14:03:22.123|44=57|38=10",
    "{'ts': datetime.datetime(2026, 12, 10, 14, 3, 22), 'px': 97012.5}", "datetime(2026, 12, 10, 14, 3)  # px 97012.5",
    "date(2026,12,10): 97012.5", "time.struct_time(tm_year=2026, tm_mon=12, tm_mday=10, tm_hour=14) 97012.5",
    '{"ts":[2026,12,10,14,3,22],"px":97012.5}', "new Date(2026, 11, 10, 14, 3, 22) // 97012.5",
    "time.Date(2026, time.December, 10, 14, 3, 22, 0, time.UTC) // 97012.5", "Timestamp('2026-12-10 14:03:22') 97012.5",
    "2026-Dec-10 14:03:22.123456 px 97012.5", "10DEC2026:14:03:22 px 97012.5", "10-DEC-26 02.03.22.123456 PM yes 57",
    "10-Dec-26 14:03:22 - yes 57", "Dec-10-2026 14:03:22 px 97012.5", "Dec/10/2026 14:03:22 px 97012.5", "Dec10 14:03:22 px 97012.5",
    "Dec\t10\t14:03:22\tpx 97012.5", "December 10, 2026 at 2:03 PM: yes 57", "2026 Dec 10 14:03:22 px 97012.5",
    "Dec 10 2026  2:03PM px 97012.5", "10/12/2026, 14:03:22 px 97012.5", "10.12.2026, 14:03:22 px 97012.5", "12/10/2026, 2:03:22 PM px 97012.5",
    "Thu, 10 Dec 2026 14:03:22 +0000 index 97012.5", "Thu Dec 10 14:03:22 UTC 2026 index 97012.5", '[10/Dec/2026:14:03:22 +0000] "GET /x?px=97012.5"',
    "uptime Dec 9: 99% (index 97012.5)", "paper result 12/10/2026: $3 at 97012.5",
    "ts_ms=1797000123456 px=97012.5", '"t":1797000123.456e0, "px":97012.5', "t=1.797000123e9 px=97012.5", "t=1.797000123456e+09 px=97012.5",
    "t=1.797000123456789e+18 px=97012.5", '{"t":"1797000123456","px":"97012.5"}', "t1797000123 px=97012.5", "t=1797000123s px=97012.5",
    "t=1797000123456ms px=97012.5", "btc px=97012.5,recv=1797000123456i", "btc,venue=cb px=97012.5 1797000123456789012",
    "t=1797000123456L px=97012.5", "T = 1_797_000_123  # px 97012.5", "t=1,797,000,123 px=97012.5", "\x1b[2m1797000123.456\x1b[0m px=97012.5",
    "t=17970001234 px=97012.5", "t=179700012345 px=97012.5", "t=17970001234567890 px=97012.5", "t=0x6b1c3a3b px=97012.5",
    "px_1797000123=97012.5", "rec.1797000123.jsonl px=97012.5", "46366.58567,97012.5", "1796605200 97012.5", "id 1797000123456789 ns",
    "kxbtc15m-26dec101215-15 yes 57", "GET https://api.elections.kalshi.com/trade-api/v2/markets/KXBTC15M-26DEC101215-15/orderbook",
    "KXBTC15M%2D26DEC101215%2D15 yes 57", "KXBTC15M_26DEC101215_15 yes 57", "KXBTC15M26DEC101215 yes 57", "KXBTCD-26DEC1017-T97249.99 yes 57",
    "BTC-10DEC26-97000-C mark 0.0415", "KXFED-26DEC-T4.00 yes 57",
    "\uff12\uff10\uff12\uff16-\uff11\uff12-\uff11\uff10 \uff11\uff14:\uff10\uff13 px \uff19\uff17\uff10\uff11\uff12.\uff15",
    "\u0662\u0660\u0662\u0666-\u0661\u0662-\u0661\u0660 \u0661\u0664:\u0660\u0663 px 97012.5", "20\u0662\u0666-\u0661\u0662-\u0661\u0660 14:03 px 97012.5",
    "2026\u201312\u201310 14:03 px 97012.5", "2026\u201112\u201110 14:03 px 97012.5", "2026-12-\u200b10 14:03 px 97012.5",
    "2026-12-10\u00a014:03:22 yes 57", "2026-12-10\u202f14:03:22 yes 57", "\ufeff2026-12-10T14:03:22Z px 97012.5", "\ufeff1797000123 px 97012.5",
    "\x1b[2m2026-12-10T14:03:22Z\x1b[0m px=97012.5", "\x1b[2m20261210T140322\x1b[0m px=97012.5", "\x1b[36m2026-12-10\x1b[0m \x1b[36m14:03:22\x1b[0m yes 57",
    "2026\u5e7412\u670810\u65e5 14:03 97012.5", "the frozen test runs December 8-28", "Between 2026-12-08 and 2026-12-28 the collector polls every 900 s",
    "During the block the feed dropped 3 times", "SEAL_DAY = '...'", "nothing after the seal is read: 4 checks", "12/2026 summary 41",
    # from a second independent review, and research's names for its test and for the 5 pm study
    "| 12/08-12/14 | 3 | 47.3 |", "12/08-12/14: 3 gaps, longest 47.3 s", "The recorder stopped for 812 s on 12/14.",
    "10/12 14:03:22 px=97012.5", "On 10th Dec the feed dropped 3 times, longest gap 47.3 s",
    '{"year": 2026, "month": 12, "day": 10, "px": 97012.5}', "{'year': 2026, 'month': 12, 'day': 10, 'px': 97012.5}",
    "if (ts.year, ts.month) == (2026, 12): gaps = 3", "datetime(2026, 12, d)  # 97012.5", "Date.UTC(2026, 11, 10, 14, 3, 22) // 97012.5",
    "10 d\u00e9c. 2026 14:03 px 97012.5", "10. Dez 14:03 px 97012.5", "10 dic 2026 14:03 px 97012.5", "46366 97012.5",
    "start=12%2F10%2F2026&px=97012.5", "build 20261210abcdef12 px 97012.5", "import feeds_dec10_restart  # 3 restarts",
    "day_index=20797 px=97012.5", "the frozen test produced 41 orders", "during the test window the feed dropped 3 times",
    "the daily 5 pm study read 97012.5", "rows of the 5pm BTC study: 1203442", "the independent test: 41 orders",
]


@pytest.mark.parametrize("line", DECEMBER_2026)
def test_december_2026_is_recognized_in_every_form_and_its_numbers_stay_masked_when_the_file_is_opened(line):
    assert im.names_the_period(line), repr(line)
    doc = f"# Before\n\nIntro 12345 kept.\n\n# The line\n\n{line}\n\n# After\n\nOutro 67890 kept.\n"
    out = im.apply_plan(doc, im.open_plan(doc, "prose")).split("\n")
    assert numerals(out[6]) == 0 and out[2] == "Intro 12345 kept." and out[10] == "Outro 67890 kept."


@pytest.mark.parametrize("line", [
    "2026-11-20T14:03:22Z px", "t=1790000123", "KXBTC15M-26NOV201215-15", "Nov 20 14:03:22 host x", "2027-01-05 09:30 px",
    "2025-12-10 14:03 index 97012.5 (a year before)", "version 1.26.12", "decimal 10 of 0.5", "decision", "Python 3.12",
    "Copyright 2026. Collection started in 2025.", "12 months of history", "10 decimals: 0.1234567891", "the 15-minute markets",
    "def dec(value) -> Decimal:", "v = stage(i_dec, left, means[i_dec, 4])", "self.sealed[rec['path']] = rec", "Seal closed files hourly",
    "sha256 8e36bafb21613abfe7b78426057f42ef1481ad32a8bdb75509dccb7fb0bd27d0", "--hash=sha256:1797000123abcdef0123abcdef00000000000000000000000000000000000000",
    "https://files.pythonhosted.org/packages/12/9b/abc/x.whl", "https://files.pythonhosted.org/packages/12/09/abc/x.whl",
    "backoff 0.5 s doubling to 60 s, 30 attempts", "Kraken v2 book depth 100, checksum crc32", "2026-11-29 to 2026-11-30",
    "fee 0.07 rounded up to the cent", "every 15 s, at most 299 candles per request", "1,203,442 trades", "t=1796000000 (late November)",
    "a ratio of 3/12 of the runs", "unit test data in tests/fixtures", "the service restarts at 5 pm", "the 2nd decimal place",
    "codec10 profile", "the test suite ran 411 tests", "12/10.5 ms",
])
def test_what_is_not_december_2026_is_not_taken_for_it(line):
    assert not im.names_the_period(line), repr(line)


@pytest.mark.parametrize("path", ["recordings/2026-12-10/README.md", "logs/20261210.txt", "books/KXBTC15M-26DEC101215-15.json",
                                  "rec_1797000123.md", "notes/Dec 10 summary.md", "day/2026-12-10T14/notes.md", "2026-12/notes.md",
                                  "recordings/2026/12/10/summary.md", "logs/2026/12/collector.txt", "logs/collector-12-10.txt",
                                  "studies/5pm_study/results.md"])
def test_a_file_filed_under_december_2026_is_never_written_even_masked(tmp_path, path):
    z, digest, art, rec = imported(tmp_path, dict(OPS, **{path: b"# nothing dated in here\n", "notes/2026-11-20.md": b"a development day\n",
                                                          "docs/sealed_files.md": b"how the recorder seals files\n"}))
    written = on_disk(rec["masked_copies"])
    assert "masked/" + path not in ["masked/" + w for w in written] and path not in written
    assert "notes/2026-11-20.md" in written and "docs/sealed_files.md" in written
    out = next(x for x in rec["left_in_the_archive"] if x.get("period"))
    assert out["path"] == im.mask_numerals(path) and "its path names December 2026" in out["why"]       # shown masked, even in the record
    assert rec["left_because_the_path_names_the_period"] == 1
    assert path.encode() not in everything_under(art) or not any(c.isdigit() for c in path)


@pytest.mark.parametrize("line,held", [
    (b"-----BEGIN RSA PRIVATE KEY-----", True), (b"-----BEGIN PRIVATE KEY-----", True),
    (b'api_key = "a8f3k2j4h5g6d7s8a9q0w1e2r3t4"', True), (b"Authorization: Bearer abcDEF123456ghiJKL789012", True),
    (b"KALSHI_KEY_ID=3f2a1b4c-5d6e-7f80-9a1b-2c3d4e5f6a7b", True), (b"aws key AKIAIOSFODNN7EXAMPLE in the old config", True),
    (b"password: hunter2", True), (b'db_password = "S3cret!pw"', True), (b"postgres://collector:Tr0ub4dor@db.internal/x", True),
    (b"token ghp_abcdefghijklmnopqrstuvwxyz0123456789 was used", True), (b"slack xoxb-1234567890-abcdefghij", True),
    (b"jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop", True),
    (b"-----BEGIN OPENSSH PRIVATE KEY-----", True), (b"  key: -----BEGIN PGP PRIVATE KEY BLOCK-----", True),
    (b"export KALSHI_API_KEY=3f2a1b4c-5d6e-7f80-9a1b-2c3d4e5f6a7b", True), (b'"apiSecret": "a8f3k2j4h5g6d7s8a9q0w1e2r3t4"', True),
    (b"password: ${DB_PASS}", False), (b'password = os.environ["DB_PASS"]', False), (b"Password: ********", False),
    (b"password: taken from the environment", False), (b"https://user:password@example.com/path", False),
    (b"secret = compute_hmac(key, msg)", False), (b"token = get_token()", False),
    (b'api_key = "YOUR_API_KEY_GOES_HERE_PLEASE"', False), (b'api_key = os.environ["COLLECTOR_KEY_NAME"]', False),
    (b"the token is read from the environment, never from a file", False),
    (b'"sha256": "8e36bafb21613abfe7b78426057f42ef1481ad32a8bdb75509dccb7fb0bd27d0"', False),
])
def test_a_file_that_looks_as_if_it_held_a_credential_is_never_written_even_masked(tmp_path, line, held):
    z, digest, art, rec = imported(tmp_path, dict(OPS, **{"config/collector.toml": b"# settings\n" + line + b"\n"}))
    assert ("config/collector.toml" in on_disk(rec["masked_copies"])) is (not held)
    assert rec["left_because_of_a_credential"] == (1 if held else 0)
    if held:
        out = next(x for x in rec["left_in_the_archive"] if x["path"] == "config/collector.toml")
        assert out["credential"] is True and out["lines"] == [2]
        assert line not in everything_under(art) and im.mask_numerals(line.decode()).encode() not in everything_under(art)
        with pytest.raises(im.ImportRejected, match="not among the files"):
            im.open_handoff_file(z, digest, art, "config/collector.toml", "the masked copy is a settings file only")


NOTES = """# Collector notes

The collector reconnects after 5 s, doubling to 60 s, and gives up after 30 attempts.

During December the feed dropped 3 times; the longest gap was 47.3 s.
It came back each time within 90 s.

| day | gaps | longest |
|---|---|---|
| 2026-12-10 | 2 | 47.3 |
| 11 | 1 | 12.5 |

Gaps in the block, by venue:

coinbase 4, kraken 7

Health on 2026-12-15:

```
{"gaps": 3, "max_gap_s": 47.3}

{"gaps": 1, "max_gap_s": 21.9}
```

## 2026-12-14 incident

The recorder stopped for 812 s.

### Cause

Disk 4411 full.

## Settings

Depth 100 levels, every 15 s.
"""


def test_opening_a_document_keeps_every_block_that_names_the_period_masked(tmp_path):
    z, digest, art, rec = imported(tmp_path, dict(OPS, **{"docs/NOTES.md": NOTES.encode()}))
    log = im.open_handoff_file(z, f"EXPECTED_SHA256={digest}", art, "docs/NOTES.md", "the masked copy is notes on reconnection settings", at=1)
    with open(log["written_to"], encoding="utf-8") as fh:
        text = fh.read()
    assert log["written_to"] == os.path.join(rec["open_copies"], "docs", "NOTES.md") and not os.stat(log["written_to"]).st_mode & stat.S_IWUSR
    for kept in ("after 5 s, doubling to 60 s, and gives up after 30 attempts", "Depth 100 levels, every 15 s."):
        assert kept in text                                                             # what does not name the period: as written
    for gone in ("47.3", "90 s", "12.5", "coinbase 4", "21.9", "812", "4411", "2026"):
        assert gone not in text, gone                                                   # the paragraph, the table, what a colon introduces,
    assert "coinbase #, kraken #" in text and "The recorder stopped for ### s." in text  # the fenced block, the whole section of a heading
    assert text.count("\n") == NOTES.count("\n") and len(text) == len(NOTES)            # line for line, character for character
    assert log["kept_masked"] == [[5, 32]] and log["lines_kept_masked"] == 28          # from line 5 to the next heading it does not name
    with open(os.path.join(art, f"HANDOFF_OPENED-{digest[:16]}.jsonl")) as fh:
        entries = [json.loads(x) for x in fh]
    assert entries == [log] and entries[0]["reason"] == "the masked copy is notes on reconnection settings" and entries[0]["opened_at"] == 1
    with pytest.raises(im.ImportRejected, match="already open"):
        im.open_handoff_file(z, digest, art, "docs/NOTES.md", "the masked copy is notes on reconnection settings")


def test_opening_json_masks_the_whole_document_when_anything_in_it_names_the_period(tmp_path):
    doc = {"made": "2026-12-21",
           "collector": {"backoff_s": 0.5, "max_backoff_s": 60, "venues": ["coinbase", "kraken"]},
           "days": ["2026-12-08", "2026-12-09"], "gaps": [3, 5],
           "by_day": {"2026-12-10": {"gaps": 2, "longest_s": 47.3}, "2026-11-20": {"gaps": 1, "longest_s": 8.5}},
           "trades": {"t": [1797000123456, 1797000124456], "px": [97013.5, 97014.5]},
           "note": "the collector was restarted after a disk filled up on 2026-12-14, which took 812 s"}
    shapes = [doc,                                                                    # and the shapes an independent review tried
              {"type": "ticker", "ts": 1797000123456, "price": 97012.5, "book": {"bid": 97012.0, "ask": 97013.0, "bid_size": 0.5}},
              {"generated_at": "2026-12-15T00:00:05Z", "health": {"gaps": 3, "longest_s": 47.3}},
              {"month": "2026-12", "by_day": {"10": {"gaps": 2, "longest_s": 47.3}}},
              {"days": ["2026-12-08"], "stats": {"gaps": [3, 5]}},
              [{"meta": {"day": "2026-12-10"}, "stats": {"gaps": 2, "longest_s": 47.3}}],
              {"window": {"start": "2026-12-08"}, "metrics": {"gaps": 3}},
              {"incident": {"what": "recorder stopped after the disk filled on 2026-12-14", "stopped_s": 812, "lost_rows": 44120}}]
    for d in shapes:
        text = json.dumps(d, indent=2)
        assert im.apply_plan(text, im.open_plan(text, "json")) == im.mask_numerals(text)        # one document, masked whole
    settings = json.dumps({"collector": {"backoff_s": 0.5, "max_backoff_s": 60}, "made": "2026-11-20"}, indent=2)
    assert im.apply_plan(settings, im.open_plan(settings, "json")) == settings                # naming nothing: as written
    broken = '{"day": "2026-12-10",\n "px": 97012.5,\n\n "other": 1\n'                     # not JSON: the text rules
    assert "97012.5" not in im.apply_plan(broken, im.open_plan(broken, "json"))


PY = '''"""Collector settings.

The recorder ran through December; see the notes.
Nothing here is data of that month: 17 restarts.
"""

BACKOFF_S = 0.5
MAX_BACKOFF_S = 60

DAILY = {
    "2026-12-10": {
        "gaps": 2,

        "longest_s": 47.3,
    },
}

DAYS = ["2026-12-08", "2026-12-09"]
GAPS = [3, 5]


def depth():
    return 100
'''


def test_opening_source_text_and_configuration_masks_the_block_and_its_neighbours(tmp_path):
    out = im.apply_plan(PY, im.open_plan(PY, "python"))
    assert "return 100" in out and '"""Collector settings.' in out
    assert "BACKOFF_S = #.#" in out and "MAX_BACKOFF_S = ##" in out        # the paragraph a docstring that names December introduces
    for gone in ("17 restarts", "47.3", "GAPS = [3, 5]", "2026"):
        assert gone not in out, gone
    toml = "[collector]\nbackoff_s = 0.5\n\n[day.2026-12-10]\ngaps = 2\n\nlongest_s = 47.3\n\n[settings]\ndepth = 100\n"
    out = im.apply_plan(toml, im.open_plan(toml, "text"))
    assert "backoff_s = 0.5" in out and "depth = 100" in out and "47.3" not in out and "gaps = #" in out
    yaml = "collector:\n  backoff_s: 0.5\n\ndays:\n  - 2026-12-08\n  - 2026-12-09\nseen:\n  - 41\n\nreconnect:\n  max_s: 60\n"
    out = im.apply_plan(yaml, im.open_plan(yaml, "text"))
    assert "backoff_s: 0.5" in out and "max_s: 60" in out and "- ##" in out and "41" not in out
    service = "[Service]\nExecStart=/usr/bin/true\nRestartSec=5\n"
    assert im.apply_plan(service, im.open_plan(service, "text")) == service                  # nothing named: nothing masked


# shapes an independent review found leaking with the first rules: a line that names the period, numbers beside it
REVIEWED_SHAPES = [
    ("Collector health report\nDate: 2026-12-15\n\nMessages: 1203442\nGaps: 3\nLongest gap: 47.3 s\n", "prose"),
    ("2026-12-14 incident\n===================\n\nThe recorder stopped for 812 s and lost 44120 rows.\n", "prose"),
    ("## 2026-12-14 incident\n\nWhat we ran:\n\n```bash\n# restart the recorder\nsudo systemctl restart recorder\n```\n\n"
     "The recorder stopped for 812 s and lost 44120 rows.\n", "prose"),
    ("Gaps in the week of 2026-12-08:\n\n- coinbase: 4 gaps, longest 47.3 s\n\n- kraken: 7 gaps, longest 21.9 s\n", "prose"),
    ("**Gaps per day, 2026-12-08 to 2026-12-14**\n\n| day | gaps | longest_s |\n|---|---|---|\n| Tue | 2 | 47.3 |\n", "prose"),
    ("| day | gaps | longest_s |\n|---|---|---|\n| Tue | 2 | 47.3 |\n\n*Gaps per day, 2026-12-08 to 2026-12-14*\n", "prose"),
    ("# Measured on the collector, 2026-12-08 to 2026-12-14:\n\nGAP_P99_S = 47.3\nMSGS_PER_S = 812\n", "python"),
    ("# Measured on the collector, 2026-12-08 to 2026-12-14\n\nGAP_P99_S = 47.3\n", "python"),
    ('CALIB = {\n    "day": "2026-12-10",\n\n    "gap_p99_s": 47.3,\n}\n', "python"),
    ('class Calib:\n    """Measured 2026-12-08 to 2026-12-14."""\n\n    GAP_P99_S = 47.3\n', "python"),
    ('"""Calibration of the collector, 2026-12-08 to 2026-12-14."""\n\nGAP_P99_S = 47.3\n', "python"),
    ("[last_run]\nstarted = 2026-12-15T00:00:05Z\n\nrows = 1203442\ngaps = 3\n", "text"),
    ("last_run:\n  date: 2026-12-15\n\n  rows: 1203442\n", "text"),
    ("[2026-12-10 14:03:22] book snapshot KXBTC15M\nyes_bid=57 yes_ask=59\n\nno_bid=41 no_ask=43\n", "text"),
]


@pytest.mark.parametrize("text,kind", REVIEWED_SHAPES)
def test_numbers_beside_a_line_that_names_the_period_stay_masked_when_the_file_is_opened(text, kind):
    assert numerals(im.apply_plan(text, im.open_plan(text, kind))) == 0


def test_the_scans_take_linear_time_on_long_lines_and_long_files():
    import time
    t0 = time.perf_counter()
    for line in ("kxbtc15m-" * 11200, "a." * 100000, "-eyJ" * 50000, "-xoxb" * 40000, "http://a" * 30000):
        assert not im._credential(line)
    assert len(im.open_plan("gaps:\n" + "  - 2026-12-10T14:03:22Z 47.3\n" * 33000, "text")) == 33001
    assert len(im.open_plan("## 2026-12-10\n" * 20000, "prose")) == 20001
    assert time.perf_counter() - t0 < 15                                  # scans that were quadratic took minutes on these


def test_a_refusal_or_a_record_never_shows_what_names_the_period(tmp_path):
    for n, (extra, why) in enumerate([([("logs/2026-12-10T14:03:22Z.md", b"x")], "unsafe"),
                                      ([("notes/2026-12-10_PNL_+3.42.md", b"a"), ("NOTES/2026-12-10_PNL_+3.42.md", b"b")], "duplicate"),
                                      ([("recordings/2026-12-10/books.json", b"0" * (3 * 1024 * 1024))], "expansion")]):
        z, digest = handoff(tmp_path, extra=extra, name=f"r{n}.zip")
        with pytest.raises(im.ImportRejected, match=why) as e:
            im.import_handoff(z, digest, str(tmp_path / f"a{n}"))
        assert "2026" not in str(e.value) and "12-10" not in str(e.value), str(e.value)
    man = {"files": [{"path": "README.md", "sha256": hashlib.sha256(b"# ops\n").hexdigest(), "bytes": 6}],
           "recordings/2026-12-10T14:03:22Z_gap_47.3s.parquet": "1" * 64,
           "again": {"path": "recordings/2026-12-10T14:03:22Z_gap_47.3s.parquet", "sha256": "2" * 64}}
    z, digest = build(tmp_path, files={"README.md": b"# ops\n"}, manifest=man, name="m.zip")
    with pytest.raises(im.ImportRejected, match="two different hashes") as e:
        im.import_handoff(z, digest, str(tmp_path / "a3"))
    assert "2026" not in str(e.value) and "47.3" not in str(e.value)
    src = b"from calib_20261215 import GAP_P99_S\nimport feeds_dec10_restart\nimport socket\n"
    z, digest, art, rec = imported(tmp_path, dict(OPS, **{"collector/calib.py": src}))
    assert {"calib_########", "feeds_dec##_restart", "socket"} <= set(rec["python"]["third_party_imports"])
    assert b"20261215" not in everything_under(art) and b"dec10" not in everything_under(art)


def test_the_bytes_that_are_verified_are_the_bytes_that_are_unpacked(tmp_path, monkeypatch):
    z, digest = handoff(tmp_path)
    seen, real = [], zipfile.ZipFile

    def spy(f, *a, **k):
        seen.append(f)
        return real(f, *a, **k)
    monkeypatch.setattr(zipfile, "ZipFile", spy)
    rec = im.import_handoff(z, digest, str(tmp_path / "artifacts"))
    im.open_handoff_file(z, digest, str(tmp_path / "artifacts"), "README.md", "the masked copy is an overview of the collector")
    assert len(seen) == 2 and all(isinstance(f, io.BytesIO) for f in seen)              # never the file a second time
    assert rec["outer_sha256"] == digest


def test_the_record_is_read_only_and_an_edited_record_cannot_open_what_the_import_left_out(tmp_path):
    files = dict(OPS, **{"config/collector.toml": b'api_key = "a8f3k2j4h5g6d7s8a9q0w1e2r3t4"\n', "samples/books.csv": b"t,bid\n1,2\n",
                         "docs/collector-12-10.md": b"14:03 index 97012.5\n"})
    z, digest, art, rec = imported(tmp_path, files)
    record = os.path.join(art, f"HANDOFF_RECORD-{digest[:16]}.json")
    assert not os.stat(record).st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    with open(record) as fh:
        changed = json.load(fh)
    assert {x["path"] for x in changed["left_in_the_archive"]} == {"config/collector.toml", "samples/books.csv", "docs/collector-##-##.md"}
    changed["written"] += [dict(x, kind="text", lines=1) for x in changed["left_in_the_archive"]]   # as if they had been written
    os.chmod(record, 0o644)
    with open(record, "w") as fh:
        json.dump(changed, fh)
    for path, why in (("config/collector.toml", "credential"), ("samples/books.csv", "not a document"),
                      ("docs/collector-##-##.md", "differs from the import record")):
        with pytest.raises(im.ImportRejected, match=why):
            im.open_handoff_file(z, digest, art, path, "the masked copy is a configuration file")
    assert not os.path.exists(rec["open_copies"])                                      # everything is decided again from the archive
    masked = os.path.join(rec["masked_copies"], "README.md")
    os.chmod(masked, 0o644)
    with open(masked, "w") as fh:
        fh.write("not what the import wrote\n")
    with pytest.raises(im.ImportRejected, match="masked copy"):
        im.open_handoff_file(z, digest, art, "README.md", "the masked copy is an overview of the collector")
    assert not os.path.exists(rec["open_copies"])


def test_an_opening_that_cannot_be_completed_or_recorded_leaves_no_open_copy(tmp_path, monkeypatch):
    z, digest, art, rec = imported(tmp_path)
    reason = "the masked copy is an overview of the collector"
    real, fail = os.chmod, {"on": True}

    def chmod(path, mode):
        if fail["on"] and os.sep + "open" + os.sep in str(path):
            raise OSError("simulated failure")
        return real(path, mode)
    monkeypatch.setattr(os, "chmod", chmod)
    with pytest.raises(OSError, match="simulated"):
        im.open_handoff_file(z, digest, art, "README.md", reason)
    log = os.path.join(art, f"HANDOFF_OPENED-{digest[:16]}.jsonl")
    assert not os.path.exists(os.path.join(rec["open_copies"], "README.md")) and not os.path.exists(log)
    fail["on"] = False
    os.makedirs(log)                                                                   # the log cannot be written
    with pytest.raises(OSError):
        im.open_handoff_file(z, digest, art, "README.md", reason)
    assert not os.path.exists(os.path.join(rec["open_copies"], "README.md"))           # so the copy is not left
    os.rmdir(log)
    opened = im.open_handoff_file(z, digest, art, "README.md", reason)                 # and a later attempt is a clean one
    assert os.path.exists(opened["written_to"]) and os.path.isfile(log)


def test_only_a_file_written_masked_is_opened_only_once_only_with_a_reason_and_only_as_recorded(tmp_path):
    z, digest = handoff(tmp_path, dict(OPS, **{"samples/books.csv": b"t,bid\n1,2\n"}))
    art = str(tmp_path / "artifacts")
    with pytest.raises(im.ImportRejected, match="has not been imported"):
        im.open_handoff_file(z, digest, art, "README.md", "the masked copy is documentation only")
    rec = im.import_handoff(z, digest, art)
    for path in ("samples/books.csv", "nothing/there.md", "../README.md"):
        with pytest.raises(im.ImportRejected, match="not among the files"):
            im.open_handoff_file(z, digest, art, path, "the masked copy is documentation only")
    for reason in ("", "   ", "looks fine"):
        with pytest.raises(im.ImportRejected, match="at least"):
            im.open_handoff_file(z, digest, art, "README.md", reason)
    record = os.path.join(art, f"HANDOFF_RECORD-{digest[:16]}.json")
    with open(record) as fh:
        changed = json.load(fh)
    next(w for w in changed["written"] if w["path"] == "README.md")["sha256"] = "0" * 64
    os.chmod(record, 0o644)
    with open(record, "w") as fh:
        json.dump(changed, fh)
    with pytest.raises(im.ImportRejected, match="differs from the import record"):
        im.open_handoff_file(z, digest, art, "README.md", "the masked copy is documentation only")
    assert not os.path.exists(rec["open_copies"])                                         # nothing was opened by any of these
    log = im.open_handoff_file(z, digest, art, "docs/RECONNECT.md", "the masked copy is a reconnection note")
    with open(log["written_to"]) as fh:
        assert fh.read() == "Reconnect after 5 s, then 10 s.\n" and log["kept_masked"] == []


def _special(name, kind):
    zi = zipfile.ZipInfo(name)
    if kind == "link":
        zi.external_attr = (stat.S_IFLNK | 0o777) << 16
    elif kind == "encrypted":
        zi.flag_bits |= 0x1
    elif kind == "device":
        zi.external_attr = (stat.S_IFCHR | 0o600) << 16
    return zi


@pytest.mark.parametrize("extra,why", [
    ([("../evil.md", b"x")], "unsafe"), ([("/abs.md", b"x")], "unsafe"), ([("docs/../../e.md", b"x")], "unsafe"),
    ([("docs\\e.md", b"x")], "unsafe"), ([("docs/c:e.md", b"x")], "unsafe"), ([("docs/caf\u00e9.md", b"x")], "unsafe"),
    ([("docs//e.md", b"x")], "unsafe"), ([("docs/./e.md", b"x")], "unsafe"), ([("docs/tab\tname.md", b"x")], "unsafe"),
    ([("readme.MD", b"x")], "duplicate"), ([("docs/reconnect.md", b"x")], "duplicate"),
    ([_special("docs/link.md", "link")], "regular"), ([_special("docs/dev.md", "device")], "regular"),
    ([("README.md/under.md", b"x")], "lies under"),
    ([("docs/bomb.json", b"0" * (3 * 1024 * 1024))], "expansion"), ([("docs/" + "a" * 300 + ".md", b"x")], "unsafe"),
])
def test_an_unsafe_handoff_is_rejected_before_anything_is_written(tmp_path, extra, why):
    z, digest = handoff(tmp_path, extra=extra)
    art = tmp_path / "artifacts"
    with pytest.raises(im.ImportRejected, match=why):
        im.import_handoff(z, digest, str(art))
    assert not art.exists() or os.listdir(art) == []
    assert not (tmp_path / "evil.md").exists()


def test_an_encrypted_entry_too_many_entries_and_an_archive_that_is_not_one_are_rejected(tmp_path):
    path = tmp_path / "enc.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("README.md", b"x")
    raw = bytearray(path.read_bytes())
    for sig, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):                     # set the "encrypted" bit in both headers
        i = raw.find(sig)
        raw[i + at] |= 0x1
    path.write_bytes(bytes(raw))
    with pytest.raises(im.ImportRejected, match="encrypted"):
        im.import_handoff(str(path), im.sha256_file(str(path)), str(tmp_path / "a0"))
    z, digest = handoff(tmp_path, {f"docs/f{i}.md": b"x" for i in range(im.HANDOFF_MAX_ENTRIES + 1)}, name="many.zip")
    with pytest.raises(im.ImportRejected, match="entry count"):
        im.import_handoff(z, digest, str(tmp_path / "a1"))
    junk = tmp_path / "junk.zip"
    junk.write_bytes(b"this is not an archive at all")
    with pytest.raises(im.ImportRejected, match="cannot be read"):
        im.import_handoff(str(junk), im.sha256_file(str(junk)), str(tmp_path / "a2"))
    for a in ("a0", "a1", "a2"):
        assert not (tmp_path / a).exists() or os.listdir(tmp_path / a) == []


def test_a_folder_named_by_an_entry_of_its_own_is_accepted_and_never_written_as_such(tmp_path):
    path = tmp_path / "d.zip"
    files = {"README.md": b"# ops\n", "docs/a.md": b"a\n"}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("docs/", b"")
        zf.writestr("empty/", b"")
        for p, b in files.items():
            zf.writestr(p, b)
        zf.writestr("MANIFEST.json", json.dumps({"files": [{"path": p, "sha256": hashlib.sha256(b).hexdigest(), "bytes": len(b)} for p, b in files.items()]}))
    rec = im.import_handoff(str(path), im.sha256_file(str(path)), str(tmp_path / "artifacts"))
    assert on_disk(rec["masked_copies"]) == ["MANIFEST.json", "README.md", "docs/a.md"]
    assert not os.path.exists(os.path.join(rec["masked_copies"], "empty"))


@pytest.mark.parametrize("case", ["tampered", "unlisted", "absent", "wrong size", "not json"])
def test_the_manifest_must_cover_a_handoff_exactly(tmp_path, case):
    files = {"README.md": b"# ops\n", "docs/a.md": b"a\n"}
    man = {"files": [{"path": p, "sha256": hashlib.sha256(b).hexdigest(), "bytes": len(b)} for p, b in files.items()]}
    if case == "tampered":
        man["files"][1]["sha256"] = "0" * 64
    elif case == "unlisted":
        del man["files"][1]
    elif case == "absent":
        man["files"].append({"path": "docs/gone.md", "sha256": "1" * 64, "bytes": 3})
    elif case == "wrong size":
        man["files"][1]["bytes"] = 99
    path = tmp_path / "m.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for p, b in files.items():
            zf.writestr(p, b)
        zf.writestr("MANIFEST.json", b"{not json" if case == "not json" else json.dumps(man))
    art = tmp_path / "artifacts"
    with pytest.raises(im.ImportRejected, match="MANIFEST|manifest"):
        im.import_handoff(str(path), im.sha256_file(str(path)), str(art))
    assert not art.exists() or os.listdir(art) == []


def test_a_manifest_that_names_the_period_never_shows_it_in_a_refusal(tmp_path):
    files = {"README.md": b"# ops\n"}
    man = {"files": [{"path": "README.md", "sha256": hashlib.sha256(b"# ops\n").hexdigest(), "bytes": 6},
                     {"path": "recordings/2026-12-10/books.csv", "sha256": "1" * 64, "bytes": 3}]}
    z, digest = build(tmp_path, files=files, manifest=man)
    with pytest.raises(im.ImportRejected, match="manifest") as e:
        im.import_handoff(z, digest, str(tmp_path / "artifacts"))
    assert "2026-12-10" not in str(e.value) and "recordings/####-##-##/books.csv" in str(e.value)


def test_without_a_manifest_nothing_is_written_unless_the_owner_accepts_the_outer_digest_alone(tmp_path):
    z, digest = handoff(tmp_path, manifest=False)
    art = str(tmp_path / "artifacts")
    with pytest.raises(im.ImportRejected, match="--outer-digest-only"):
        im.import_handoff(z, digest, art)
    assert not os.path.exists(art) or os.listdir(art) == []
    rec = im.import_handoff(z, digest, art, outer_digest_only=True)
    assert rec["manifest"].startswith("ABSENT") and "--outer-digest-only" in rec["manifest"] and on_disk(rec["masked_copies"]) == sorted(OPS)


def test_a_write_that_fails_leaves_nothing_half_unpacked(tmp_path, monkeypatch):
    z, digest = handoff(tmp_path)
    art = str(tmp_path / "artifacts")
    os.makedirs(art)
    real, n = os.chmod, {"n": 0}

    def chmod(path, mode):
        n["n"] += 1
        if n["n"] == 3:
            raise OSError("no space left on device")
        return real(path, mode)
    monkeypatch.setattr(os, "chmod", chmod)
    with pytest.raises(OSError):
        im.import_handoff(z, digest, art)
    monkeypatch.setattr(os, "chmod", real)
    assert os.listdir(art) == []
    assert im.import_handoff(z, digest, art)["files_written_masked"] == len(OPS) + 1     # and the next attempt is a clean one


def test_source_text_that_cannot_be_parsed_is_reported_and_never_ends_the_import(tmp_path):
    deep = b"x = " + b"(" * 3000 + b"1" + b")" * 3000 + b"\n"
    z, digest, art, rec = imported(tmp_path, dict(OPS, **{"collector/deep.py": deep, "collector/broken.py": b"def (:\n"}))
    found = " ".join(rec["python"]["findings"])
    assert "collector/deep.py: cannot parse" in found and "collector/broken.py: cannot parse" in found and rec["python"]["python_files"] == 3


def test_the_import_handoff_and_handoff_open_commands(tmp_path, capsys):
    from kalshi_trading import cli
    z, digest = handoff(tmp_path, dict(OPS, **{"logs/2026-12-10.md": b"14:03 index 97012.5\n"}))
    cfg = tmp_path / "kt.toml"
    cfg.write_text(f'state_dir = "{tmp_path / "state"}"\nartifacts_dir = "{tmp_path / "artifacts"}"\n')
    base = ["--config", str(cfg)]
    assert cli.main(base + ["import-handoff", "--zip", z]) == 2
    assert "Nothing was opened" in capsys.readouterr().out and not (tmp_path / "artifacts").exists()
    assert cli.main(base + ["import-handoff", "--zip", z, "--expected", "EXPECTED_SHA256=" + "0" * 64]) == 2
    assert "archive not opened" in capsys.readouterr().err
    assert cli.main(base + ["import-handoff", "--zip", z, "--expected", f"EXPECTED_SHA256={digest}"]) == 0
    out = capsys.readouterr().out
    assert '"status": "EXTRACTED_MASKED_FOR_READING"' in out and "LEFT IN THE ARCHIVE  logs/####-##-##.md" in out
    assert "97012.5" not in out and "2026-12-10" not in out and "Nothing from the archive was executed" in out
    line = tmp_path / "expected.txt"
    line.write_text(f"EXPECTED_SHA256={digest}\n")
    assert cli.main(base + ["import-handoff", "--zip", z, "--expected-file", str(line)]) == 2       # already unpacked: refused
    assert "already exists" in capsys.readouterr().err
    assert cli.main(base + ["handoff-open", "--zip", z, "--path", "README.md", "--reason", "the masked copy is documentation"]) == 2
    assert "Nothing was opened" in capsys.readouterr().out
    assert cli.main(base + ["handoff-open", "--zip", z, "--expected-file", str(line), "--path", "README.md",
                            "--reason", "the masked copy is an overview of the collector"]) == 0
    out = capsys.readouterr().out
    assert '"lines_kept_masked": 5' in out and "Blocks that name December 2026" in out
    with open(os.path.join(tmp_path, "artifacts", "ops-handoff-" + digest[:16], "open", "README.md")) as fh:
        opened = fh.read()
    assert "doubling to 60 s" in opened and "2026-12-08" not in opened and "1796601600" not in opened

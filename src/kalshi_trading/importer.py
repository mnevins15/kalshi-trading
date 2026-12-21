"""Verified import of the private strategy handoff archive.

Order of operations (nothing in the archive is executed or loaded as a model here):
  1. SHA-256 of the outer file is compared with the separately supplied value
     BEFORE the file is opened as an archive.
  2. Every entry is vetted (paths, duplicates, links, types, sizes, expansion)
     before anything is written, then extracted into a brand-new directory.
  3. MANIFEST.json must cover every payload file and every hash must match.
  4. A static review report is written. Status is EXTRACTED_PENDING_REVIEW until
     the owner approves it, which writes the pinned APPROVED_MODEL.json.
"""
from __future__ import annotations

import ast
import bisect
import hashlib
import hmac
import io
import json
import os
import re
import stat
import shutil
import time
import unicodedata
import zipfile
import zlib
from datetime import datetime, timezone

MAX_ENTRIES = 400
MAX_FILE = 16 * 1024 * 1024
MAX_TOTAL = 64 * 1024 * 1024
MAX_RATIO = 200
ALLOWED_EXT = {".md", ".json", ".py", ".txt", ".toml", ".lock", ".sh"}
ALLOWED_TOP = {"LIMITATIONS.md", "MANIFEST.json", "README.md", "RESEARCH_NOTES.md", "STRATEGY.md",
               "env", "fixtures", "frozen", "reference", "shims", "tools", "verification"}
MANIFEST = "MANIFEST.json"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
RISKY_IMPORTS = {"pickle", "cPickle", "marshal", "shelve", "dill", "joblib", "cloudpickle", "subprocess", "socket",
                 "ctypes", "requests", "urllib", "http", "httpx", "aiohttp", "websockets", "importlib", "os", "sys",
                 "shutil", "boto3", "google"}
RISKY_CALLS = {"eval", "exec", "compile", "__import__", "open"}


class ImportRejected(Exception):
    pass


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_expected(text: str) -> str:
    """Accept 'EXPECTED_SHA256=<hex>', '<hex>  filename' or a bare digest. Exactly one digest must be present."""
    found = re.findall(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])", text)
    if len(found) != 1:
        raise ImportRejected("expected-digest input must contain exactly one 64-hex SHA-256 value")
    return found[0].lower()


def vet_entries(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    infos = zf.infolist()
    if not infos or len(infos) > MAX_ENTRIES:
        raise ImportRejected(f"unexpected entry count {len(infos)}")
    seen, total, out = set(), 0, []
    for i in infos:
        name = i.filename
        if i.is_dir():
            raise ImportRejected(f"explicit directory entry not expected: {name!r}")
        if (not name or name.startswith(("/", "\\")) or "\\" in name or "\x00" in name or ":" in name
                or any(p in ("", ".", "..") for p in name.split("/")) or not name.isascii()):
            raise ImportRejected(f"unsafe path: {name!r}")
        key = name.lower()
        if key in seen:
            raise ImportRejected(f"duplicate entry: {name!r}")
        seen.add(key)
        mode = i.external_attr >> 16
        if stat.S_IFMT(mode) not in (0, stat.S_IFREG):     # type bits absent or regular file only
            raise ImportRejected(f"not a regular file (link or special): {name!r}")
        if i.flag_bits & 0x1:
            raise ImportRejected(f"encrypted entry: {name!r}")
        if i.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ImportRejected(f"unexpected compression: {name!r}")
        if name.split("/")[0] not in ALLOWED_TOP:
            raise ImportRejected(f"unexpected content: {name!r}")
        if os.path.splitext(name)[1].lower() not in ALLOWED_EXT:
            raise ImportRejected(f"unexpected file type: {name!r}")
        if i.file_size > MAX_FILE or i.file_size > max(i.compress_size, 1) * MAX_RATIO:
            raise ImportRejected(f"excessive size or expansion: {name!r}")
        total += i.file_size
        if total > MAX_TOTAL:
            raise ImportRejected("archive expands beyond the allowed total size")
        out.append(i)
    if MANIFEST.lower() not in seen:
        raise ImportRejected("archive has no MANIFEST.json")
    return out


def manifest_hashes(obj) -> dict[str, str]:
    """Collect path -> sha256 from the manifest. Fails closed on anything ambiguous."""
    found: dict[str, str] = {}

    def add(path, digest):
        if not isinstance(path, str) or not isinstance(digest, str) or not _HEX64.match(digest.lower()):
            return
        if "/" not in path and "." not in path:
            return      # a digest-valued field such as "sha256": "...", not a file path
        if found.get(path, digest.lower()) != digest.lower():
            raise ImportRejected(f"manifest lists two different hashes for {path!r}")
        found[path] = digest.lower()

    def walk(o):
        if isinstance(o, dict):
            p = o.get("path") or o.get("name") or o.get("file")
            d = o.get("sha256") or o.get("digest") or o.get("hash")
            add(p, d)
            for k, v in o.items():
                if isinstance(v, str):
                    add(k, v)
                elif isinstance(v, dict) and isinstance(v.get("sha256"), str):
                    add(k, v["sha256"])
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(obj)
    return found


def payload_listing(man) -> tuple[dict[str, str], dict[str, int], dict[str, str]]:
    """(payload path -> sha256, payload path -> size, provenance path -> sha256).

    A manifest with a top-level "files" list of {path, sha256, bytes} names its payload exactly; any other
    path-like digest in it refers to something outside the archive (provenance) and is reported, not required.
    A manifest without that list falls back to treating every path-like digest as payload.
    """
    everything = manifest_hashes(man)
    files = man.get("files") if isinstance(man, dict) else None
    if not isinstance(files, list):
        return everything, {}, {}
    listed, sizes = {}, {}
    for f in files:
        if (not isinstance(f, dict) or not isinstance(f.get("path"), str) or not isinstance(f.get("sha256"), str)
                or not _HEX64.match(f["sha256"].lower()) or not isinstance(f.get("bytes"), int) or f["path"] in listed):
            raise ImportRejected("manifest 'files' entry is malformed or duplicated")
        listed[f["path"]], sizes[f["path"]] = f["sha256"].lower(), f["bytes"]
    return listed, sizes, {k: v for k, v in everything.items() if k not in listed}


def _review_source(rel: str, source: str, report: dict):
    """Static facts about one Python source text: imports and risky calls. Parses, never executes."""
    report["python_files"] += 1
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
        report["findings"].append(f"{rel}: cannot parse ({type(e).__name__}: {e})"[:300])
        return
    for node in ast.walk(tree):
        mods = []
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            mods = [node.module]
        for m in mods:
            top = m.split(".")[0]
            report["third_party_imports"].add(top)
            if top in RISKY_IMPORTS:
                report["findings"].append(f"{rel}:{node.lineno}: imports {m}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in RISKY_CALLS:
            report["findings"].append(f"{rel}:{node.lineno}: calls {node.func.id}()")


def static_review(root: str) -> dict:
    """Static facts for the human review: imports, risky calls, non-text payloads. Parses, never executes."""
    report = {"python_files": 0, "findings": [], "third_party_imports": set(), "data_files": []}
    for d, _, files in os.walk(root):
        for f in sorted(files):
            p = os.path.join(d, f)
            rel = os.path.relpath(p, root)
            if not f.endswith(".py"):
                if not f.endswith((".md", ".txt")):
                    report["data_files"].append(rel)
                continue
            try:
                with open(p, encoding="utf-8") as fh:
                    source = fh.read()
            except UnicodeDecodeError as e:
                report["python_files"] += 1
                report["findings"].append(f"{rel}: cannot parse ({type(e).__name__}: {e})"[:300])
                continue
            _review_source(rel, source, report)
    report["third_party_imports"] = sorted(report["third_party_imports"])
    return report


def static_review_sources(items) -> dict:
    """The same facts for (path, source text) pairs held in memory: nothing is written to be parsed."""
    report = {"python_files": 0, "findings": [], "third_party_imports": set(), "data_files": []}
    for rel, source in items:
        _review_source(rel, source, report)
    report["third_party_imports"] = sorted(report["third_party_imports"])
    return report


def import_archive(zip_path: str, expected_sha256: str, artifacts_dir: str) -> dict:
    expected = parse_expected(expected_sha256)
    actual = sha256_file(zip_path)
    if not hmac.compare_digest(actual, expected):
        raise ImportRejected("outer SHA-256 does not match the separately supplied value; archive not opened")
    dest = os.path.join(artifacts_dir, f"strategy-a-{actual[:16]}")
    if os.path.exists(dest):
        raise ImportRejected(f"{dest} already exists; refusing to extract over it")
    with zipfile.ZipFile(zip_path) as zf:
        infos = vet_entries(zf)
        os.makedirs(dest)
        real_dest = os.path.realpath(dest)
        hashes = {}
        for i in infos:
            target = os.path.realpath(os.path.join(dest, *i.filename.split("/")))
            if not target.startswith(real_dest + os.sep):
                raise ImportRejected(f"path escapes destination: {i.filename!r}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            h, n = hashlib.sha256(), 0
            with zf.open(i) as src, open(target, "xb") as out:
                while chunk := src.read(1 << 16):
                    n += len(chunk)
                    if n > i.file_size or n > MAX_FILE:
                        raise ImportRejected(f"entry larger than declared: {i.filename!r}")
                    h.update(chunk)
                    out.write(chunk)
            os.chmod(target, 0o444)       # read-only, never executable
            hashes[i.filename] = h.hexdigest()
    with open(os.path.join(dest, MANIFEST), encoding="utf-8") as fh:
        listed, sizes, provenance = payload_listing(json.load(fh))
    payload = {k: v for k, v in hashes.items() if k != MANIFEST}
    missing = sorted(set(payload) - set(listed))
    extra = sorted(set(listed) - set(payload))
    bad = sorted(k for k in payload if k in listed and (listed[k] != payload[k] or (
        k in sizes and sizes[k] != os.path.getsize(os.path.join(dest, *k.split("/"))))))
    record = dict(outer_sha256=actual, source_name=os.path.basename(zip_path), extracted_to=dest, files=len(hashes),
                  manifest_ok=not (missing or extra or bad), not_in_manifest=missing, missing_from_archive=extra,
                  hash_mismatch=bad, status="EXTRACTED_PENDING_REVIEW",
                  provenance_digests_not_in_archive=sorted(provenance))
    if not record["manifest_ok"]:
        record["status"] = "REJECTED_MANIFEST"
    else:
        record["static_review"] = static_review(dest)
    with open(os.path.join(artifacts_dir, f"IMPORT_RECORD-{actual[:16]}.json"), "w") as fh:
        json.dump(record, fh, indent=2, sort_keys=True)
    if not record["manifest_ok"]:
        raise ImportRejected(f"manifest check failed: not listed={missing[:5]} absent={extra[:5]} mismatched={bad[:5]}")
    return record


# What an approval can cover. The first three are granted together by `approve` ("limited"); real-money trading is a
# separate, later record with its own exact statement, and is never implied by the first.
LIMITED_SCOPE = ("infrastructure-development", "offline-replay", "paper-trading")
REAL_MONEY = "real-money-trading"
NOT_AUTHORIZED_BY_LIMITED = ("release of the protected test window", "real-money trading of Strategy A")
REAL_MONEY_STATEMENT = ("I approve real-money trading of Strategy A with the pinned model {d16} under the micro-pilot limits, "
                        "and I confirm the research side has released this model for that use")


def approve(artifacts_dir: str, outer_sha256: str, reviewed_by: str, version: str = "strategy-a-v1", *,
            statement: str = "", recorded_by: str = "", at: int | None = None) -> dict:
    """Owner approval after reviewing source, dependencies and serialization. Pins version + digest for
    infrastructure development, offline replay and paper trading ONLY. It does not release the protected window and
    it does not permit real-money trading of the strategy (see `approve_real_money`)."""
    rec_path = os.path.join(artifacts_dir, f"IMPORT_RECORD-{outer_sha256[:16]}.json")
    if not os.path.exists(rec_path):
        raise ImportRejected("no import record for that digest")
    with open(rec_path) as fh:
        rec = json.load(fh)
    if rec["outer_sha256"] != outer_sha256.lower() or rec["status"] != "EXTRACTED_PENDING_REVIEW":
        raise ImportRejected("import record does not match or is not pending review")
    if not reviewed_by.strip():
        raise ImportRejected("approval needs a reviewer name")
    pin = dict(version=version, outer_sha256=rec["outer_sha256"], path=rec["extracted_to"], reviewed_by=reviewed_by,
               scope=list(LIMITED_SCOPE), not_authorized=list(NOT_AUTHORIZED_BY_LIMITED), owner_statement=statement,
               recorded_by=recorded_by or reviewed_by, approved_at=int(time.time()) if at is None else at)
    with open(os.path.join(artifacts_dir, "APPROVED_MODEL.json"), "x") as fh:
        json.dump(pin, fh, indent=2, sort_keys=True)
    link_approved(artifacts_dir, pin["path"])
    return pin


APPROVED_LINK = "approved"


def link_approved(artifacts_dir: str, path: str) -> str:
    """`<artifacts>/approved` -> the approved folder: the fixed name the server's sandboxed strategy unit loads
    (deploy/systemd/kt-strategy@.service). A convenience only: the engine still re-hashes every file and compares what
    the strategy process says it loaded with the approval record."""
    link = os.path.join(artifacts_dir, APPROVED_LINK)
    target = os.path.relpath(os.path.realpath(path), os.path.realpath(artifacts_dir))
    tmp = f"{link}.tmp-{os.getpid()}"
    os.symlink(target, tmp)
    os.replace(tmp, link)
    return link


def approve_real_money(artifacts_dir: str, outer_sha256: str, statement: str, by: str, *, at: int | None = None) -> dict:
    """A SEPARATE owner record that extends an existing limited approval to real-money trading. Needs the exact
    statement for this digest. It arms nothing: the release acknowledgment, parity, shadow health, a reconciled
    Stage B and the single-use pilot authorization are all still required."""
    pin_path = os.path.join(artifacts_dir, "APPROVED_MODEL.json")
    if not os.path.exists(pin_path):
        raise ImportRejected("there is no limited approval to extend")
    with open(pin_path) as fh:
        pin = json.load(fh)
    if pin.get("outer_sha256") != outer_sha256.lower():
        raise ImportRejected("the approved artifact has a different digest")
    if statement.strip() != REAL_MONEY_STATEMENT.format(d16=outer_sha256[:16]):
        raise ImportRejected("the statement does not match the required text exactly")
    if not by.strip():
        raise ImportRejected("the approval needs the owner's name")
    rec = dict(outer_sha256=pin["outer_sha256"], scope=[REAL_MONEY], statement=statement.strip(), by=by,
               approved_at=int(time.time()) if at is None else at)
    with open(os.path.join(artifacts_dir, "REAL_MONEY_APPROVAL.json"), "x") as fh:
        json.dump(rec, fh, indent=2, sort_keys=True)
    return rec


# ============================================================================ an operational handoff: read, never run
#
# A second kind of package from research: documents, reference code and configuration ABOUT its data collection. It is
# not a model. Nothing in it is imported, executed, loaded or approved by this engine. It is taken in in two layers, so
# that nothing it may hold about the protected window is seen before a person has looked at the shape of each file.
#
#   IMPORT (`import_handoff`, all files at once):
#   1. The outer SHA-256 is compared with the separately supplied value BEFORE the file is opened as an archive.
#   2. Every entry is vetted before anything is written: paths, duplicates, links, encryption, sizes, expansion.
#   3. MANIFEST.json must list every other entry with its hash (the owner may accept the outer digest alone, and the
#      record then says so).
#   4. Documents, source text and configuration are written ONLY WITH EVERY NUMERAL MASKED, under `masked/`: no date,
#      time, price, count or result of any period can be read there; words and layout can. Not written at all, in any
#      form: what is not a document by its name (recordings, databases, binaries), a file whose path names December
#      2026, a file that looks as if it held a credential (the record gives line numbers, never text).
#   OPEN (`open_handoff_file`, one file at a time, deliberately):
#   5. A file whose masked copy shows documentation, code or configuration, and nothing that reports the protected
#      period, may be opened. Everything the import decided is decided again from the verified archive (the record is
#      only an index), and the file is written under `open/` with its numerals EXCEPT around every line that names
#      December 2026, the protected period or the daily 5 pm study: in prose, from that line's paragraph to the next
#      heading, with a table or block just before it, and the whole section of a heading that names it; in code and
#      configuration, its paragraph, its indented block, the function, class or top-level statement it is in, its
#      [section], and the next paragraph when it introduces one (a comment, a docstring, a line ending in ':', a line
#      of a log); in JSON, the whole document. Each opening is recorded with the reason given.
#
# December 2026 is recognized broadly on purpose (dates in any order and any script of digits, ranges, month names
# glued to numbers in several languages, market tickers, instants since 1970 at any scale, ISO week and ordinal dates,
# spreadsheet serials and day numbers, code literals, encoded separators, research's words for the period and for the
# 5 pm study): a false alarm masks the numbers of one block, a miss could show one. It is still a FILTER, NOT A PROOF:
# a sentence that reports the period in words alone passes, which is why every file is first read masked, by a person,
# with the record saying which of its lines name the period, and opened only on what that reading shows.
#
# The record (`HANDOFF_RECORD-<digest16>.json`) is what a review starts from. `approve` cannot pin anything from it: it
# reads `IMPORT_RECORD-` files only, and a handoff's folder is never on any import path.
HANDOFF_DOC_EXT = {".md", ".txt", ".rst", ".json", ".py", ".toml", ".lock", ".sh", ".yaml", ".yml", ".cfg", ".ini", ".conf",
                   ".service", ".timer", ".socket", ".sql"}
HANDOFF_DOC_NAMES = {"Dockerfile", "Makefile", "LICENSE", "NOTICE", "README", "Procfile"}
HANDOFF_PROSE_EXT, HANDOFF_PROSE_NAMES = {".md", ".txt", ".rst"}, {"LICENSE", "NOTICE", "README"}
HANDOFF_MAX_ENTRIES = 2000
HANDOFF_PREFIX = "ops-handoff-"
HANDOFF_MASK = "#"
HANDOFF_REASON_MIN = 20
HANDOFF_USE = ("documents and reference code about research's data collection, for reading only: nothing in this folder is "
               "imported, executed, loaded or approved as a model by this engine")
HANDOFF_HOW_TO_READ = (
    "1. This record. 2. EVERY file under masked/, as text, from outside the folder: every numeral there is '#', and each "
    "file's `period_lines` says which of its lines name December 2026, the protected period or the daily 5 pm study. Stop "
    "at any file whose words report the protected period (8 to 28 December 2026: prices, signals, results, diagnostics) "
    "or data of the daily 5 pm study, and name it to the owner; do not open it. 3. Open, one at a time and with the "
    "reason, only files whose masked copy shows documentation, code or configuration: `kt handoff-open`. In the opened "
    "copy the blocks around every line that names December 2026, the protected period or the 5 pm study are still "
    "masked, and a JSON document that names them is masked whole. Nothing here is ever run, imported or installed.")

_DEC26 = (int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()), int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()))
_INSTANTS = (int(datetime(2015, 1, 1, tzinfo=timezone.utc).timestamp()), int(datetime(2035, 1, 1, tzinfo=timezone.utc).timestamp()))
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_DASH = {ord(c): "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"}
_ASCII_DIGIT = re.compile(r"[0-9]")
_PERCENT = re.compile(r"%([2-7][0-9a-f])")             # a printable character escaped in a URL
# the month, in English and in the languages a European log may use (in full anywhere; abbreviated only next to a
# number, as in Dec 10, 10th Dec, 26DEC10, 10-dec-2026, feeds_dec10: a bare `dec`, or `i_dec, 4`, is an identifier)
_MON = r"(?:dec|d\u00e9c|dez|dic)"
_MONTH_WORD = r"""(?<![a-z]) (?:december|d\u00e9cembre|dezember|dezembro|diciembre|dicembre) (?![a-z])
              | \d (?:st|nd|rd|th)? [^a-z0-9\n]{0,3} (?:of \s+)? """ + _MON + r""" (?![a-z])
              | (?<![a-z]) """ + _MON + r""" \d
              | (?<![a-z_]) """ + _MON + r""" \.? [^a-z0-9\n]{0,3} \d"""
# the daily 5 pm study, whose data is protected as well
_STUDY = r"""(?<![a-z\d]) (?:5|five) [\s_-]* p\.?m\.? [^\n]{0,24}? stud(?:y|ies)
              | stud(?:y|ies) [^\n]{0,24}? (?<![a-z\d]) (?:5|five) [\s_-]* p\.?m (?![a-z])
              | (?<![a-z]) daily [\s_-]+ (?:btc [\s_-]+)? (?:5|five) [\s_-]* p\.?m (?![a-z])"""
# research's own words for the period (`seal` only as the period's name, not as closing a file) and for its test
_PERIOD_WORDS = re.compile(r"(?x)" + _MONTH_WORD + r"""
              | (?<![a-z]) (?:the|its|since|before|after|until|from|at) [\s_-]+ seal (?![a-z])
              | (?<![a-z]) seal (?:ed)? [\s_-]+ (?:period|window|days?|data|block|dates?|from|boundary|instant|line) (?![a-z])
              | (?<![a-z]) (?:protected|reserved) [\s_-]+ (?:window|period|days?|data|block) (?![a-z])
              | (?<![a-z]) confirmation [\s_-]+ (?:block|window|period|days?) (?![a-z])
              | (?<![a-z]) (?:the|this|registered|confirmation) [\s_-]+ block (?![a-z])
              | (?<![a-z]) block [\s_-]+ (?:days?|period|window) (?![a-z])
              | (?<![a-z]) frozen [\s_-]+ (?:test|window|period|evaluation) (?![a-z])
              | (?<![a-z]) (?:test|evaluation|holdout|hold-out) [\s_-]+ (?:window|period|days?) (?![a-z])
              | (?<![a-z]) (?:evaluation|holdout|hold-out) [\s_-]+ data (?![a-z])
              | (?<![a-z]) (?:registered|independent) [\s_-]+ (?:test|evaluation) (?![a-z])
              | """ + _STUDY)
_PATH_WORDS = re.compile(r"(?x)" + _MONTH_WORD + r" | " + _STUDY)
# a hexadecimal hash (32 or more digits and letters a-f, as MD5, SHA-1 and SHA-256 are written, with a letter other
# than the `e` of scientific notation): set aside before reading, so that its digits are not taken for a date. A
# shorter run is read as it is: a build or record id that starts with a date (20261210abcdef12) names that date
_HEX_RUN = re.compile(r"(?<![0-9a-z])(?=[0-9a-f]*[a-df])(?=[0-9a-f]*[0-9])[0-9a-f]{32,}(?![0-9a-z])")
_SEP = r"[-/._\s\u5e74\u6708\u65e5]"                           # what stands between the parts of a date (also 年 月 日)
_DAY = r"(?:0?[1-9]|[12]\d|3[01])"
# `(?<!\d)(?<!\d\.)`: not the tail of a longer number or of a version (1.26.12); after a letter and a dot, as in
# [day.2026-12-10], a date still counts
_DEC26_TEXT = re.compile(rf"""(?x)
    (?<!\d)(?<!\d\.) (?:20)?26 {_SEP}{{1,2}} 12 (?!\d)                         # 2026-12, 26/12, 2026.12.10, 26-12-10, 2026年12月, 2026/12/10
  | (?<!\d)(?<!\d\.) {_DAY} {_SEP}{{1,2}} 12 {_SEP}{{1,2}} (?:20)?26 (?!\d)     # 10-12-2026, 10.12.26, 15/12/2026
  | (?<!\d)(?<!\d\.) 12 {_SEP}{{1,2}} {_DAY} [-/._\s,]{{1,3}} (?:20)?26 (?!\d)  # 12/10/2026, 12-10-26, 12/10, 2026
  | (?<!\d)(?<!\d\.) 12 [-/.] (?:20)?26 (?!\d)                                  # 12/2026
  | (?<!\d) (?:20)?26 12 (?:0[1-9]|[12]\d|3[01]) \d*                           # 20261210, 261210, 20261210140322...
  | (?<!\d) 202612 (?!\d)                                                      # 202612
  | (?<!\d) (?:0[1-9]|[12]\d|3[01]) 12 (?:20)?26 (?!\d)                        # 10122026, 101226
  | (?<!\d) 12 (?:0[1-9]|[12]\d|3[01]) (?:20)?26 (?!\d)                        # 12102026, 121026
  | (?<![\d/])(?<!\d\.) (?<!\d[-/]) 12 [-/] {_DAY} (?![\da-z/]) (?!\.[\da-z]) (?!\s*[-/]\s*\d)
                                                                               # 12/10, 12-10, "on 12/14." (no year; not in another
                                                                               # year's date, a path, a hash, a file name)
  | (?<![\d/])(?<!\d\.) 12 [-/] {_DAY} \s* (?:-|to|until|through) \s* 12 [-/] {_DAY} (?!\d)   # 12/08-12/14 (a range, no year)
  | (?<![\d/])(?<!\d\.) {_DAY} [-/.] 12 (?:\s+|t) \d{{1,2}} : \d{{2}}             # 10/12 14:03, 10.12 14:03 (no year, a time)
  | (?<!\d)(?<!\d\.) {_DAY} \. 12 \. (?![\da-z])                                # 10.12. (no year; not a version, 3.12.tar)
  | (?<!\d) (?:20)?26 \s*,\s* 12 \s*,\s* \d                                    # datetime(2026, 12, 10), [2026,12,10]
  | (?<!\d) 2026 \s*,\s* 12 (?!\d)                                             # (2026, 12), datetime(2026, 12, d)
  | (?:date|utc) \s* \( \s* (?:20)?26 \s*,\s* 11 (?!\d)                        # JavaScript's Date counts months from 0
  | (?<![a-z]) m (?:on|onth)? ["']? \s* (?:[=:]|=>) \s* ["']? 12 (?!\d)        # tm_mon=12, month: 12, "month": 12, m=12
  | (?<![a-z]) mon (?:th)? ["']? \s* (?:[=:]|=>) \s* ["']? dec                 # month: dec
  | (?<!\d) 2026 -? w (?:49|5[0-3]) (?!\d)                                     # ISO weeks 49 to 53
  | (?<!\d) 2026 -? (?:33[5-9]|3[45]\d|36[0-5]) (?!\d)                         # ordinal days 335 to 365
  | (?<!\d)(?<!\d\.) 463 (?:5[7-9]|[67]\d|8[0-7]) (?!\d)                        # a spreadsheet's serial day (46357 is 1 December 2026)
  | (?<!\d)(?<!\d\.) 20 (?:7(?:8[89]|9\d)|8(?:0\d|1[0-8])) (?!\d) (?!\.\d)      # days since 1970 (20788 is 1 December 2026)
  """)
_NUMBER = re.compile(r"0x[0-9a-f]{8,16}(?![0-9a-f])|\d{1,3}(?:[,_]\d{3}){3,6}(?!\d)|\d+(?:_\d+)*(?:\.\d+)?(?:e[+-]?\d+)?")
_ATX = re.compile(r"^\s{0,3}(#{1,6})(?:\s|$)")
_SECTION = re.compile(r"^\s*\[\[?[^\[\]]*\]\]?\s*(?:[#;].*)?$")          # [section], and TOML's [[array]] of tables


def _plain(text: str) -> str:
    """Text as the recognizer reads it: terminal escapes and invisible characters removed, compatibility forms folded
    (fullwidth digits, non-breaking spaces), the digits of every script written as 0-9, every dash a hyphen, escaped
    printable characters of a URL (%2F) decoded, lower case."""
    text = _ANSI.sub("", text)
    if not text.isascii():
        text = unicodedata.normalize("NFKC", text)
        text = "".join(str(unicodedata.digit(c)) if unicodedata.category(c) == "Nd" else c
                       for c in text if unicodedata.category(c) != "Cf").translate(_DASH)
    text = text.lower()
    if "%" in text:
        text = _PERCENT.sub(lambda m: chr(int(m.group(1), 16)), text).lower()
    return text


def _seconds(token: str) -> list[float]:
    """The instants since 1970, in seconds, that a number could be: seconds, milliseconds, microseconds or
    nanoseconds (any scale between, by its number of digits), written plainly, with separators, in scientific
    notation or in hexadecimal."""
    t = token.replace(",", "").replace("_", "")
    if t.startswith("0x"):
        v = int(t, 16)
        return [v, v / 1000]
    if "e" in t:
        try:
            v = float(t)
        except (ValueError, OverflowError):
            return []
        return [v, v / 1e3, v / 1e6, v / 1e9]
    whole = t.split(".")[0]
    if 10 <= len(whole) <= 19:
        return [int(whole) / 10 ** (len(whole) - 10)]
    return []


def names_the_period(text: str, *, words: bool = True) -> bool:
    """Whether a piece of text names December 2026, or (with `words`) the protected period or its test, or the daily
    5 pm study, in any way recognized here. Without `words`, as for a path: the month and the 5 pm study only."""
    p = _HEX_RUN.sub(" ", _plain(text))
    if (_PERIOD_WORDS if words else _PATH_WORDS).search(p) or _DEC26_TEXT.search(p):
        return True
    lo, hi = _DEC26
    return any(lo <= s < hi for m in _NUMBER.finditer(p) for s in _seconds(m.group(0)))


def path_names_the_period(path: str) -> bool:
    """Whether a path names December 2026 (a day, an instant, a market of it) or the daily 5 pm study: what is filed
    under one is about it. The path is read whole, without the extensions of its file, folder by folder, and the file
    name piece by piece."""
    parts = path.split("/")
    pieces = parts[-1].split(".")
    return any(names_the_period(t, words=False) for t in (path, "/".join(parts[:-1] + [pieces[0]]), *parts, *pieces))


def _instants(text: str) -> int:
    """How many numbers read as instants between 2015 and 2035: a file of many is a recording, whatever its name."""
    lo, hi = _INSTANTS
    return sum(1 for m in _NUMBER.finditer(text.lower()) if any(lo <= s < hi for s in _seconds(m.group(0))))


def mask_numerals(text: str) -> str:
    """Every numeral of every script replaced by '#'; nothing else changed."""
    if text.isascii():
        return _ASCII_DIGIT.sub(HANDOFF_MASK, text)
    return "".join(HANDOFF_MASK if unicodedata.category(c)[0] == "N" else c for c in text)


def _numerals(text: str) -> int:
    if text.isascii():
        return len(_ASCII_DIGIT.findall(text))
    return sum(1 for c in text if unicodedata.category(c)[0] == "N")


def _text_kind(name: str) -> str:
    base = name.split("/")[-1]
    ext = os.path.splitext(base)[1].lower()
    if ext == ".json":
        return "json"
    if ext in HANDOFF_PROSE_EXT or (not ext and base in HANDOFF_PROSE_NAMES):
        return "prose"
    return "python" if ext == ".py" else "text"


def _paragraphs(lines: list[str], fences: bool) -> list[int]:
    """A paragraph number for every line (-1 for a blank one): lines not separated by a blank line share one. With
    `fences`, a fenced block (``` or ~~~) is one piece with what touches it, never cut by its blank lines."""
    ids, cur, fence, prev_blank = [], 0, "", True
    for line in lines:
        s = line.strip()
        if fences and s[:3] in ("```", "~~~"):
            fence = "" if fence and s.startswith(fence) else (fence or s[:3])
        elif not s and not fence:
            ids.append(-1)
            prev_blank = True
            continue
        cur += prev_blank
        prev_blank = False
        ids.append(cur)
    return ids


def _indent_blocks(lines: list[str]) -> tuple[list[int], list]:
    """For every line, the last line of its block (itself and the lines indented deeper under it), and its parent:
    the nearest line above it indented less."""
    ends, parent, stack, last = list(range(len(lines))), [None] * len(lines), [], -1
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        ind = len(line) - len(line.lstrip(" \t"))
        while stack and stack[-1][0] >= ind:
            ends[stack.pop()[1]] = last
        parent[i] = stack[-1][1] if stack else None
        stack.append((ind, i))
        last = i
    for _, j in stack:
        ends[j] = last
    return ends, parent


_UNDERLINE = re.compile(r"""^\s{0,3}([=\-~^*+#"'`:._<>])\1{2,}\s*$""")
_CODE_HEAD = re.compile(r"^\s*(?:async\s+def|def|class)\s")
_COMMENT = re.compile(r"^\s*(?:#|//|;|--|/\*|\*)")
_TABLE_ROW = re.compile(r"^\s*\||\|.*\||\t")


def _fenced(lines: list[str]) -> list[bool]:
    """For every line, whether it lies in a fenced block (``` or ~~~), its fence lines included."""
    out, fence = [], ""
    for line in lines:
        s = line.strip()
        if s[:3] in ("```", "~~~"):
            out.append(True)
            fence = "" if fence and s.startswith(fence) else (fence or s[:3])
        else:
            out.append(bool(fence))
    return out


def _headings(lines: list[str], fenced: list[bool]) -> list[tuple[int, int]]:
    """(line, level) of every heading outside a fenced block: `#` headings, and a line underlined with one character
    repeated (Markdown's = and -, reStructuredText's others, whose levels follow their first use)."""
    heads, levels = [], {"=": 1, "-": 2}
    for i, line in enumerate(lines):
        if fenced[i]:
            continue
        m = _ATX.match(line)
        if m:
            heads.append((i, len(m.group(1))))
        elif (i + 1 < len(lines) and line.strip() and not fenced[i + 1] and not _UNDERLINE.match(line)
              and not line.lstrip().startswith(("|", "- ", "* ", "+ ", ">")) and (u := _UNDERLINE.match(lines[i + 1]))):
            heads.append((i, levels.setdefault(u.group(1), len(levels) + 1)))
    return heads


def _in_strings(lines: list[str]) -> list[bool]:
    """For every line of source text, whether it is a comment or part of a string written over several lines, or a
    docstring: the lines that introduce what follows them."""
    out, quote = [], None
    for line in lines:
        s = line.strip()
        if quote:
            out.append(True)
            if line.count(quote) % 2:
                quote = None
            continue
        q = next((t for t in ('"""', "'''") if t in line), None)
        starts = s.lstrip("rRuUbBfF")[:3] in ('"""', "'''")
        out.append(starts or bool(_COMMENT.match(line)))
        if q and line.count(q) % 2:
            quote = q
    return out


def _union(spans) -> set[int]:
    """The lines covered by inclusive (first, last) spans, in one pass over the spans sorted."""
    out, last = set(), -1
    for a, b in sorted(spans):
        if b > last:
            out.update(range(max(a, last + 1), b + 1))
            last = b
    return out


def open_plan(text: str, kind: str) -> set[int]:
    """The lines (0-based) of a text that stay masked when it is opened: every line that names December 2026, the
    protected period or the 5 pm study, and around it:
      prose: from its paragraph to the next heading, with a table or fenced block just before it (a caption below
        one), and the whole section, subsections included, of a heading that names it;
      source text and configuration: its paragraph; its indented block; the function or class it is in (in Python),
        else its top-level statement or key; its [section]; and the next paragraph when its own introduces one (only
        comments or docstrings, or ending in ':') or, outside Python, when it is not indented (a line of a log);
      JSON: the whole document. A document is one thing with its parts; its structure says nothing of which of its
        numbers belong to the period.
    The cost is linear in the length of the text."""
    lines = text.split("\n")
    n = len(lines)
    named = [i for i, line in enumerate(lines) if names_the_period(line)]
    if not named:
        return set()
    if kind == "json":
        try:
            json.loads(text)
        except (ValueError, RecursionError):
            kind = "text"                                                  # not JSON after all: read as text
        else:
            return set(range(n))
    spans = [(i, i) for i in named]
    para = _paragraphs(lines, fences=kind == "prose")
    first_of: dict[int, int] = {}
    last_of: dict[int, int] = {}
    for i, p in enumerate(para):
        if p >= 0:
            first_of.setdefault(p, i)
            last_of[p] = i
    if kind == "prose":
        fenced = _fenced(lines)
        heads = _headings(lines, fenced)
        is_head = [False] * n
        for i, _ in heads:
            is_head[i] = True
        nxt = [n] * (n + 1)                                                # the next heading at or after each line
        for i in range(n - 1, -1, -1):
            nxt[i] = i if is_head[i] else nxt[i + 1]
        section_end, stack = {}, []
        for i, level in heads:
            while stack and stack[-1][1] >= level:
                section_end[stack.pop()[0]] = i - 1
            stack.append((i, level))
        for i, _ in stack:
            section_end[i] = n - 1
        for i in named:
            if is_head[i]:
                spans.append((i, section_end[i]))
                continue
            p = para[i]
            if p >= 0:
                spans.append((first_of[p], last_of[p]))
            spans.append((first_of[p] if p >= 0 else i, nxt[i + 1] - 1))
            if p > 0 and (p - 1) in first_of and any(fenced[j] or _TABLE_ROW.search(lines[j])
                                                     for j in range(first_of[p - 1], last_of[p - 1] + 1)):
                spans.append((first_of[p - 1], last_of[p - 1]))
        return _union(spans)
    code = kind == "python"
    ends, parent = _indent_blocks(lines)
    top, near = [None] * n, [None] * n                                     # top-level ancestor; nearest def or class
    for i in range(n):
        q = parent[i]
        if q is not None:
            top[i] = top[q] if top[q] is not None else q
            near[i] = q if code and _CODE_HEAD.match(lines[q]) else near[q]
    intro = _in_strings(lines) if code else [bool(_COMMENT.match(line)) for line in lines]
    sections = [] if code else [i for i, line in enumerate(lines) if _SECTION.match(line)]
    for i in named:
        p = para[i]
        if p >= 0:
            spans.append((first_of[p], last_of[p]))
            introduces = (all(intro[j] or not lines[j].strip() for j in range(first_of[p], last_of[p] + 1))
                          or lines[last_of[p]].rstrip().endswith(":")
                          or (not code and parent[i] is None))
            if introduces and (p + 1) in first_of:
                spans.append((first_of[p + 1], last_of[p + 1]))
        spans.append((i, ends[i]))
        a = near[i] if near[i] is not None else top[i]
        if a is not None:
            spans.append((a, ends[a]))
        if sections:
            k = bisect.bisect_right(sections, i) - 1
            if k >= 0:
                spans.append((sections[k], sections[k + 1] - 1 if k + 1 < len(sections) else n - 1))
    return _union(spans)


def apply_plan(text: str, masked: set[int]) -> str:
    return "\n".join(mask_numerals(line) if i in masked else line for i, line in enumerate(text.split("\n")))


def _ranges(numbers) -> list[list[int]]:
    """1-based [first, last] runs of 0-based line numbers."""
    out = []
    for n in sorted(numbers):
        if out and n + 1 == out[-1][1] + 1:
            out[-1][1] = n + 1
        else:
            out.append([n + 1, n + 1])
    return out


def _credential(line: str) -> bool:
    if _PEM.search(line) or _TOKEN.search(line):
        return True
    for m in _SECRET.finditer(line):
        v = m.group(1)
        if sum(c.isdigit() for c in v) >= 3 and sum(c.isalpha() for c in v) >= 3:   # a placeholder in capitals is not a key
            return True
    for m in _PASSWORD.finditer(line):
        v = m.group(1)
        if not _PLACEHOLDER.search(v) and set(v) - set("*xX.#-_") and any(c.isdigit() or c in "!@#%^&*+=" for c in v):
            return True
    for m in _URL_LOGIN.finditer(line):
        v = m.group(1)
        if not _PLACEHOLDER.search(v) and set(v) - set("*xX.#-_") and v.lower() not in ("pass", "password", "passwd", "pwd", "secret"):
            return True
    return False


_PEM = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
_SECRET = re.compile(r"""(?ix) (?:api[_-]?key|api[_-]?secret|secret(?:[_-]?key)?|token|passw(?:or)?d|private[_-]?key|access[_-]?key(?:[_-]?id)?|key[_-]?id|
                              authorization|bearer) ["']? \s* [:=] \s* (?:bearer\s+)? ["']? ([A-Za-z0-9+/=_.\-]{20,})""")
_PASSWORD = re.compile(r"""(?ix) (?:passw(?:or)?d|passphrase|pwd|secret) ["']? \s* [:=] \s* ["']? ([^\s"',;]{6,})""")
# bounded, so that a long line costs linear time (a credential longer than these is not a login in a URL)
_URL_LOGIN = re.compile(r"(?i)(?<![a-z0-9+.\-])[a-z][a-z0-9+.\-]{0,31}://[^\s:/@]{1,256}:([^\s@/]{3,512})@")
_TOKEN = re.compile(r"""(?x) (?<![A-Za-z0-9_-]) (?: gh[pousr]_[A-Za-z0-9]{30,} | github_pat_[A-Za-z0-9_]{30,} | xox[abprs]-[A-Za-z0-9-]{10,}
                           | eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,} | AIza[0-9A-Za-z_-]{35} | sk_live_[0-9A-Za-z]{20,}
                           | (?:AKIA|ASIA)[A-Z0-9]{16} ) (?![A-Za-z0-9])""")
_PLACEHOLDER = re.compile(r"(?i)[<>{}()$\[\]]|environ|getenv|example|changeme|your|redacted|placeholder|\.\.\.")


def _handoff_entries(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """The archive's files, every one vetted, before a byte is written anywhere. A folder may be named by an entry of
    its own (empty, and never written as such); nothing else differs from `vet_entries` but the number of entries and
    the absence of a list of expected names: what is not a document is decided per file, later, and never written."""
    infos = zf.infolist()
    if not infos or len(infos) > HANDOFF_MAX_ENTRIES:
        raise ImportRejected(f"unexpected entry count {len(infos)}")
    seen, total, out = set(), 0, []
    for i in infos:
        name = i.filename
        is_dir = name.endswith("/")
        parts = (name[:-1] if is_dir else name).split("/")
        if (not name or name.startswith(("/", "\\")) or "\\" in name or "\x00" in name or ":" in name
                or any(p in ("", ".", "..") for p in parts) or not name.isascii() or not name.isprintable()
                or len(name) > 1024 or any(len(p) > 200 for p in parts)):
            raise ImportRejected(f"unsafe path: {name!r}")
        key = "/".join(parts).lower()
        if key in seen:
            raise ImportRejected(f"duplicate entry: {name!r}")
        seen.add(key)
        mode = i.external_attr >> 16
        if i.flag_bits & 0x1:
            raise ImportRejected(f"encrypted entry: {name!r}")
        if is_dir:
            if i.file_size or stat.S_IFMT(mode) not in (0, stat.S_IFDIR):
                raise ImportRejected(f"a folder entry that is not an empty folder: {name!r}")
            continue
        if stat.S_IFMT(mode) not in (0, stat.S_IFREG):
            raise ImportRejected(f"not a regular file (link or special): {name!r}")
        if i.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise ImportRejected(f"unexpected compression: {name!r}")
        if i.file_size > MAX_FILE or i.file_size > max(i.compress_size, 1) * MAX_RATIO:
            raise ImportRejected(f"excessive size or expansion: {name!r}")
        total += i.file_size
        if total > MAX_TOTAL:
            raise ImportRejected("archive expands beyond the allowed total size")
        out.append(i)
    files = {"/".join(i.filename.split("/")).lower() for i in out}
    for key in seen:                                                         # nothing lies under a name that is a file
        parts = key.split("/")
        if any("/".join(parts[:k]) in files for k in range(1, len(parts))):
            raise ImportRejected(f"an entry lies under a name that is a file: {key!r}")
    if not out:
        raise ImportRejected("the archive holds no file")
    return out


def _handoff_kind(name: str) -> bool:
    base = name.split("/")[-1]
    ext = os.path.splitext(base)[1].lower()
    return ext in HANDOFF_DOC_EXT or (not ext and base in HANDOFF_DOC_NAMES)


def _lines(numbers: list[int], most: int = 12) -> str:
    shown = ", ".join(str(n) for n in numbers[:most])
    return shown + (f" and {len(numbers) - most} more" if len(numbers) > most else "")


def _shown(path: str) -> str:
    """A path as a record shows it: with its numerals masked when it names December 2026 or the 5 pm study."""
    return mask_numerals(path) if path_names_the_period(path) else path


def _scrubbed(message: str) -> str:
    """A refusal as it may be shown: with every numeral masked when a path in it names December 2026."""
    return mask_numerals(message) if path_names_the_period(message) else message


def _shown_review(review: dict) -> dict:
    """The static review of a handoff's source text as its record shows it: a module name or a finding that names
    December 2026 has its numerals masked, as a path does."""
    return dict(review, third_party_imports=sorted({_shown(m) for m in review["third_party_imports"]}),
                findings=[_shown(f) for f in review["findings"]])


def _read_handoff(data: bytes) -> dict[str, bytes]:
    """Every file of a vetted archive, read into memory from the verified bytes with its declared size checked;
    nothing written. A refusal never shows a path that names December 2026."""
    blobs: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for i in _handoff_entries(zf):
                with zf.open(i) as src:
                    blob = src.read(i.file_size + 1)
                if len(blob) != i.file_size:
                    raise ImportRejected(f"entry size differs from what the archive declares: {i.filename!r}")
                blobs[i.filename] = blob
    except ImportRejected as e:
        raise ImportRejected(_scrubbed(str(e))) from None
    except (zipfile.BadZipFile, EOFError, zlib.error, NotImplementedError, RuntimeError, ValueError, OverflowError) as e:
        raise ImportRejected(f"the archive cannot be read ({type(e).__name__})") from None
    return blobs


def _verified_bytes(zip_path: str, expected_sha256: str) -> tuple[str, bytes]:
    """The archive's bytes, read ONCE, and their SHA-256 compared with the separately supplied value: the bytes that
    are verified are the bytes that are unpacked, whatever happens to the file afterwards."""
    expected = parse_expected(expected_sha256)
    try:
        with open(zip_path, "rb") as fh:
            data = fh.read(MAX_TOTAL + 1)
    except OSError as e:
        raise ImportRejected(f"the archive cannot be read ({type(e).__name__})") from None
    if len(data) > MAX_TOTAL:
        raise ImportRejected("the archive is larger than any handoff may be; not opened")
    actual = hashlib.sha256(data).hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise ImportRejected("outer SHA-256 does not match the separately supplied value; archive not opened")
    return actual, data


def _write_read_only(root: str, rel: str, data: bytes) -> str:
    """Write one new file under `root`, read-only and never executable; on any failure nothing of it is left."""
    real_root = os.path.realpath(root)
    target = os.path.realpath(os.path.join(root, *rel.split("/")))
    if not target.startswith(real_root + os.sep):
        raise ImportRejected(f"path escapes destination: {_shown(rel)!r}")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        os.chmod(target, 0o444)                                              # read-only, never executable
    except BaseException:
        try:
            os.unlink(target)
        except OSError:
            pass
        raise
    return target


def import_handoff(zip_path: str, expected_sha256: str, artifacts_dir: str, *, outer_digest_only: bool = False) -> dict:
    """Verify an operational handoff and write its documents with every numeral masked (the rules are in the note
    above). Returns the record it wrote. Raises `ImportRejected`, with nothing written, when the digest differs, an
    entry is unsafe, the manifest does not cover the archive exactly, or the folder already exists."""
    actual, data = _verified_bytes(zip_path, expected_sha256)
    dest = os.path.join(artifacts_dir, HANDOFF_PREFIX + actual[:16])
    record_path = os.path.join(artifacts_dir, f"HANDOFF_RECORD-{actual[:16]}.json")
    if os.path.lexists(dest) or os.path.lexists(record_path):
        raise ImportRejected(f"{dest} or its record already exists; refusing to extract over it")
    blobs = _read_handoff(data)
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in blobs.items()}
    manifests = [k for k in blobs if k.lower() == MANIFEST.lower()]
    if manifests:
        try:
            listed, sizes, provenance = payload_listing(json.loads(blobs[manifests[0]].decode("utf-8")))
        except (ValueError, RecursionError) as e:
            raise ImportRejected("MANIFEST.json cannot be read as JSON") from e
        except ImportRejected as e:
            raise ImportRejected(_scrubbed(str(e))) from None
        payload = {k: v for k, v in hashes.items() if k != manifests[0]}
        missing, extra = sorted(set(payload) - set(listed)), sorted(set(listed) - set(payload))
        bad = sorted(k for k in payload if k in listed and (listed[k] != payload[k] or (k in sizes and sizes[k] != len(blobs[k]))))
        if missing or extra or bad:
            raise ImportRejected("manifest check failed, nothing was written: "
                                 f"not listed={[_shown(x) for x in missing[:5]]} absent={[_shown(x) for x in extra[:5]]} "
                                 f"mismatched={[_shown(x) for x in bad[:5]]}")
        manifest = f"verified: every one of the {len(payload)} other entries is listed with its hash, and nothing is listed that is absent"
    elif outer_digest_only:
        provenance = {}
        manifest = "ABSENT. Accepted by the owner's choice (--outer-digest-only): the outer digest alone vouches for the contents"
    else:
        raise ImportRejected("the outer digest matches, but the archive has no MANIFEST.json and nothing was written. If research confirms "
                             "the package was made without one, the owner may accept the outer digest alone: --outer-digest-only")
    written, left, texts = [], [], {}
    for name in sorted(blobs):
        entry = {"path": _shown(name), "bytes": len(blobs[name]), "sha256": hashes[name]}
        text, why = _readable(name, blobs[name])
        if why is not None:
            left.append(dict(entry, **why))
            continue
        lines = text.split("\n")
        named = [n for n, line in enumerate(lines) if names_the_period(line)]
        written.append(dict(entry, kind=_text_kind(name), lines=text.count("\n") + (1 if text and not text.endswith("\n") else 0),
                            numerals=_numerals(text), lines_naming_the_period=len(named), period_lines=_ranges(named)[:200],
                            instants=_instants(text)))
        texts[name] = text
    os.makedirs(dest)
    try:
        for w in written:
            _write_read_only(os.path.join(dest, "masked"), w["path"], mask_numerals(texts[w["path"]]).encode("utf-8"))
        python = _shown_review(static_review_sources([(k, v) for k, v in texts.items() if k.endswith(".py")]))
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)                              # nothing half-unpacked is left behind
        raise
    record = dict(kind="operational-handoff", outer_sha256=actual, source_name=os.path.basename(zip_path), extracted_to=dest,
                  masked_copies=os.path.join(dest, "masked"), open_copies=os.path.join(dest, "open"),
                  status="EXTRACTED_MASKED_FOR_READING", use=HANDOFF_USE, manifest=manifest, entries=len(blobs),
                  files_written_masked=len(written), files_left_in_the_archive=len(left),
                  left_because_the_path_names_the_period=sum(1 for x in left if x.get("period")),
                  left_because_of_a_credential=sum(1 for x in left if x.get("credential")),
                  top_level=sorted({_shown(k.split("/")[0]) for k in blobs}), written=written, left_in_the_archive=left,
                  files_naming_the_period=[w["path"] for w in written if w["lines_naming_the_period"]],
                  provenance_digests_not_in_archive=sorted(_shown(p) for p in provenance), python=python,
                  how_to_read=HANDOFF_HOW_TO_READ)
    try:
        with open(record_path, "x") as fh:
            json.dump(record, fh, indent=2, sort_keys=True)
        os.chmod(record_path, 0o444)                                         # the record is read, never edited
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        try:
            os.unlink(record_path)
        except OSError:
            pass
        raise
    return record


def _readable(name: str, data: bytes) -> tuple[str | None, dict | None]:
    """A file's text, or why it is never written (masked or open): the same answer at import and at opening."""
    if path_names_the_period(name):
        return None, dict(period=True, why="its path names December 2026 or the daily 5 pm study: not written, not even "
                                            "masked, and not read here")
    if not _handoff_kind(name):
        return None, dict(why="not a document, source text or configuration file by its name: left in the archive")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, dict(why="not UTF-8 text: left in the archive")
    if "\x00" in text:
        return None, dict(why="holds a NUL byte, so it is not text: left in the archive")
    creds = [n for n, line in enumerate(text.split("\n"), start=1) if _credential(line)]
    if creds:
        return None, dict(credential=True, lines=creds[:200],
                          why=f"looks as if it held a credential (lines {_lines(creds)}): never written, not even masked. Tell "
                              "research: a credential in a package that was sent should be changed")
    return text, None


def open_handoff_file(zip_path: str, expected_sha256: str, artifacts_dir: str, path: str, reason: str, *, at: int | None = None) -> dict:
    """Write ONE file of an imported handoff again, under `open/`, with its numerals, except around the lines that name
    December 2026, the protected period or the 5 pm study (`open_plan`). Only a file the import wrote masked, whose
    masked copy is on disk as the import wrote it; only once; only with a reason (what its masked copy showed).
    Nothing is taken from the record on trust: the archive's digest is checked again, and the file's hash, its name,
    its text and the absence of a credential are checked again from the verified bytes. Appends the opening to
    `HANDOFF_OPENED-<digest16>.jsonl` and returns that entry; if the entry cannot be written, the open copy is removed."""
    actual, data = _verified_bytes(zip_path, expected_sha256)
    record_path = os.path.join(artifacts_dir, f"HANDOFF_RECORD-{actual[:16]}.json")
    if not os.path.exists(record_path):
        raise ImportRejected("this archive has not been imported: run import-handoff first, and read its masked copies")
    with open(record_path) as fh:
        record = json.load(fh)
    entry = next((w for w in record.get("written", []) if isinstance(w, dict) and w.get("path") == path), None)
    if entry is None:
        raise ImportRejected(f"{_shown(path)!r} is not among the files the import wrote masked; nothing else can be opened")
    if len((reason or "").strip()) < HANDOFF_REASON_MIN:
        raise ImportRejected(f"say what the masked copy showed, in at least {HANDOFF_REASON_MIN} characters (--reason)")
    dest = os.path.join(artifacts_dir, HANDOFF_PREFIX + actual[:16])
    if os.path.lexists(os.path.join(dest, "open", *path.split("/"))):
        raise ImportRejected(f"{_shown(path)!r} is already open")
    blob = _read_handoff(data).get(path)
    if blob is None or hashlib.sha256(blob).hexdigest() != entry.get("sha256") or len(blob) != entry.get("bytes"):
        raise ImportRejected(f"{_shown(path)!r} in the archive differs from the import record; nothing was opened")
    text, why = _readable(path, blob)
    if why is not None:
        raise ImportRejected(f"{_shown(path)!r} is never written, masked or open ({why['why'].split(':')[0]}); nothing was opened")
    try:
        with open(os.path.join(dest, "masked", *path.split("/")), "rb") as fh:
            masked_copy = fh.read()
    except OSError:
        masked_copy = None
    if masked_copy != mask_numerals(text).encode("utf-8"):
        raise ImportRejected(f"the masked copy of {_shown(path)!r} is missing or is not what the import wrote: a file is opened "
                             "only after its masked copy has been read; nothing was opened")
    kind = _text_kind(path)
    masked = open_plan(text, kind)
    out = apply_plan(text, masked).encode("utf-8")
    target = _write_read_only(os.path.join(dest, "open"), path, out)
    log = dict(path=path, opened_at=int(time.time()) if at is None else at, reason=reason.strip(), kind=kind,
               lines=entry["lines"], lines_kept_masked=len(masked), kept_masked=_ranges(masked),
               sha256_of_the_open_copy=hashlib.sha256(out).hexdigest(), written_to=target)
    try:
        with open(os.path.join(artifacts_dir, f"HANDOFF_OPENED-{actual[:16]}.jsonl"), "a") as fh:
            fh.write(json.dumps(log, sort_keys=True) + "\n")
    except BaseException:
        try:
            os.unlink(target)                                                # no opening that is not on record
        except OSError:
            pass
        raise
    return log

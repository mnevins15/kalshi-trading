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
import hashlib
import hmac
import json
import os
import re
import stat
import zipfile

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
            report["python_files"] += 1
            try:
                with open(p, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
            except (SyntaxError, UnicodeDecodeError) as e:
                report["findings"].append(f"{rel}: cannot parse ({e})")
                continue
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


def approve(artifacts_dir: str, outer_sha256: str, reviewed_by: str, version: str = "strategy-a-v1") -> dict:
    """Owner approval after reviewing source, dependencies and serialization. Pins version + digest."""
    rec_path = os.path.join(artifacts_dir, f"IMPORT_RECORD-{outer_sha256[:16]}.json")
    if not os.path.exists(rec_path):
        raise ImportRejected("no import record for that digest")
    with open(rec_path) as fh:
        rec = json.load(fh)
    if rec["outer_sha256"] != outer_sha256.lower() or rec["status"] != "EXTRACTED_PENDING_REVIEW":
        raise ImportRejected("import record does not match or is not pending review")
    if not reviewed_by.strip():
        raise ImportRejected("approval needs a reviewer name")
    pin = dict(version=version, outer_sha256=rec["outer_sha256"], path=rec["extracted_to"], reviewed_by=reviewed_by)
    with open(os.path.join(artifacts_dir, "APPROVED_MODEL.json"), "x") as fh:
        json.dump(pin, fh, indent=2, sort_keys=True)
    return pin

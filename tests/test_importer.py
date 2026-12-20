import hashlib
import json
import os
import stat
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

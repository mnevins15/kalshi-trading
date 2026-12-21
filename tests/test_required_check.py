"""tests/required/check.py: the CI gate that fails when a test that must run was skipped, failed or left out."""
import importlib.util
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("required_check", ROOT / "tests" / "required" / "check.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

CASE = '<testcase classname="tests.test_exec_key_helper" name="{name}" time="0.1">{inner}</testcase>'


def report(tmp_path, **cases):
    """name -> "" (passed), "skip:<reason>", "fail" or "error"."""
    body = []
    for name, how in cases.items():
        inner = ""
        if how.startswith("skip:"):
            inner = f'<skipped type="pytest.skip" message="{how[5:]}">x</skipped>'
        elif how == "fail":
            inner = '<failure message="assert 0">x</failure>'
        elif how == "error":
            inner = '<error message="setup failed">x</error>'
        body.append(CASE.format(name=name, inner=inner))
    path = tmp_path / "r.xml"
    path.write_text('<?xml version="1.0"?><testsuites><testsuite name="pytest">' + "".join(body) + "</testsuite></testsuites>")
    return str(path)


def required(tmp_path, *names):
    path = tmp_path / "required.txt"
    path.write_text("# a comment\n" + "".join(f"tests/test_exec_key_helper.py::{n}  # why\n" for n in names))
    return str(path)


@pytest.fixture(autouse=True)
def at_root(monkeypatch):
    monkeypatch.chdir(ROOT)          # node ids are resolved against the repository's files, as in CI


def test_every_required_test_must_have_run_and_passed(tmp_path, capsys):
    req = required(tmp_path, "test_a", "test_b[x]")
    assert check.main([report(tmp_path, test_a="", **{"test_b[x]": ""}), "--require", req]) == 0
    for bad in (dict(test_a="skip:no cryptography"), dict(test_a="fail"), dict(test_a="error"), dict(test_c="")):
        cases = {"test_a": "", "test_b[x]": "", **bad}
        if "test_c" in bad:
            del cases["test_a"]                                   # absent
        assert check.main([report(tmp_path, **cases), "--require", req]) == 1
    assert "FAIL required, absent: tests/test_exec_key_helper.py::test_a" in capsys.readouterr().out


def test_no_skips_and_within(tmp_path):
    r = report(tmp_path, test_a="", test_b="skip:the private handoff is not present")
    assert check.main([r]) == 0 and check.main([r, "--no-skips"]) == 1
    req = required(tmp_path, "test_a")
    assert check.main([r, "--require", req, "--within", "tests/test_exec_key_helper.py"]) == 0
    assert check.main([r, "--require", req, "--within", "tests/test_client.py"]) == 1       # names nothing there: fails


def test_a_test_skipped_for_the_reason_must_be_listed(tmp_path):
    r = report(tmp_path, test_a="skip:making a key needs the cryptography package", test_b="skip:no private handoff")
    assert check.main([r, "--skips-listed-in", required(tmp_path, "test_a"), "--reason", "cryptography"]) == 0
    assert check.main([r, "--skips-listed-in", required(tmp_path, "test_x"), "--reason", "cryptography"]) == 1


def test_a_missing_or_empty_report_fails(tmp_path):
    assert check.main([str(tmp_path / "none.xml")]) == 1
    assert check.main([report(tmp_path)]) == 1


def test_the_list_in_the_repository_names_real_tests_once_each():
    names = check.read_list(str(ROOT / "tests" / "required" / "signing.txt"))
    files = {n.split("::", 1)[0] for n in names}
    assert files and all((ROOT / f).is_file() for f in files)
    assert all(n.split("::", 1)[1].split("[", 1)[0] in (ROOT / n.split("::", 1)[0]).read_text() for n in names)
    assert check.main(["--files", str(ROOT / "tests" / "required" / "signing.txt")]) == 0

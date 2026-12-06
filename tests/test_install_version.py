"""deploy/install.sh version_ok(): reject bad VERSION files before the service stops."""

import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "install.sh"
FUNC = re.search(r"^version_ok\(\) \{\n.*?^\}\n", SCRIPT.read_text(), re.S | re.M).group(0)


def run(arg: str):
    return subprocess.run(["bash", "-c", FUNC + '\nversion_ok "$1"', "bash", arg], capture_output=True)


def test_install_script_syntax():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0


@pytest.mark.parametrize("data", [b"3.0.0\n", b"\xef\xbb\xbf3.0.0\n"])
def test_good_file(tmp_path, data):
    f = tmp_path / "VERSION"
    f.write_bytes(data)
    assert run(str(f)).returncode == 0


@pytest.mark.parametrize("data,reason", [
    (b"  \n", b"blank"),
    (b"\xef\xbb\xbf\n", b"blank"),
    (b"\xef\xbb\xbf\xef\xbb\xbf\n", b"blank"),
    (b"\xff\xfe", b"UTF-8"),
])
def test_bad_file(tmp_path, data, reason):
    f = tmp_path / "VERSION"
    f.write_bytes(data)
    r = run(str(f))
    assert r.returncode != 0
    assert reason in r.stderr


def test_missing(tmp_path):
    r = run(str(tmp_path / "VERSION"))
    assert r.returncode != 0
    assert b"missing" in r.stderr


def test_directory(tmp_path):
    r = run(str(tmp_path))
    assert r.returncode != 0
    assert b"not a regular file" in r.stderr


def test_local_install_checks_before_stop_and_copies_version():
    text = SCRIPT.read_text()
    assert text.index('version_ok "$PROJECT_DIR/VERSION"') < text.index("systemctl stop brewsignal")
    assert '"$PROJECT_DIR/VERSION" "$INSTALL_DIR/"' in text

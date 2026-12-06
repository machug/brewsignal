"""deploy/install.sh version_ok(): reject bad VERSION files before the service stops."""

import os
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
    (b" \xef\xbb\xbf\n\xef\xbb\xbf\n", b"blank"),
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


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_unreadable(tmp_path):
    f = tmp_path / "VERSION"
    f.write_bytes(b"3.0.0\n")
    f.chmod(0)
    try:
        r = run(str(f))
    finally:
        f.chmod(0o644)
    assert r.returncode != 0
    assert b"cannot read VERSION" in r.stderr


def test_symlink_loop(tmp_path):
    (tmp_path / "VERSION").symlink_to("VERSION")
    r = run(str(tmp_path / "VERSION"))
    assert r.returncode != 0
    assert b"cannot read VERSION" in r.stderr


def test_local_preflight_exits_on_bad_version():
    text = SCRIPT.read_text()
    block = re.search(r'if ! version_ok "\$PROJECT_DIR/VERSION"; then\n.*?\n        exit 1\n    fi', text, re.S)
    assert block


def test_installed_version_readable_by_service():
    assert 'chmod 0644 "$INSTALL_DIR/VERSION"' in SCRIPT.read_text()

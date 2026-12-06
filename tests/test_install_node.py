"""node_ok() in deploy/install.sh accepts only Node ^22.12 or >=24 with npm >= 8."""

import re
import subprocess
from pathlib import Path

import pytest

INSTALL_SH = Path(__file__).resolve().parents[1] / "deploy" / "install.sh"


def _node_ok_source() -> str:
    text = INSTALL_SH.read_text()
    match = re.search(r"^node_ok\(\) \{\n.*?^\}\n", text, re.S | re.M)
    assert match, "node_ok() not found in install.sh"
    return match.group(0)


def _stub(path: Path, output: str | None, code: int = 0) -> None:
    if output is None:
        return
    path.write_text(f"#!/bin/sh\necho '{output}'\nexit {code}\n")
    path.chmod(0o755)


def _run(tmp_path: Path, node="v22.12.0", npm="10.9.0", node_code=0, npm_code=0) -> bool:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir / "node", node, node_code)
    _stub(bin_dir / "npm", npm, npm_code)
    result = subprocess.run(
        ["/bin/bash", "-c", _node_ok_source() + "node_ok\n"],
        env={"PATH": str(bin_dir)},
        capture_output=True,
    )
    assert result.stderr == b""  # no bash errors (e.g. octal parse)
    return result.returncode == 0


@pytest.mark.parametrize(
    "version,ok",
    [
        ("v22.12.0", True),
        ("v22.11.0", False),
        ("v22.08.0", False),
        ("v23.1.0", False),
        ("v24.0.0", True),
        ("v18.19.0", False),
        ("v20.19.2", False),
        ("v22.12.0-rc.1", False),
        ("v08.0.0", False),
        ("garbage", False),
        ("", False),
    ],
)
def test_node_versions(tmp_path, version, ok):
    assert _run(tmp_path, node=version) is ok


def test_node_missing(tmp_path):
    assert _run(tmp_path, node=None) is False


def test_node_fails(tmp_path):
    assert _run(tmp_path, node_code=1) is False


def test_npm_missing(tmp_path):
    assert _run(tmp_path, npm=None) is False


def test_npm_fails(tmp_path):
    assert _run(tmp_path, npm_code=1) is False


@pytest.mark.parametrize(
    "version,ok",
    [("8.0.0", True), ("08.0.0", True), ("10.9.0", True), ("7.5.2", False),
     ("8.0.0-alpha.1", False), ("8.", False), ("garbage", False), ("", False)],
)
def test_npm_versions(tmp_path, version, ok):
    assert _run(tmp_path, npm=version) is ok


def test_check_runs_before_apt_and_debian_node_not_installed():
    text = INSTALL_SH.read_text()
    assert text.index("if needs_node && ! node_ok; then") < text.index("apt-get update")
    start = text.index("apt-get install -y \\\n")
    apt = text[start:text.index("git\n", start)]
    assert "nodejs" not in apt and "npm" not in apt


def test_install_sh_syntax():
    subprocess.run(["bash", "-n", str(INSTALL_SH)], check=True)


def _block() -> str:
    text = INSTALL_SH.read_text()
    start = text.index("needs_node() {")
    end = text.index("\nfi\n", text.index("if needs_node && ! node_ok; then")) + 4
    return _node_ok_source() + text[start:end]


def _run_block(tmp_path: Path, node: str | None, project_frontend: bool, install_frontend: bool):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir / "node", node)
    _stub(bin_dir / "npm", "10.9.0")
    project = tmp_path / "src"
    (project / "backend").mkdir(parents=True)
    if project_frontend:
        (project / "frontend").mkdir()
    install = tmp_path / "opt"
    install.mkdir()
    if install_frontend:
        (install / "frontend").mkdir()
    script = f'PROJECT_DIR="{project}"; FRONTEND_DIR="{install}/frontend"\n' + _block() + "echo PASSED\n"
    return subprocess.run(["/bin/bash", "-e", "-c", script],
                          env={"PATH": str(bin_dir)}, capture_output=True)


def test_block_stops_with_exit_1_and_reasons(tmp_path):
    r = _run_block(tmp_path, "v18.19.0", project_frontend=True, install_frontend=False)
    assert r.returncode == 1
    assert b"PASSED" not in r.stdout
    assert b"v18.19.0 (" in r.stdout
    assert b"Nothing was changed." in r.stdout
    assert b"https://github.com/nodesource/distributions" in r.stdout


def test_block_reports_missing_node(tmp_path):
    r = _run_block(tmp_path, None, project_frontend=True, install_frontend=False)
    assert r.returncode == 1
    assert b"node: not found" in r.stdout


def test_block_passes_with_good_node(tmp_path):
    r = _run_block(tmp_path, "v22.12.0", project_frontend=True, install_frontend=False)
    assert r.returncode == 0 and b"PASSED" in r.stdout


def test_block_skipped_when_no_frontend_build(tmp_path):
    r = _run_block(tmp_path, "v18.19.0", project_frontend=False, install_frontend=False)
    assert r.returncode == 0 and b"PASSED" in r.stdout


def test_block_runs_when_install_has_frontend(tmp_path):
    r = _run_block(tmp_path, "v18.19.0", project_frontend=False, install_frontend=True)
    assert r.returncode == 1


def test_no_printed_apt_commands():
    text = INSTALL_SH.read_text()
    assert "node-corepack" not in text
    assert "setup_22.x" not in text

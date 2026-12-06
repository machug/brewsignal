import logging
from pathlib import Path

from backend.routers.system import _read_version


def test_reads_and_strips(tmp_path: Path):
    f = tmp_path / "VERSION"
    f.write_text("3.0.0\n")
    assert _read_version(f) == "3.0.0"


def _warns(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING]


def test_blank_falls_back(tmp_path: Path, caplog):
    f = tmp_path / "VERSION"
    f.write_text("  \n")
    assert _read_version(f) == "0.0.0"
    assert _warns(caplog)


def test_bom_only_falls_back(tmp_path: Path, caplog):
    f = tmp_path / "VERSION"
    f.write_bytes(b"\xef\xbb\xbf\n")
    assert _read_version(f) == "0.0.0"
    assert _warns(caplog)


def test_missing_falls_back(tmp_path: Path, caplog):
    assert _read_version(tmp_path / "VERSION") == "0.0.0"
    assert _warns(caplog)


def test_directory_falls_back(tmp_path: Path, caplog):
    (tmp_path / "VERSION").mkdir()
    assert _read_version(tmp_path / "VERSION") == "0.0.0"
    assert _warns(caplog)


def test_invalid_utf8_falls_back(tmp_path: Path, caplog):
    f = tmp_path / "VERSION"
    f.write_bytes(b"\xff\xfe")
    assert _read_version(f) == "0.0.0"
    assert _warns(caplog)


def test_bom_is_stripped(tmp_path):
    f = tmp_path / "VERSION"
    f.write_bytes(b"\xef\xbb\xbf3.0.0\n")
    assert _read_version(f) == "3.0.0"


def test_module_version_matches_repo_file():
    from pathlib import Path
    from backend.routers import system
    repo_version = (Path(__file__).resolve().parents[2] / "VERSION").read_text(encoding="utf-8").replace("\ufeff", "").strip()
    assert system.VERSION == repo_version


def test_repeated_bom_only_falls_back(tmp_path):
    f = tmp_path / "VERSION"
    f.write_bytes(b"\xef\xbb\xbf\xef\xbb\xbf\n")
    assert _read_version(f) == "0.0.0"


def test_bom_after_whitespace_falls_back(tmp_path, caplog):
    f = tmp_path / "VERSION"
    f.write_bytes(b" \xef\xbb\xbf\n\xef\xbb\xbf\n")
    assert _read_version(f) == "0.0.0"
    assert _warns(caplog)

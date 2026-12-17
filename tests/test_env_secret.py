"""Secrets from Docker secret files: NAME or NAME_FILE (the path of a file holding the value)."""

import pytest

from cync_lan.const import env_secret


def test_plain_env_value_wins():
    assert env_secret("X", {"X": "direct", "X_FILE": "/nope"}) == "direct"


def test_value_read_from_file(tmp_path):
    f = tmp_path / "x"
    f.write_text("from-file\n")
    assert env_secret("X", {"X_FILE": str(f)}) == "from-file"


def test_missing_gives_default():
    assert env_secret("X", {}) is None
    assert env_secret("X", {"X": ""}, default="d") == "d"


def test_unreadable_file_is_a_clear_error(tmp_path):
    with pytest.raises(RuntimeError, match="X_FILE"):
        env_secret("X", {"X_FILE": str(tmp_path / "missing")})


def test_empty_file_counts_as_unset(tmp_path):
    f = tmp_path / "x"
    f.write_text("\n")
    assert env_secret("X", {"X_FILE": str(f)}) is None

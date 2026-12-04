"""Data-dir selection must not let a stray database hide the real config."""

from pathlib import Path

import pytest

from sickchill import settings
from sickchill.db import db_full_path
from sickchill.helper import common
from sickchill.helper.common import choose_data_dir


def _patch_homes(monkeypatch, home: Path, xdg: Path):
    monkeypatch.setattr(common.Path, "home", lambda: home)
    monkeypatch.setattr(common.appdirs, "user_config_dir", lambda **_kwargs: str(xdg))


def test_stray_database_does_not_hide_xdg_config(tmp_path, monkeypatch):
    program_dir = tmp_path / "repo" / "sickchill"
    program_dir.mkdir(parents=True)
    (program_dir.parent / "sickchill.db").write_bytes(b"stray")
    home = tmp_path / "home"
    xdg = home / ".config" / "sickchill"
    xdg.mkdir(parents=True)
    (xdg / "config.ini").write_text("[General]\n")

    _patch_homes(monkeypatch, home, xdg)

    assert choose_data_dir(program_dir) == xdg.resolve()


def test_program_config_still_wins(tmp_path, monkeypatch):
    program_dir = tmp_path / "opt" / "sickchill"
    program_dir.mkdir(parents=True)
    (program_dir.parent / "config.ini").write_text("[General]\n")
    home = tmp_path / "home"
    xdg = home / ".config" / "sickchill"
    xdg.mkdir(parents=True)
    (xdg / "config.ini").write_text("[General]\n")

    _patch_homes(monkeypatch, home, xdg)

    assert choose_data_dir(program_dir) == program_dir.parent.resolve()


def test_database_used_when_no_config_exists(tmp_path, monkeypatch):
    program_dir = tmp_path / "opt" / "sickchill"
    program_dir.mkdir(parents=True)
    (program_dir.parent / "sickbeard.db").write_bytes(b"db")
    home = tmp_path / "home"
    xdg = home / ".config" / "sickchill"

    _patch_homes(monkeypatch, home, xdg)

    assert choose_data_dir(program_dir) == program_dir.parent.resolve()


def test_falls_back_to_xdg_when_nothing_exists(tmp_path, monkeypatch):
    program_dir = tmp_path / "repo" / "sickchill"
    program_dir.mkdir(parents=True)
    home = tmp_path / "home"
    xdg = home / ".config" / "sickchill"

    _patch_homes(monkeypatch, home, xdg)

    assert choose_data_dir(program_dir) == xdg.resolve()


def test_unset_data_dir_does_not_create_a_database(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "DATA_DIR", "")

    with pytest.raises(RuntimeError, match="DATA_DIR"):
        db_full_path()

    assert list(tmp_path.iterdir()) == []

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests pour nihil.config (chemins et ensure_filesystem)."""

import pytest
from pathlib import Path

from nihil.config import (
    NIHIL_HOME,
    BROWSER_UI_PASSWORDS_FILE,
    MY_RESOURCES_DIR,
    ensure_filesystem,
)
from nihil.config.user_config import NihilConfig
class TestConfigPaths:
    """Vérification des constantes de chemins."""

    def test_nihil_home_sous_home(self):
        assert NIHIL_HOME == Path.home() / ".nihil"

    def test_browser_ui_passwords_file(self):
        assert BROWSER_UI_PASSWORDS_FILE == NIHIL_HOME / "browser_ui_passwords.json"

    def test_my_resources_dir(self):
        assert MY_RESOURCES_DIR == NIHIL_HOME / "my-resources"


class TestEnsureFilesystem:
    """Vérification de ensure_filesystem (avec répertoire temporaire)."""

    def test_ensure_filesystem_creates_setup_dirs(self, tmp_path, monkeypatch):
        monkeypatch.setattr("nihil.config.defaults.NIHIL_HOME", tmp_path / "nihil")
        ensure_filesystem()
        base = tmp_path / "nihil" / "my-resources" / "setup"
        assert (base / "zsh").is_dir()
        assert (base / "zsh" / "zshrc").exists()
        assert (base / "zsh" / "aliases").exists()
        assert (base / "zsh" / "history").exists()
        assert (base / "nvim").is_dir()
        assert (base / "nvim" / "init.vim").exists()
        assert (base / "tmux").is_dir()
        assert (base / "tmux" / "tmux.conf").exists()
        assert (base / "zellij").is_dir()

    def test_ensure_filesystem_makes_nihil_home_private(self, tmp_path, monkeypatch):
        home = tmp_path / "nihil"
        home.mkdir(mode=0o755)
        monkeypatch.setattr("nihil.config.defaults.NIHIL_HOME", home)
        ensure_filesystem()
        assert home.stat().st_mode & 0o777 == 0o700

    def test_ensure_filesystem_idempotent(self, tmp_path, monkeypatch):
        monkeypatch.setattr("nihil.config.defaults.NIHIL_HOME", tmp_path / "nihil")
        ensure_filesystem()
        ensure_filesystem()
        base = tmp_path / "nihil" / "my-resources" / "setup"
        assert (base / "zsh" / "zshrc").exists()


class TestNihilConfig:
    def test_dev_prompt_enabled_for_old_configs(self):
        config = NihilConfig.__new__(NihilConfig)
        config._data = {"image_sources": {}}
        assert config.prompt_for_dev is True

    def test_wayland_by_default_falls_back_to_false_for_old_configs(self):
        config = NihilConfig.__new__(NihilConfig)
        config._data = {"display": {}}

        assert config.wayland_by_default is False

    def test_wayland_by_default_reads_config(self):
        config = NihilConfig.__new__(NihilConfig)
        config._data = {"display": {"wayland_by_default": True}}

        assert config.wayland_by_default is True


class TestCorruptConfigWarning:
    """A corrupt or non-mapping config.yml must warn and fall back to defaults, never crash."""

    def test_corrupt_yaml_warns_and_uses_defaults(self, tmp_path, monkeypatch, capsys):
        cfg = tmp_path / "config.yml"
        cfg.write_text("network: {default_network: host\n  broken: [unterminated")
        monkeypatch.setattr("nihil.config.user_config.CONFIG_FILE", cfg)
        config = NihilConfig()
        err = capsys.readouterr().err
        assert "could not read" in err
        assert config.default_network == "host"  # default still applies

    def test_non_mapping_yaml_warns_and_uses_defaults(self, tmp_path, monkeypatch, capsys):
        cfg = tmp_path / "config.yml"
        cfg.write_text("- just\n- a\n- list\n")
        monkeypatch.setattr("nihil.config.user_config.CONFIG_FILE", cfg)
        config = NihilConfig()
        err = capsys.readouterr().err
        assert "not a YAML mapping" in err
        assert config.default_shell == "zsh"


def test_default_shell_accepts_zellij(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yml"
    cfg.write_text("shell:\n  default_shell: zellij\n")
    monkeypatch.setattr("nihil.config.user_config.CONFIG_FILE", cfg)
    assert NihilConfig().default_shell == "zellij"

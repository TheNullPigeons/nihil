#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Gestion du fichier de configuration utilisateur ~/.nihil/config.yml."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import yaml

from nihil.config.defaults import NIHIL_HOME

CONFIG_FILE = NIHIL_HOME / "config.yml"

_DEFAULT_CONFIG: dict = {
    "network": {
        "default_network": "host",  # host | docker | nat | disabled
    },
    "workspace": {
        "default_path": None,  # None = pas de workspace par défaut
    },
    "container_defaults": {
        "privileged": False,
        "systemd": False,
        "image": None,  # None = ask at creation
        "browser_ui": False,
        "browser_ui_resolution": "1280x720",  # 1280x720 | 1920x1080 | 2560x1440
        "env": [],  # KEY=VALUE, or KEY to copy the host value
    },
    "shell": {
        "default_shell": "zsh",  # zsh | bash | tmux | zellij
        "logging": {
            "always_enable": False,
            "method": "asciinema",  # asciinema | script
        },
    },
    "my_resources": {
        "enabled": True,
        "path": str(NIHIL_HOME / "my-resources"),
    },
    "nihil_resources": {
        "enabled": True,
        "path": str(NIHIL_HOME / "nihil-resources"),
        "auto_update": False,
    },
    "display": {
        "x11_by_default": True,
        "wayland_by_default": True,
    },
    "updates": {
        "auto_check": True,
    },
    "nihil_history": {
        "sync_credentials": True,
        "sync_hosts": True,
    },
    "build": {
        "images_path": None,  # path to nihil-images source directory
    },
    "image_sources": {
        "home": str(NIHIL_HOME / "image-sources"),
        "active": "upstream",
        "channel": "main",
        "prompt_for_dev": True,
        "upstream_repo": "TheNullPigeons/nihil-images",
        "upstream_path": str(NIHIL_HOME / "image-sources" / "upstream" / "nihil-images"),
        "personal_path": None,
        "personal_repo": None,
        "personal_branch": None,
    },
}

_CONFIG_COMMENT = """\
# Nihil configuration file
# Generated automatically. Edit to customize your defaults.
#
# network.default_network     : host | docker | nat | disabled
# workspace.default_path      : absolute path used as default workspace (null = disabled)
# container_defaults.privileged: enable Docker privileged mode for new containers
# container_defaults.systemd  : run systemd as PID 1 in new containers (Docker 28+, cgroup v2)
# container_defaults.image    : image variant for new containers, e.g. full | ad | web (null = ask)
# container_defaults.browser_ui: enable the browser-based desktop in new containers
# container_defaults.browser_ui_resolution: 1280x720 | 1920x1080 | 2560x1440
# container_defaults.env      : environment variables for new containers, e.g. [TZ=Europe/Paris, HTTP_PROXY]
# shell.default_shell         : zsh | bash | tmux | zellij
# shell.logging.always_enable : always record shell sessions with asciinema
# shell.logging.method        : asciinema | script
# my_resources.enabled        : mount ~/.nihil/my-resources in every container
# my_resources.path           : custom path for my-resources
# nihil_resources.enabled     : mount the shared nihil-resources catalog (read-only) in every container
# nihil_resources.path        : local path of the cloned nihil-resources repository
# nihil_resources.auto_update : git pull nihil-resources at every container start
# display.x11_by_default      : enable X11 forwarding by default
# display.wayland_by_default  : enable Wayland socket forwarding by default
# updates.auto_check          : check for image updates on start
# nihil_history.sync_credentials: import credentials from NXC/Nmap into nihil-history
# nihil_history.sync_hosts     : import hosts from NXC/Nmap into nihil-history
# build.images_path           : path to nihil-images source directory (for nihil build)
# image_sources.active         : upstream | personal
# image_sources.channel        : main | dev (upstream images and nihil-resources branch)
# image_sources.prompt_for_dev : offer the dev channel during interactive install
# image_sources.personal_repo  : GitHub fork used for customized images
# image_sources.personal_branch: branch used for customized images

"""


class NihilConfig:
    """Lit et expose la configuration utilisateur depuis ~/.nihil/config.yml."""

    def __init__(self) -> None:
        self._data = self._load()

    @classmethod
    def from_file(cls, path: Path) -> "NihilConfig":
        """Load a config snapshot without making it the active config file."""
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or {}
        except (OSError, yaml.YAMLError) as e:
            raise ValueError(f"Cannot read config preset '{path}': {e}") from e
        if not isinstance(data, dict):
            raise ValueError(f"Config preset '{path}' must contain a YAML mapping.")
        config = cls.__new__(cls)
        config._data = _deep_merge(_DEFAULT_CONFIG, data)
        return config

    # ------------------------------------------------------------------
    # Chargement / sauvegarde
    # ------------------------------------------------------------------

    def _load(self) -> dict:
        if not CONFIG_FILE.exists():
            self._write_defaults()
            return _deep_copy(_DEFAULT_CONFIG)
        import sys
        try:
            with CONFIG_FILE.open("r", encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or {}
        except (OSError, yaml.YAMLError) as exc:
            print(
                f"Warning: could not read {CONFIG_FILE} ({exc}); using built-in defaults "
                "for this run. Fix the file to restore your settings.",
                file=sys.stderr,
            )
            data = {}
            persist_defaults = False
        else:
            if not isinstance(data, dict):
                print(
                    f"Warning: {CONFIG_FILE} is not a YAML mapping; using built-in defaults "
                    "for this run. Fix the file to restore your settings.",
                    file=sys.stderr,
                )
                data = {}
                persist_defaults = False
            else:
                persist_defaults = True
        merged = _deep_merge(_DEFAULT_CONFIG, data)
        if persist_defaults and merged != data:
            self._data = merged
            self.save()
        return merged

    def _write_defaults(self) -> None:
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with CONFIG_FILE.open("w", encoding="utf-8") as fh:
            fh.write(_CONFIG_COMMENT)
            yaml.dump(_DEFAULT_CONFIG, fh, default_flow_style=False, allow_unicode=True)

    def save(self) -> None:
        """Persiste la configuration courante sur disque."""
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with CONFIG_FILE.open("w", encoding="utf-8") as fh:
            fh.write(_CONFIG_COMMENT)
            yaml.dump(self._data, fh, default_flow_style=False, allow_unicode=True)

    # ------------------------------------------------------------------
    # Propriétés: network
    # ------------------------------------------------------------------

    @property
    def default_network(self) -> str:
        val = self._get("network", "default_network") or "host"
        if val not in ("host", "docker", "nat", "disabled"):
            return "host"
        return val

    # ------------------------------------------------------------------
    # Propriétés: workspace
    # ------------------------------------------------------------------

    @property
    def default_workspace(self) -> Optional[Path]:
        raw = self._get("workspace", "default_path")
        if raw:
            return Path(raw).expanduser().resolve()
        return None

    @property
    def default_privileged(self) -> bool:
        return bool(self._get("container_defaults", "privileged"))

    @property
    def default_systemd(self) -> bool:
        return bool(self._get("container_defaults", "systemd"))

    @property
    def default_image(self) -> Optional[str]:
        return self._get("container_defaults", "image") or None

    @property
    def default_browser_ui(self) -> bool:
        return bool(self._get("container_defaults", "browser_ui"))

    @property
    def default_browser_ui_resolution(self) -> str:
        value = self._get("container_defaults", "browser_ui_resolution")
        return value if value in ("1280x720", "1920x1080", "2560x1440") else "1280x720"

    @property
    def default_env(self) -> list[str]:
        value = self._get("container_defaults", "env")
        return [str(item) for item in value] if isinstance(value, list) else []

    # ------------------------------------------------------------------
    # Propriétés: shell
    # ------------------------------------------------------------------

    @property
    def default_shell(self) -> str:
        val = self._get("shell", "default_shell") or "zsh"
        if val not in ("zsh", "bash", "tmux", "zellij"):
            return "zsh"
        return val

    @property
    def logging_always_enable(self) -> bool:
        return bool(self._get("shell", "logging", "always_enable"))

    @property
    def logging_method(self) -> str:
        val = self._get("shell", "logging", "method") or "asciinema"
        if val not in ("asciinema", "script"):
            return "asciinema"
        return val

    # ------------------------------------------------------------------
    # Propriétés: my_resources
    # ------------------------------------------------------------------

    @property
    def my_resources_enabled(self) -> bool:
        val = self._get("my_resources", "enabled")
        return val if val is not None else True

    @property
    def my_resources_path(self) -> Path:
        raw = self._get("my_resources", "path")
        if raw:
            return Path(raw).expanduser().resolve()
        return NIHIL_HOME / "my-resources"

    # ------------------------------------------------------------------
    # Propriétés: nihil_resources
    # ------------------------------------------------------------------

    @property
    def nihil_resources_enabled(self) -> bool:
        val = self._get("nihil_resources", "enabled")
        return val if val is not None else True

    @property
    def nihil_resources_path(self) -> Path:
        raw = self._get("nihil_resources", "path")
        if raw:
            return Path(raw).expanduser().resolve()
        return NIHIL_HOME / "nihil-resources"

    @property
    def nihil_resources_auto_update(self) -> bool:
        return bool(self._get("nihil_resources", "auto_update"))

    # ------------------------------------------------------------------
    # Propriétés: display
    # ------------------------------------------------------------------

    @property
    def x11_by_default(self) -> bool:
        return bool(self._get("display", "x11_by_default"))

    @property
    def wayland_by_default(self) -> bool:
        return bool(self._get("display", "wayland_by_default"))

    # ------------------------------------------------------------------
    # Propriétés: updates
    # ------------------------------------------------------------------

    @property
    def auto_check_updates(self) -> bool:
        val = self._get("updates", "auto_check")
        return val if val is not None else True

    @property
    def nihil_history_sync_credentials(self) -> bool:
        return bool(self._get("nihil_history", "sync_credentials"))

    @property
    def nihil_history_sync_hosts(self) -> bool:
        return bool(self._get("nihil_history", "sync_hosts"))

    # ------------------------------------------------------------------
    # Propriétés: build
    # ------------------------------------------------------------------

    @property
    def images_path(self) -> Optional[Path]:
        raw = self._get("build", "images_path")
        if raw:
            return Path(raw).expanduser().resolve()
        return None

    # ------------------------------------------------------------------
    # Properties: image_sources
    # ------------------------------------------------------------------

    @property
    def image_sources_home(self) -> Path:
        raw = self._get("image_sources", "home")
        return Path(raw).expanduser().resolve() if raw else NIHIL_HOME / "image-sources"

    @property
    def image_source_active(self) -> str:
        return self._get("image_sources", "active") or "upstream"

    @property
    def image_channel(self) -> str:
        channel = self._get("image_sources", "channel")
        return channel if channel in ("main", "dev") else "main"

    def set_image_channel(self, channel: str) -> None:
        if channel not in ("main", "dev"):
            raise ValueError(f"Unknown image channel: {channel}")
        self._data.setdefault("image_sources", {})["channel"] = channel
        self.save()

    @property
    def prompt_for_dev(self) -> bool:
        return self._get("image_sources", "prompt_for_dev") is not False

    def disable_dev_prompt(self) -> None:
        self._data.setdefault("image_sources", {})["prompt_for_dev"] = False
        self.save()

    @property
    def image_sources_upstream_path(self) -> Path:
        raw = self._get("image_sources", "upstream_path")
        return Path(raw).expanduser().resolve() if raw else self.image_sources_home / "upstream" / "nihil-images"

    @property
    def personal_image_path(self) -> Optional[Path]:
        raw = self._get("image_sources", "personal_path")
        return Path(raw).expanduser().resolve() if raw else None

    @property
    def personal_image_repo(self) -> Optional[str]:
        return self._get("image_sources", "personal_repo")

    @property
    def personal_image_branch(self) -> Optional[str]:
        return self._get("image_sources", "personal_branch")

    def set_image_source(
        self,
        *,
        active: str,
        path: Path,
        personal_repo: Optional[str],
        personal_branch: Optional[str],
        upstream_path: Path,
        upstream_repo: Optional[str] = None,
    ) -> None:
        self._data.setdefault("image_sources", {})
        self._data["image_sources"].update({
            "active": active,
            "upstream_repo": upstream_repo or self._data["image_sources"].get("upstream_repo"),
            "upstream_path": str(upstream_path),
            "personal_path": str(path) if active == "personal" else self._data["image_sources"].get("personal_path"),
            "personal_repo": personal_repo,
            "personal_branch": personal_branch,
        })
        self._data.setdefault("build", {})["images_path"] = str(path)
        self.save()

    # ------------------------------------------------------------------
    # Helpers internes
    # ------------------------------------------------------------------

    def _get(self, *keys: str):
        node = self._data
        for key in keys:
            if not isinstance(node, dict):
                return None
            node = node.get(key)
        return node


# ------------------------------------------------------------------
# Utilitaires
# ------------------------------------------------------------------

def _deep_copy(d: dict) -> dict:
    import copy
    return copy.deepcopy(d)


def _deep_merge(base: dict, override: dict) -> dict:
    """Fusionne override dans base récursivement. base fournit les valeurs par défaut."""
    result = _deep_copy(base)
    for key, val in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(val, dict):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = val
    return result

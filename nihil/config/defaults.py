#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Configuration et chemins Nihil (fichiers utilisateur, répertoires)."""

from pathlib import Path

# Répertoire de base utilisateur Nihil
NIHIL_HOME = Path.home() / ".nihil"

# Fichier de stockage des mots de passe Browser UI (générés par le wrapper)
BROWSER_UI_PASSWORDS_FILE = NIHIL_HOME / "browser_ui_passwords.json"

# Répertoire my-resources monté dans les containers
MY_RESOURCES_DIR = NIHIL_HOME / "my-resources"

# Répertoire et dépôt git du catalogue partagé nihil-resources
NIHIL_RESOURCES_DIR = NIHIL_HOME / "nihil-resources"
NIHIL_RESOURCES_REPO = "https://github.com/TheNullPigeons/nihil-resources.git"


def ensure_filesystem() -> None:
    """Crée les répertoires et fichiers par défaut (~/.nihil/my-resources/setup/...)."""
    base = NIHIL_HOME / "my-resources" / "setup"
    # Workspaces, VPN configs and /etc/hosts backups hold engagement data: owner only.
    NIHIL_HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if NIHIL_HOME.stat().st_mode & 0o077:
            NIHIL_HOME.chmod(0o700)
    except OSError:
        pass
    (NIHIL_HOME / "vpn").mkdir(parents=True, exist_ok=True)

    # --- zsh ---
    zsh_path = base / "zsh"
    zsh_path.mkdir(parents=True, exist_ok=True)
    zshrc_path = zsh_path / "zshrc"
    if not zshrc_path.exists():
        zshrc_path.write_text(
            "# Ajoutez ici votre configuration zsh personnalisée\n"
            "# Elle sera chargée automatiquement dans vos containers Nihil\n"
        )
    aliases_path = zsh_path / "aliases"
    if not aliases_path.exists():
        aliases_path.write_text(
            "# Ajoutez ici vos alias personnalisés\n"
            "# Exemple : alias ll='ls -lah'\n"
        )
    history_path = zsh_path / "history"
    if not history_path.exists():
        history_path.write_text(
            "# Ajoutez ici vos commandes à pré-charger dans l'historique zsh\n"
        )

    # --- nvim ---
    nvim_path = base / "nvim"
    nvim_path.mkdir(parents=True, exist_ok=True)
    init_vim = nvim_path / "init.vim"
    if not init_vim.exists():
        init_vim.write_text(
            "\" Ajoutez ici votre configuration Neovim personnalisée\n"
            "\" Elle sera copiée dans ~/.config/nvim/ à l'intérieur du container\n"
        )

    # --- tmux ---
    tmux_path = base / "tmux"
    tmux_path.mkdir(parents=True, exist_ok=True)
    tmux_conf = tmux_path / "tmux.conf"
    if not tmux_conf.exists():
        tmux_conf.write_text(
            "# Ajoutez ici votre configuration tmux personnalisée\n"
            "# Elle sera fusionnée dans ~/.tmux.conf à l'intérieur du container\n"
            "# Exemple :\n"
            "# set -g mouse on\n"
        )

    # --- zellij ---
    # Created here, as the user: otherwise the container creates it as root. Left empty
    # because any file in it is copied over ~/.config/zellij in the container.
    (base / "zellij").mkdir(parents=True, exist_ok=True)

    # --- user setup script ---
    user_setup = base / "load_user_setup.sh"
    if not user_setup.exists():
        user_setup.write_text(
            "#!/bin/bash\n"
            "# Runs once at first container start.\n"
            "# Place your custom installs here.\n"
        )
        user_setup.chmod(0o755)

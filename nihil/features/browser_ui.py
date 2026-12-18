#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Browser UI : stockage des mots de passe (wrapper), détection de la page prête."""

import json
import os
import sys
from pathlib import Path
from typing import Optional
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

from nihil.config import BROWSER_UI_PASSWORDS_FILE


def _write_private(path: Path, data: dict) -> None:
    """Write the file as 0600 from the start, then swap it in atomically."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(data, indent=0))
    os.replace(tmp, path)


def save_password(container_name: str, password: str) -> None:
    """Enregistre le mot de passe Browser UI généré par le wrapper (clé = nom du container)."""
    path = BROWSER_UI_PASSWORDS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError:
            print(f"Warning: browser UI password file is corrupted, resetting.", file=sys.stderr)
        except OSError as e:
            print(f"Warning: could not read browser UI password file: {e}", file=sys.stderr)
    data[container_name] = password
    _write_private(path, data)


def load_password(container_name: str) -> Optional[str]:
    """Retourne le mot de passe stocké pour le container, ou None."""
    path = BROWSER_UI_PASSWORDS_FILE
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
        return data.get(container_name)
    except (json.JSONDecodeError, OSError):
        return None


def clear_password(container_name: str) -> None:
    """Supprime le mot de passe stocké quand le container est supprimé."""
    path = BROWSER_UI_PASSWORDS_FILE
    if not path.exists():
        return
    try:
        data = json.loads(path.read_text())
        data.pop(container_name, None)
        if data:
            _write_private(path, data)
        else:
            path.unlink()
    except (json.JSONDecodeError, OSError):
        pass


def get_session_str_for_recap(container, container_name: str) -> Optional[str]:
    """Retourne 'root:password' ou 'root:***' pour le récap; None si inconnu."""
    pwd = load_password(container_name)
    if pwd:
        return f"root:{pwd}"
    env_list = container.attrs.get("Config", {}).get("Env") or []
    if any(e.startswith("NIHIL_BROWSER_UI_PASSWORD=") for e in env_list):
        return "root:***"
    return None


def is_page_ready(port: int) -> bool:
    """True si la page de connexion Browser UI est servie (HTTP 200 + contenu 'Nihil')."""
    try:
        req = Request(f"http://127.0.0.1:{port}/", headers={"User-Agent": "Nihil-Wrapper"})
        with urlopen(req, timeout=3) as resp:
            if resp.status != 200:
                return False
            body = resp.read().decode("utf-8", errors="ignore")
            return "Nihil" in body
    except (URLError, HTTPError, OSError, ValueError):
        return False

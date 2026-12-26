#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Controller CLI Nihil: point d'entrée et dispatch des commandes."""

import getpass
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from docker.errors import APIError, DockerException
from nihil.config import ensure_filesystem, NihilConfig, NIHIL_HOME
from nihil.features.images import VARIANTS, VARIANT_DESCRIPTIONS
from nihil.features.browser_ui import (
    save_password as browser_ui_save_password,
    load_password as browser_ui_load_password,
    clear_password as browser_ui_clear_password,
    get_session_str_for_recap as browser_ui_get_session_str,
    is_page_ready as browser_ui_is_page_ready,
)
from nihil.manager import NihilManager
from nihil.manager.manager import WIREGUARD_DOWN, is_wireguard_config
from nihil.cli.parser import create_parser
from nihil.console import NihilFormatter, print_compact_banner
from nihil.exceptions import NihilError
from nihil.utils import NihilDoctor, log_command
from nihil import __version__


# Env var names whose values are never printed (recap, nht details).
SECRET_ENV_KEY = re.compile(r"PASS|SECRET|TOKEN|KEY|PWD|CRED|AUTH|COOKIE", re.I)


class NihilController:
    # Dockerfile per build variant (full uses the root Dockerfile), derived from
    # VARIANTS so every variant stays buildable. 'test' is build-only.
    _VARIANT_DOCKERFILES = {
        **{v: ("Dockerfile" if v == "full" else f"Dockerfile.{v}") for v in VARIANTS},
        "test": "Dockerfile.test",
    }

    def __init__(self):
        ensure_filesystem()
        self.config = NihilConfig()
        self.parser = create_parser()
        self.manager = None
        self.formatter = NihilFormatter()

    def _loading(self, message: str):
        console = getattr(self.formatter, "console", None)
        if not console:
            return nullcontext()
        return console.status(f"[cyan]{message}[/]", spinner="dots")

    def _image_registry_statuses(self, image_tags):
        """Retourne la disponibilité des tags sans télécharger leurs couches."""
        tags = list(dict.fromkeys(image_tags))
        with ThreadPoolExecutor(max_workers=min(4, len(tags) or 1)) as executor:
            results = executor.map(self.manager.check_image_available, tags)
        return dict(zip(tags, results))

    def _image_source_label(self, image):
        source = self.manager.get_image_source(image)
        if source != "local":
            return source
        version = self.manager.get_image_labels(image).get("org.nihil.version")
        return "Local_build" if version == "local" else "old_upstream"

    def _image_display_name(self, image):
        short_id = image.short_id.split(":")[-1]
        is_old_upstream = self._image_source_label(image) == "old_upstream"
        names = []
        for tag in image.tags or []:
            name = self.manager.short_image_name(tag)
            if is_old_upstream and tag.startswith("nihil/") and not tag.endswith(f"-{short_id}"):
                name += f"-{short_id}"
            names.append(name)
        if names:
            return ", ".join(names)
        if is_old_upstream:
            labels = self.manager.get_image_labels(image)
            variant = labels.get("org.nihil.variant")
            version = labels.get("org.nihil.version")
            if variant and version:
                return f"{variant}:{version}-{short_id}"
        return image.short_id

    @staticmethod
    def _parse_image_selection(selection: str, count: int) -> List[int]:
        """Parse numbered image selections such as ``2-10,12-14`` (1-based)."""
        indexes = []
        for part in selection.split(","):
            bounds = part.split("-", 1)
            if not all(bound.isdigit() for bound in bounds) or len(bounds) > 2:
                raise ValueError(f"Invalid image selection: {selection}")
            start = int(bounds[0])
            end = int(bounds[-1])
            if start < 1 or end < start or end > count:
                raise ValueError(f"Image selection out of range: {part}")
            indexes.extend(range(start - 1, end))
        return list(dict.fromkeys(indexes))

    @staticmethod
    def _is_numbered_image_selection(value: str) -> bool:
        return bool(value) and all(char.isdigit() or char in ",-" for char in value)

    def _format_image_status(self, image_tag, registry_status):
        """Décrit à la fois la disponibilité distante et l'état de la copie locale."""
        if image_tag.startswith("nihil/"):
            return ("Local", self.formatter.CYAN)
        if registry_status is False:
            return ("Unavailable", self.formatter.RED)
        if registry_status is None:
            return ("Unknown", self.formatter.YELLOW)
        if self.manager.get_image_info(image_tag):
            update = self.manager.check_image_update(image_tag)
            if update is True:
                return ("Update available", self.formatter.YELLOW)
            if update is False:
                return ("Updated", self.formatter.GREEN)
            return ("Installed", self.formatter.YELLOW)
        return "Available"

    TMUX_COMMAND = "tmux new-session -A -s nihil"
    # docker exec gives zellij no $SHELL, so it would fall back to sh.
    ZELLIJ_COMMAND = "zellij attach --create nihil options --default-shell zsh"

    def _start_shell_command(self, args, config=None) -> str:
        if getattr(args, "tmux", False):
            return self.TMUX_COMMAND
        if getattr(args, "zellij", False):
            return self.ZELLIJ_COMMAND
        shell = getattr(config or self.config, "default_shell", "zsh")
        if shell == "tmux":
            return self.TMUX_COMMAND
        if shell == "zellij":
            return self.ZELLIJ_COMMAND
        if shell == "bash":
            return "bash"
        return "zsh"

    def _resolve_vpn_config_path(self, vpn_arg) -> Optional[str]:
        if not vpn_arg:
            return None
        if vpn_arg is not True:
            return str(Path(vpn_arg).expanduser().resolve())

        vpn_dir = NIHIL_HOME / "vpn"
        default_file = vpn_dir / "client.ovpn"
        if default_file.is_file():
            return str(default_file.resolve())

        configs = sorted([*vpn_dir.glob("*.ovpn"), *vpn_dir.glob("*.conf")])
        if len(configs) == 1:
            return str(configs[0].resolve())
        if not configs:
            raise FileNotFoundError(
                f"No VPN config found in {vpn_dir}. Add client.ovpn (or a WireGuard .conf) there or run: nihil start <name> --vpn /path/to/config"
            )
        raise ValueError(
            f"Multiple VPN configs found in {vpn_dir}. Use: nihil start <name> --vpn /path/to/config"
        )

    def _apply_vpn_network_policy(self, args, explicit_network: bool) -> bool:
        if not getattr(args, "vpn", None) or args.network != "host":
            return True
        if explicit_network:
            print(self.formatter.error(
                "VPN cannot be used with --network host because the VPN would modify the host network namespace. "
                "Use --network docker or omit --network."
            ), file=sys.stderr)
            return False
        print(self.formatter.warning(
            "VPN requested: switching network mode from host to docker to keep VPN routes inside the container."
        ))
        args.network = "docker"
        return True

    def _container_uses_host_network(self, container) -> bool:
        return (container.attrs.get("HostConfig") or {}).get("NetworkMode") == "host"

    def _vpn_auth(self, args) -> Optional[Tuple[str, str]]:
        """(user, password) from --vpn-user/--vpn-pass, prompting for a missing password."""
        user, password = getattr(args, "vpn_user", None), getattr(args, "vpn_pass", None)
        if user is None:
            if password is not None:
                raise ValueError("--vpn-pass requires --vpn-user.")
            return None
        if password is None:
            password = getpass.getpass(f"VPN password for {user}: ")
        # OpenVPN reads the auth file as one line for the user, one for the password.
        if "\n" in user or "\n" in password:
            raise ValueError("VPN user and password cannot contain newlines.")
        return user, password

    def _ensure_vpn(self, container, auth: Optional[Tuple[str, str]] = None) -> None:
        """Bring back the VPN nihil configured for this container if its tunnel is down."""
        env = container.attrs.get("Config", {}).get("Env") or []
        if any(e in ("NIHIL_VPN=managed", "NIHIL_VPN=1") for e in env) and not self.manager.wait_for_vpn(container, timeout=2):
            self._start_vpn_with_feedback(container, auth=auth)

    def _start_vpn_with_feedback(self, container, config_path: Optional[str] = None,
                                 auth: Optional[Tuple[str, str]] = None) -> None:
        """Start the VPN inside the container and wait for the tunnel with a visual spinner."""
        config_path = config_path or self.manager.managed_vpn_config(container)
        wireguard = is_wireguard_config(config_path)
        if wireguard and auth:
            print(self.formatter.warning("--vpn-user/--vpn-pass only apply to OpenVPN; ignored for this WireGuard config."))
            auth = None
        name, interface = ("WireGuard", Path(config_path).stem) if wireguard else ("OpenVPN", "tun0")
        conflicts = self.manager.find_vpn_conflicts(container, config_path)
        if conflicts:
            print(self.formatter.warning(
                f"This VPN config is already in use by running container(s): {', '.join(conflicts)}. "
                "Most VPN servers allow one session per identity, so the tunnels will keep dropping. "
                "Stop the other container or use a different config."
            ))
        try:
            with self._loading(f"Starting {name} and waiting for tunnel ({interface})..."):
                connected = self.manager.start_vpn(container, config_path=config_path, auth=auth)
            if connected:
                print(self.formatter.success("VPN tunnel established."))
            else:
                print(self.formatter.warning(
                    f"VPN tunnel ({interface}) is not up. "
                    "Full log: /var/log/nihil/vpn.log inside the container."
                ))
                log = self.manager.vpn_log_tail(container)
                if log:
                    print(log)
        except KeyboardInterrupt:
            print(self.formatter.warning(
                f"Skipping VPN wait (Ctrl+C). {name} is still starting in background."
            ))

    def run(self, args: Optional[list] = None) -> int:
        parsed_args = self.parser.parse_args(args)
        should_show_banner = (
            parsed_args.command is not None and
            parsed_args.command not in ["version", "completion", "config", "exec", "tui"] and
            not (parsed_args.command == "start" and not getattr(parsed_args, "verbose", False)) and
            not (parsed_args.command == "doctor" and (parsed_args.report == "-" or parsed_args.json))
        )
        if should_show_banner:
            print_compact_banner()
        if parsed_args.command is None:
            self.parser.print_help()
            return 0
        if parsed_args.command == "version":
            print(f"Nihil version {__version__}")
            return 0
        if parsed_args.command == "tui":
            from nihil.tui.app import main as tui_main
            return tui_main()
        if parsed_args.command == "doctor":
            doctor = NihilDoctor(formatter=self.formatter, manager_factory=self._configured_manager)
            if parsed_args.json:
                return doctor.run(output="json")
            if parsed_args.report == "-":
                return doctor.run(output="report")
            return doctor.run(report_file=parsed_args.report)
        if parsed_args.command == "config":
            return self._cmd_config(parsed_args)
        if parsed_args.command == "resources":
            return self._cmd_resources(parsed_args)
        if parsed_args.command == "image" and parsed_args.image_action != "list":
            return self._cmd_image(parsed_args)
        try:
            self._configured_manager()
        except NihilError as e:
            print(self.formatter.error(str(e)), file=sys.stderr)
            return e.exit_code
        if parsed_args.command == "info":
            return self._cmd_info(parsed_args)
        elif parsed_args.command == "image":
            return self._cmd_image(parsed_args)
        elif parsed_args.command == "images":
            return self._cmd_images()
        elif parsed_args.command == "start":
            return self._cmd_start(parsed_args)
        elif parsed_args.command == "stop":
            return self._cmd_stop(parsed_args)
        elif parsed_args.command == "restart":
            return self._cmd_restart(parsed_args)
        elif parsed_args.command == "remove":
            return self._cmd_remove(parsed_args)
        elif parsed_args.command == "exec":
            return self._cmd_exec(parsed_args)
        elif parsed_args.command == "update":
            return self._cmd_update(parsed_args)
        elif parsed_args.command == "install":
            return self._cmd_install(parsed_args)
        elif parsed_args.command == "uninstall":
            return self._cmd_uninstall(parsed_args)
        elif parsed_args.command == "upgrade":
            return self._cmd_upgrade(parsed_args)
        elif parsed_args.command == "tools":
            return self._cmd_tools(parsed_args)
        elif parsed_args.command == "build":
            return self._cmd_build(parsed_args)
        elif parsed_args.command == "completion":
            return self._cmd_completion(parsed_args)
        return 0

    def _configured_manager(self) -> NihilManager:
        self.manager = NihilManager()
        self._configure_image_registry()
        return self.manager

    def _configure_image_registry(self) -> None:
        """Point short image references to the currently active fork."""
        self.manager.personal_image_repo = self.config.personal_image_repo
        if self.config.image_source_active != "personal" or not self.config.personal_image_repo:
            tag = "dev" if self.config.image_channel == "dev" else "latest"
            self.manager.AVAILABLE_IMAGES = {
                variant: f"ghcr.io/thenullpigeons/{variant}:{tag}"
                for variant in VARIANTS
            }
            self.manager.DEFAULT_IMAGE = self.manager.AVAILABLE_IMAGES["full"]
            return
        owner = self.config.personal_image_repo.split("/", 1)[0].lower()
        branch = getattr(self.config, "personal_image_branch", "")
        image_tag = branch.replace("/", "-") if branch else "latest"
        self.manager.AVAILABLE_IMAGES = {
            variant: f"ghcr.io/{owner}/{variant}:{image_tag}"
            for variant in VARIANTS
        }
        self.manager.DEFAULT_IMAGE = self.manager.AVAILABLE_IMAGES["full"]

    def _login_personal_registry(self) -> None:
        """Use the GitHub CLI token for private GHCR packages in the fork."""
        if self.config.image_source_active != "personal" or not self.config.personal_image_repo:
            return
        owner = self.config.personal_image_repo.split("/", 1)[0]
        try:
            token = subprocess.run(
                ["gh", "auth", "token"], check=True, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ).stdout.strip()
            if token:
                self.manager.client.login(username=owner, password=token, registry="ghcr.io")
        except (FileNotFoundError, subprocess.CalledProcessError, AttributeError):
            # Public images remain downloadable without authentication.
            pass

    def _parse_env_args(self, env_args: Optional[List[str]]) -> Optional[Dict[str, str]]:
        """Convertit une liste de '--env KEY[=VALUE]' en dict. VALUE absente => valeur reprise de l'hôte.
        Renvoie None (et affiche une erreur) si un KEY est invalide."""
        environment: Dict[str, str] = {}
        for item in env_args or []:
            key, sep, value = item.partition("=")
            key = key.strip()
            if not key:
                print(self.formatter.error(f"Invalid --env value: '{item}' (expected KEY or KEY=VALUE)."), file=sys.stderr)
                return None
            environment[key] = value if sep else os.environ.get(key, "")
        return environment

    @staticmethod
    def _resolve_display_forwarding(enable_x11: bool, enable_wayland: bool, browser_ui_enabled: bool):
        """Browser UI runs its own isolated desktop inside the container (noVNC).
        Also forwarding the host's X11/Wayland socket into that same container would
        let anything running on that desktop (a wallpaper setter, for instance) reach
        the host's real display and affect it directly, so the two are mutually
        exclusive. Returns (enable_x11, enable_wayland, info_messages)."""
        messages: List[str] = []
        if browser_ui_enabled:
            if enable_x11:
                messages.append(
                    "Browser UI enabled: disabling host X11 forwarding for this container "
                    "(it would otherwise share your real desktop instead of its own isolated one)."
                )
                enable_x11 = False
            if enable_wayland:
                messages.append(
                    "Browser UI enabled: disabling host Wayland forwarding for this container "
                    "(it would otherwise share your real desktop instead of its own isolated one)."
                )
                enable_wayland = False
        return enable_x11, enable_wayland, messages

    def _resolve_start_preset(self, args, container_existed: bool, verbose: bool):
        """Resolve a --preset into (config, options, scripts) and merge it into args.

        Returns an int exit code on error, or the (config, options, scripts) tuple.
        """
        config = self.config
        preset_options: dict = {}
        preset_scripts = None
        if getattr(args, "preset", None) is None:
            return config, preset_options, preset_scripts
        if container_existed:
            print(self.formatter.error("--preset can only be used when creating a new container."), file=sys.stderr)
            return 1
        if not args.preset and not sys.stdin.isatty():
            print(self.formatter.error("Pass a preset name when selecting without a terminal."), file=sys.stderr)
            return 1
        from nihil.features.config_presets import choose_preset, load_preset, load_preset_options, load_preset_scripts
        preset_name = args.preset or choose_preset()
        if not preset_name:
            print(self.formatter.error("No config preset selected."), file=sys.stderr)
            return 1
        try:
            config = load_preset(preset_name)
            preset_options = load_preset_options(preset_name)
            preset_scripts = load_preset_scripts(preset_name, preset_options)
        except (FileNotFoundError, ValueError) as e:
            print(self.formatter.error(str(e)), file=sys.stderr)
            return 1
        self._apply_preset_options(args, preset_options)
        if verbose:
            print(self.formatter.info(f"Using config preset '{preset_name}'."))
        return config, preset_options, preset_scripts

    @staticmethod
    def _apply_preset_options(args, preset_options: dict) -> None:
        """Fill CLI args from a preset's saved container options, without overriding explicit flags."""
        for field, value in preset_options.items():
            if field == "scripts":
                continue
            if field == "env":
                args.env = [*(value or []), *(args.env or [])]
            elif field == "browser_ui_resolution":
                # The parser always fills a default, so only an explicit flag may win over the preset.
                if not args.browser_ui_resolution_explicit:
                    args.browser_ui_resolution = value
            elif field in {"workspace", "workspace_here"}:
                if args.workspace is None and args.workspace_here is None:
                    setattr(args, field, value)
            elif getattr(args, field, None) is None:
                setattr(args, field, value)

    def _cmd_start(self, args) -> int:
        _NOT_CHECKED = object()
        _update_cache = [_NOT_CHECKED]

        def get_update(c):
            if _update_cache[0] is _NOT_CHECKED:
                _update_cache[0] = self._check_image_update(c) if config.auto_check_updates else None
            return _update_cache[0]

        container_name = args.name
        verbose = getattr(args, "verbose", False)

        def verbose_info(message: str) -> None:
            if verbose:
                print(self.formatter.info(message))

        verbose_info(f"Looking for container '{container_name}'...")
        container = self.manager.get_container(container_name)
        container_existed = container is not None
        if container_existed and getattr(args, "systemd", False) and container.attrs.get("Config", {}).get("Cmd") != ["systemd"]:
            print(self.formatter.error(f"Enable systemd by recreating this container: nihil upgrade {container_name} --systemd"))
            return 1
        preset_result = self._resolve_start_preset(args, container_existed, verbose)
        if isinstance(preset_result, int):
            return preset_result
        config, preset_options, preset_scripts = preset_result
        startup_scripts = None
        if getattr(args, "script", False):
            if not sys.stdin.isatty():
                print(self.formatter.error("Use --startup-script NAME when selecting scripts without a terminal."), file=sys.stderr)
                return 1
            from nihil.features.startup_scripts import select_startup_scripts
            startup_scripts = select_startup_scripts()
            if startup_scripts is None:
                print(self.formatter.info("Startup script selection cancelled."))
                return 1
        elif getattr(args, "startup_script", None):
            from nihil.features.startup_scripts import resolve_startup_scripts
            try:
                startup_scripts = resolve_startup_scripts(args.startup_script)
            except ValueError as e:
                print(self.formatter.error(str(e)), file=sys.stderr)
                return 1
        elif preset_scripts is not None:
            startup_scripts = preset_scripts
        explicit_network = args.network is not None
        if args.privileged is None:
            args.privileged = getattr(config, "default_privileged", False)
        if getattr(args, "systemd", None) is None:
            # The config default only shapes new containers; existing ones keep their mode.
            args.systemd = not container_existed and getattr(config, "default_systemd", False)
        if getattr(args, "browser_ui", None) is None:
            args.browser_ui = getattr(config, "default_browser_ui", False)
        if not container_existed:
            # Config first: for a repeated key, the preset and then --env win.
            args.env = [*getattr(config, "default_env", []), *(args.env or [])]
        if not getattr(args, "browser_ui_resolution_explicit", False) and not preset_options.get("browser_ui_resolution"):
            args.browser_ui_resolution = getattr(config, "default_browser_ui_resolution", "1280x720")
        for field in ("tmux", "zellij", "no_shell"):
            if getattr(args, field, None) is None:
                setattr(args, field, False)

        # Appliquer les defaults de config pour les options non spécifiées par l'utilisateur
        if args.network is None:
            args.network = config.default_network
        if not self._apply_vpn_network_policy(args, explicit_network):
            return 1
        try:
            vpn_auth = self._vpn_auth(args)
        except ValueError as e:
            print(self.formatter.error(str(e)), file=sys.stderr)
            return 1
        from nihil.utils.platform_info import get_host_os, get_docker_engine, host_network_supported, HostOS
        _host_os = get_host_os()
        _docker_engine = get_docker_engine(self.manager.client)
        if not host_network_supported(_host_os, _docker_engine) and args.network == "host":
            print(self.formatter.warning(
                "Host networking is not supported on this platform. Switching to 'docker' network mode."
            ))
            args.network = "docker"
        enable_x11 = config.x11_by_default if args.disable_x11 is None else not args.disable_x11
        enable_wayland = config.wayland_by_default if args.disable_wayland is None else not args.disable_wayland
        args.enable_x11 = enable_x11
        args.enable_wayland = enable_wayland
        if _host_os == HostOS.MACOS and enable_x11:
            print(self.formatter.info(
                "macOS detected: using XQuartz for X11. Make sure XQuartz is running and run 'xhost +localhost' on your host."
            ))
        if args.no_my_resources is None:
            args.no_my_resources = not config.my_resources_enabled
        if args.no_nihil_resources is None:
            args.no_nihil_resources = not config.nihil_resources_enabled
        if not getattr(args, "no_nihil_resources", False):
            nr_path = config.nihil_resources_path
            if not nr_path.exists():
                if self._prompt_install_nihil_resources(nr_path):
                    rc = self._clone_nihil_resources(nr_path)
                    if rc != 0:
                        # Échec ou refus du clone : on continue sans monter
                        args.no_nihil_resources = True
                else:
                    args.no_nihil_resources = True
            elif config.nihil_resources_auto_update:
                self._nihil_resources_pull(nr_path, quiet=True)
        if args.log is None:
            args.log = config.logging_always_enable
        if args.workspace is None and not args.workspace_here and config.default_workspace:
            args.workspace = str(config.default_workspace)
        if container:
            verbose_info(f"Container '{container_name}' found.")
            if getattr(args, "env", None):
                print(self.formatter.warning(
                    f"Container '{container_name}' already exists; --env is ignored. "
                    f"Recreate it to apply new environment variables, e.g.: nihil upgrade {container_name} --env ..."
                ))
            if getattr(args, "hostname", None):
                print(self.formatter.warning(
                    f"Container '{container_name}' already exists; --hostname is ignored. "
                    f"Recreate it to change its hostname, e.g.: nihil upgrade {container_name} --hostname {args.hostname}"
                ))
            if getattr(args, "vpn", None) and self._container_uses_host_network(container):
                print(self.formatter.error(
                    "This existing container uses host networking. VPN is refused because the VPN would modify the host network namespace. "
                    f"Recreate it with VPN support, e.g.: nihil remove {container_name} && nihil start {container_name} --vpn"
                ))
                return 1
            if container.status == "running":
                if verbose:
                    print(self.formatter.warning(f"Container '{container_name}' is already running."))
            else:
                verbose_info(f"Starting container '{container_name}'...")
                self.manager.start_container(container)
                if verbose:
                    print(self.formatter.success(f"Container '{container_name}' started successfully."))
            env_list = container.attrs.get("Config", {}).get("Env") or []
            if not getattr(args, "vpn", None):
                self._ensure_vpn(container, auth=vpn_auth)
            delay_info = not args.no_shell and any(e == "NIHIL_BROWSER_UI=1" for e in env_list)
            if verbose and not delay_info:
                self._print_container_info(container, args, created=False, update_available=get_update(container))
        else:
            verbose_info(f"Container '{container_name}' doesn't exist. Creating...")
            network_map = {"host": "host", "disabled": "none", "docker": "bridge", "nat": "bridge"}
            image_arg = args.image or getattr(config, "default_image", None)
            if image_arg is None:
                from rich.console import Console
                from rich.prompt import IntPrompt
                console = Console()
                print(self.formatter.info("No image specified. Please select one:"))
                local_variants = self.manager.list_local_variants()
                all_variants: dict = {**self.manager.AVAILABLE_IMAGES, **{
                    k: v for k, v in local_variants.items() if k not in self.manager.AVAILABLE_IMAGES
                }}
                variants = list(all_variants.keys())
                registry_statuses = self._image_registry_statuses(
                    [tag for tag in all_variants.values() if not tag.startswith("nihil/")]
                )
                rows = []
                for i, variant in enumerate(variants):
                    if variant in local_variants and variant not in self.manager.AVAILABLE_IMAGES:
                        desc = "Local build"
                    elif "ad" in variant:
                        desc = "Active Directory tools"
                    elif "web" in variant:
                        desc = "Web Hacking tools"
                    elif "defender" in variant:
                        desc = "Blue Team / DFIR tools"
                    elif "mobile" in variant:
                        desc = "Mobile (Android / iOS) tools"
                    else:
                        desc = "The whole flock"
                    image_tag = all_variants[variant]
                    info = self.manager.get_image_info(image_tag)
                    if info:
                        size_gb = info["size_bytes"] / (1024 ** 3)
                        size_str = f"{size_gb:.2f} GB"
                        installed = "Yes"
                    else:
                        size_str = "-"
                        installed = "No"
                    status = self._format_image_status(image_tag, registry_statuses.get(image_tag))
                    rows.append([str(i + 1), variant, desc, size_str, installed, status])
                self.formatter.print_table(["#", "VARIANT", "DESCRIPTION", "SIZE", "INSTALLED", "STATUS"], rows)
                choices_indices = list(range(1, len(variants) + 1))
                try:
                    choice = IntPrompt.ask("Select an image", choices=[str(c) for c in choices_indices], default=1)
                    image_arg = variants[choice - 1]
                except KeyboardInterrupt:
                    print("\nAborted.")
                    return 1
            image = self.manager.resolve_image_tag(image_arg) or self.manager.DEFAULT_IMAGE
            verbose_info(f"Using image variant: {image_arg} ({image})")
            try:
                vpn_path = self._resolve_vpn_config_path(getattr(args, "vpn", None))
            except (FileNotFoundError, ValueError) as e:
                print(self.formatter.error(str(e)), file=sys.stderr)
                return 1
            workspace_path = args.workspace
            if workspace_path is None and getattr(args, "workspace_here", False):
                workspace_path = os.getcwd()
            
            # Utiliser le default de la config, ou créer un propre au container par défaut
            if workspace_path is None:
                if getattr(config, "default_workspace", None):
                    workspace_path = str(config.default_workspace)
                else:
                    from nihil.config.defaults import NIHIL_HOME
                    default_ws = NIHIL_HOME / "workspaces" / container_name
                    default_ws.mkdir(parents=True, exist_ok=True)
                    workspace_path = str(default_ws)

            if workspace_path is not None:
                workspace_path = str(Path(workspace_path).expanduser().resolve())
            browser_ui_enabled = getattr(args, "browser_ui", False)
            browser_ui_resolution = getattr(args, "browser_ui_resolution", None) or "1280x720"
            enable_x11, enable_wayland, display_messages = self._resolve_display_forwarding(
                enable_x11, enable_wayland, browser_ui_enabled
            )
            for message in display_messages:
                print(self.formatter.info(message))
            args.enable_x11 = enable_x11
            args.enable_wayland = enable_wayland
            browser_ui_port = getattr(args, "browser_ui_port", None)
            if browser_ui_port is not None and not (1 <= browser_ui_port <= 65535):
                print(self.formatter.error(f"Invalid port: {browser_ui_port}. Must be between 1 and 65535."), file=sys.stderr)
                return 1
            browser_ui_password = getattr(args, "browser_ui_password", None)
            if browser_ui_enabled and browser_ui_password is None:
                browser_ui_password = secrets.token_urlsafe(12)
                browser_ui_save_password(container_name, browser_ui_password)
            environment = self._parse_env_args(getattr(args, "env", None))
            if environment is None:
                return 1
            environment.update({
                "NIHIL_HISTORY_SYNC_CREDENTIALS": str(int(config.nihil_history_sync_credentials)),
                "NIHIL_HISTORY_SYNC_HOSTS": str(int(config.nihil_history_sync_hosts)),
            })
            container = self.manager.create_container(
                name=container_name,
                image=image,
                privileged=args.privileged,
                network_mode=network_map.get(args.network, args.network),
                workspace=workspace_path,
                vpn=bool(vpn_path),
                vpn_config_path=vpn_path,
                enable_x11=enable_x11,
                enable_wayland=enable_wayland,
                disable_my_resources=getattr(args, "no_my_resources", False),
                my_resources_path=config.my_resources_path,
                disable_nihil_resources=getattr(args, "no_nihil_resources", False),
                nihil_resources_path=config.nihil_resources_path,
                browser_ui=browser_ui_enabled,
                browser_ui_resolution=browser_ui_resolution if browser_ui_enabled else None,
                browser_ui_port=browser_ui_port if browser_ui_enabled else None,
                browser_ui_password=browser_ui_password if browser_ui_enabled else None,
                environment=environment,
                systemd=getattr(args, "systemd", False),
                hostname=getattr(args, "hostname", None),
            )
            verbose_info(f"Container '{container_name}' created.")
            verbose_info(f"Starting container '{container_name}'...")
            with self._loading(f"Starting container '{container_name}'..."):
                self.manager.start_container(container)
            if verbose:
                print(self.formatter.success(f"Container '{container_name}' created and started successfully."))
            if not getattr(args, "no_my_resources", False) and startup_scripts is None:
                try:
                    output = self.manager.run_user_setup_script(container)
                    if verbose and output is not None:
                        verbose_info("Running load_user_setup.sh...")
                        if output:
                            print(output)
                        print(self.formatter.success("User setup script completed."))
                except RuntimeError as e:
                    print(self.formatter.warning(f"User setup script failed: {e}"))
            if bool(vpn_path):
                self._start_vpn_with_feedback(container, auth=vpn_auth)
            if verbose and not (browser_ui_enabled and not args.no_shell):
                self._print_container_info(container, args, created=True, update_available=get_update(container))
        for startup_script in startup_scripts or []:
            try:
                output = self.manager.run_startup_script(container, startup_script)
                if output:
                    print(output)
                print(self.formatter.success(f"Startup script '{startup_script.name}' completed."))
            except RuntimeError as e:
                print(self.formatter.warning(f"Startup script failed: {e}"))
        command = self._start_shell_command(args, config=config)
        try:
            vpn_path = self._resolve_vpn_config_path(getattr(args, "vpn", None))
        except (FileNotFoundError, ValueError) as e:
            print(self.formatter.error(str(e)), file=sys.stderr)
            return 1
        if container_existed and vpn_path:
            if not self.manager.container_has_tun(container):
                print(self.formatter.error(
                    "This container has no VPN support (/dev/net/tun missing). "
                    "To use VPN, create a new container with --vpn, e.g.: nihil remove demo && nihil start demo --vpn ~/vpn/file.ovpn"
                ))
            else:
                vpn_file = Path(vpn_path).expanduser().resolve()
                if vpn_file.is_file():
                    env_list = container.attrs.get("Config", {}).get("Env") or []
                    if "NIHIL_VPN=1" in env_list:
                        with self._loading("Waiting for the legacy VPN before replacing it..."):
                            legacy_ready = self.manager.wait_for_vpn(container)
                        if not legacy_ready:
                            print(self.formatter.error("Legacy VPN is not ready; refusing to start a competing OpenVPN process. Retry after startup completes."))
                            return 1
                    wireguard = is_wireguard_config(vpn_file.name)
                    session_path = "/tmp/nihil_vpn.conf" if wireguard else "/tmp/nihil_vpn.ovpn"
                    if self.manager.copy_file_into_container(container, str(vpn_file), session_path):
                        self.manager.stop_vpn(container)
                        self._start_vpn_with_feedback(container, config_path=session_path, auth=vpn_auth)
                        teardown = (f"sh -c {shlex.quote(WIREGUARD_DOWN)} sh {session_path}"
                                    if wireguard else "killall openvpn")
                        command = f"sh -c {shlex.quote(command + f'; {teardown} >/dev/null 2>&1')}"
                    else:
                        print(self.formatter.warning("Could not copy VPN config into container. Start the VPN manually if needed."))
                else:
                    print(self.formatter.warning(f"VPN file not found: {vpn_file}"))
        if not args.no_shell:
            if args.log and not command.startswith("sh -c "):
                import datetime
                timestamp = datetime.datetime.now().strftime("%d-%m-%Y_%H-%M-%S")
                logfile = f"/workspace/logs/{timestamp}_shell.asciinema"
                title = f"Nihil Session {timestamp}"
                self.manager.exec_in_container(container, "mkdir -p /workspace/logs")
                print(self.formatter.info(f"Logging session to {logfile}"))
                recorded_command = f"NIHIL_SESSION_RECORDING=1 {command}"
                command = (
                    "asciinema rec -i 2 --stdin --quiet "
                    f"--command {shlex.quote(recorded_command)} "
                    f"--title {shlex.quote(title)} {shlex.quote(logfile)}"
                )
            env_list = container.attrs.get("Config", {}).get("Env") or []
            browser_ui_port = None
            if any(e == "NIHIL_BROWSER_UI=1" for e in env_list):
                for e in env_list:
                    if e.startswith("NIHIL_BROWSER_UI_PORT="):
                        try:
                            browser_ui_port = int(e.split("=", 1)[1])
                            break
                        except ValueError:
                            pass
            if browser_ui_port:
                ready = False
                progress = ""
                loading = self._loading("Starting Browser UI...")
                with loading:
                    deadline = time.monotonic() + 180
                    while time.monotonic() < deadline:
                        try:
                            exit_code, output = container.exec_run(["cat", "/tmp/nihil_browser_ui_status"])
                            progress = output.decode("utf-8", errors="replace").strip() if exit_code == 0 else ""
                            if progress and hasattr(loading, "update"):
                                loading.update(f"[cyan]{progress}...[/]")
                        except Exception:
                            pass
                        if browser_ui_is_page_ready(browser_ui_port):
                            ready = True
                            break
                        time.sleep(2)
                if ready:
                    if verbose:
                        print(self.formatter.success("Browser UI ready."))
                else:
                    print(self.formatter.warning(
                        "Browser UI is not ready yet"
                        + (f" (last step: {progress})" if progress else "")
                        + "; the first start installs the desktop and can take several minutes. "
                        f"Follow it with: docker exec {container.name} cat /tmp/nihil_browser_ui_status"
                    ))
                session_str = browser_ui_get_session_str(container, container_name)
                self._print_container_info(container, args, created=not container_existed, browser_ui_session=session_str, update_available=get_update(container))
            verbose_info(f"Connecting to container '{container_name}'...")
            self.manager.exec_in_container(container, command)
        return 0

    def _check_image_update(self, container) -> Optional[bool]:
        """Lance le check de mise à jour dans un thread avec timeout de 5s."""
        import concurrent.futures
        try:
            image_tag = container.image.tags[0] if container.image.tags else None
            if not image_tag:
                return None
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(self.manager.check_image_update, image_tag)
                return future.result(timeout=5)
        except Exception:
            return None

    def _print_container_info(self, container, args, created: bool = False, browser_ui_session: Optional[str] = None, update_available: Optional[bool] = None) -> None:
        try:
            from rich.console import Console
            from rich.panel import Panel
            from rich.table import Table
        except ImportError:
            return
        name = container.name
        image_tag = container.image.tags[0] if container.image.tags else container.attrs.get("Config", {}).get("Image", "?")
        short_image = self.manager.short_image_name(image_tag)
        try:
            is_current = self.manager.is_container_image_current(container)
        except Exception:
            is_current = None
        try:
            image_version = self.manager.get_version_label(container, is_current)
        except Exception:
            image_version = None
        if image_version:
            short_image = f"{short_image} ({image_version})"
        cid = container.short_id
        attrs = container.attrs
        host_config = attrs.get("HostConfig") or {}
        network_mode = host_config.get("NetworkMode") or "host"
        privileged = host_config.get("Privileged") or False
        mounts = attrs.get("Mounts") or []
        env_list = attrs.get("Config", {}).get("Env") or []
        env = {}
        for kv in env_list:
            if "=" in kv:
                k, v = kv.split("=", 1)
                env[k] = v
        workspace_mount = None
        my_resources_mount = None
        for m in mounts:
            if m.get("Destination") == "/workspace":
                workspace_mount = m.get("Source")
            if m.get("Destination") == "/opt/my-resources":
                my_resources_mount = m.get("Source")
        if network_mode == "host":
            network_display = "[yellow]host[/] (shares host network)"
        elif network_mode in ("bridge", "docker"):
            network_display = "[cyan]bridge[/]"
        elif network_mode in ("none", "disabled"):
            network_display = "[magenta]none[/]"
        else:
            network_display = network_mode
        priv_display = "[red]Yes[/]" if privileged else "[green]No[/]"
        if workspace_mount:
            workspace_display = f"[green]{workspace_mount}[/] → [cyan]/workspace[/]"
        else:
            workspace_display = "[cyan]/workspace[/] (default, no host mount)"
        if my_resources_mount:
            my_resources_display = f"[green]Enabled[/] ({my_resources_mount} → /opt/my-resources)"
        else:
            my_resources_display = "[red]Disabled[/]"
        vpn_flag = env.get("NIHIL_VPN") in ("1", "managed")
        requested_session_vpn = bool(getattr(args, "vpn", None)) and not created
        has_tun = False
        try:
            has_tun = self.manager.container_has_tun(container)
        except Exception:
            has_tun = False
        if vpn_flag:
            vpn_display = f"[green]Enabled[/] ({'WireGuard' if env.get('NIHIL_VPN_TYPE') == 'wireguard' else 'OpenVPN'})"
        elif requested_session_vpn and has_tun:
            vpn_display = "[yellow]Session only[/] (config copied inside)"
        else:
            vpn_display = "[red]Disabled[/]"
        has_x11_mount = any(m.get("Destination") == "/tmp/.X11-unix" for m in mounts)
        display_env = env.get("DISPLAY")
        x_mode = env.get("NIHIL_X_MODE", "unknown")
        if has_x11_mount and display_env:
            if x_mode == "xwayland":
                x11_display = f"[green]Enabled[/] (XWayland, DISPLAY={display_env})"
            elif x_mode == "x11":
                x11_display = f"[green]Enabled[/] (X11, DISPLAY={display_env})"
            else:
                x11_display = f"[green]Enabled[/] (DISPLAY={display_env})"
        else:
            x11_display = "[red]Disabled[/]"
        wayland_display_name = env.get("WAYLAND_DISPLAY")
        xdg_runtime_dir = env.get("XDG_RUNTIME_DIR")
        has_wayland_mount = bool(
            wayland_display_name and xdg_runtime_dir and any(
                m.get("Destination") == f"{xdg_runtime_dir}/{wayland_display_name}"
                for m in mounts
            )
        )
        if has_wayland_mount:
            wayland_display = f"[green]Enabled[/] ({wayland_display_name})"
        else:
            wayland_display = "[red]Disabled[/]"
        browser_ui_flag = env.get("NIHIL_BROWSER_UI") == "1"
        browser_ui_port = env.get("NIHIL_BROWSER_UI_PORT") or "6901"
        if browser_ui_flag:
            browser_ui_display = f"[green]Enabled[/] (http://127.0.0.1:{browser_ui_port})"
        else:
            browser_ui_display = "[red]Disabled[/]"
        # Env vars nihil sets internally (VPN, X11/Wayland, browser UI...): not what --env is about.
        internal_env_keys = {
            "NIHIL_VPN", "NIHIL_VPN_TYPE", "DISPLAY", "NIHIL_X_MODE", "XAUTHORITY",
            "_JAVA_AWT_WM_NONREPARENTING", "QT_X11_NO_MITSHM",
            "XDG_RUNTIME_DIR", "WAYLAND_DISPLAY", "NIHIL_WAYLAND",
            "NIHIL_BROWSER_UI", "NIHIL_BROWSER_UI_PORT",
            "NIHIL_BROWSER_UI_VNC_PORT", "NIHIL_BROWSER_UI_PASSWORD",
        }
        try:
            image_env_list = container.image.attrs.get("Config", {}).get("Env") or []
        except Exception:
            image_env_list = []
        image_env_keys = {kv.split("=", 1)[0] for kv in image_env_list if "=" in kv}
        custom_env = {
            k: v for k, v in env.items()
            if k not in internal_env_keys and k not in image_env_keys
        }
        table = Table(show_header=False, box=None, padding=(0, 2))
        table.add_column(style="bold cyan")
        table.add_column(style="white")
        table.add_row("Name", name)
        table.add_row("Image", short_image)
        table.add_row("Container ID", cid)
        table.add_row("Network", network_display)
        table.add_row("Privileged", priv_display)
        table.add_row("Workspace", workspace_display)
        table.add_row("My resources", my_resources_display)
        table.add_row("VPN", vpn_display)
        table.add_row("X11", x11_display)
        table.add_row("Wayland", wayland_display)
        table.add_row("Browser UI", browser_ui_display)
        for i, (k, v) in enumerate(sorted(custom_env.items())):
            # The recap is often on screen or recorded: never print what looks like a secret.
            shown = "***" if SECRET_ENV_KEY.search(k) else v
            table.add_row("Env" if i == 0 else "", f"{k}={shown}")
        if browser_ui_flag:
            if browser_ui_session:
                table.add_row("Session (browser)", f"[green]{browser_ui_session}[/]")
            else:
                table.add_row("Session (browser)", "[dim]root, password in /opt/nihil/.session_password[/]")
        if update_available is True:
            table.add_row("Image update", "[yellow]Update available[/] → run [bold cyan]nihil update[/]")
        elif update_available is False:
            table.add_row("Image update", "[green]Up to date[/]")
        title = "New container" if created else "Container"
        self.formatter.print_docs_hint()
        Console().print(Panel(table, title=f"[bold]{title}[/]", border_style="blue", padding=(0, 1)))

    def _cmd_stop(self, args) -> int:
        errors = 0
        for container_name in args.names:
            container = self.manager.get_container(container_name)
            if not container:
                print(self.formatter.error(f"Container '{container_name}' doesn't exist."), file=sys.stderr)
                errors += 1
                continue
            if container.status != "running":
                print(self.formatter.warning(f"Container '{container_name}' is not running."))
                continue
            print(self.formatter.info(f"Stopping container '{container_name}'..."))
            self.manager.stop_container(container)
            print(self.formatter.success(f"Container '{container_name}' stopped successfully."))
        return 1 if errors > 0 else 0

    def _cmd_restart(self, args) -> int:
        errors = 0
        for container_name in args.names:
            try:
                container = self.manager.get_container(container_name)
                if not container:
                    print(self.formatter.error(f"Container '{container_name}' doesn't exist."), file=sys.stderr)
                    errors += 1
                    continue
                with self._loading(f"Restarting container '{container_name}'..."):
                    resolution = getattr(args, "browser_ui_resolution", None)
                    env = dict(
                        kv.split("=", 1) for kv in container.attrs.get("Config", {}).get("Env", []) if "=" in kv
                    )
                    if resolution and env.get("NIHIL_BROWSER_UI") == "1":
                        snapshot = self.manager.snapshot_container_config(container)
                        snapshot["environment"]["NIHIL_BROWSER_UI_RESOLUTION"] = resolution
                        preserve = ["/root/.bash_history", "/root/.zsh_history", "/root/.nihil-history", "/root/.nihil-db", "/root/.nxc", "/root/.netexec", "/root/.cme", "/root/.hashcat/hashcat.potfile", "/root/.john/john.pot"]
                        saved_files = self.manager.extract_container_data(container, preserve)
                        was_running = container.status == "running"
                        if was_running:
                            self.manager.stop_container(container)
                        self.manager.remove_container(container, force=True)
                        container = self.manager.recreate_container(snapshot)
                        if was_running or saved_files:
                            self.manager.start_container(container)
                        if saved_files:
                            self.manager.restore_container_data(container, saved_files)
                        if not was_running and saved_files:
                            self.manager.stop_container(container)
                    else:
                        if resolution and env.get("NIHIL_BROWSER_UI") != "1":
                            raise ValueError(f"Browser UI is not enabled for container '{container_name}'")
                        if container.status == "running":
                            self.manager.stop_container(container)
                        self.manager.start_container(container)
                env_list = container.attrs.get("Config", {}).get("Env") or []
                if any(e == "NIHIL_BROWSER_UI=1" for e in env_list):
                    port = 6901
                    for entry in env_list:
                        if entry.startswith("NIHIL_BROWSER_UI_PORT="):
                            try:
                                port = int(entry.split("=", 1)[1])
                            except ValueError:
                                pass
                            break
                    print(self.formatter.info("Waiting for Browser UI..."))
                    deadline = time.monotonic() + 180
                    ready = browser_ui_is_page_ready(port)
                    while time.monotonic() < deadline and not ready:
                        time.sleep(2)
                        ready = browser_ui_is_page_ready(port)
                    if ready:
                        print(self.formatter.success("Browser UI ready."))
                    else:
                        print(self.formatter.warning("Browser UI is still starting; open the link again when ready."))
                self._ensure_vpn(container)
            except (NihilError, APIError, ValueError) as exc:
                print(self.formatter.error(f"Could not restart container '{container_name}': {exc}"), file=sys.stderr)
                errors += 1
                continue
            print(self.formatter.success(f"Container '{container_name}' restarted successfully."))
        if not args.no_shell and not errors and len(args.names) == 1:
            self.manager.exec_in_container(container, self._start_shell_command(args))
        return 1 if errors > 0 else 0

    def _cmd_remove(self, args) -> int:
        if getattr(args, "workspaces", False):
            return self._remove_orphan_workspaces(args)
        if getattr(args, "items", None) is not None:
            print(self.formatter.error("--items and --empty only work with --workspaces."), file=sys.stderr)
            return 1
        container_names = args.names
        if not container_names:
            from rich.prompt import Confirm
            from nihil.features.container_selector import select_containers
            nihil_containers = self.manager.list_containers(all=True)
            if not nihil_containers:
                print("No nihil containers found.")
                return 0
            rows = [[self.formatter.rich_cell(cell) for cell in row] for row in self._container_table_rows(nihil_containers)]
            try:
                selected_containers = select_containers(["NAME", "STATUS", "IMAGE", "UPDATE", "CONFIG", "SOURCE"], rows, "Choose containers to remove")
                if not selected_containers:
                    print("No container selected.")
                    return 0
                # One Enter can now remove many containers: ask once, unless --force.
                if not args.force and not Confirm.ask(f"[?] Remove {', '.join(selected_containers)}?", default=False):
                    print("Aborted.")
                    return 0
            except (KeyboardInterrupt, EOFError):
                print("\nAborted.")
                return 0
            container_names = selected_containers
        wipe = getattr(args, "wipe", False)
        errors = 0
        for container_name in container_names:
            container = self.manager.get_container(container_name)
            if not container:
                print(self.formatter.error(f"Container '{container_name}' doesn't exist."), file=sys.stderr)
                errors += 1
                continue
            workspace_path = self.manager.get_container_workspace_path(container)
            if container.status == "running":
                print(self.formatter.info(f"Stopping container '{container_name}'..."))
                # Removed right after: no point waiting long for a clean shutdown.
                self.manager.stop_container(container, timeout=2)
            print(self.formatter.info(f"Removing container '{container_name}'..."))
            self.manager.remove_container(container, force=args.force)
            browser_ui_clear_password(container_name)
            print(self.formatter.success(f"Container '{container_name}' removed successfully."))
            if wipe:
                self._wipe_workspace(container_name, workspace_path, skip_confirm=args.force)
            elif workspace_path and self._is_nihil_workspace(Path(workspace_path), container_name):
                try:
                    Path(workspace_path).rmdir()  # only succeeds on an empty directory: nothing to keep
                    print(self.formatter.info(f"Empty workspace removed: {workspace_path}"))
                except OSError:
                    pass  # it holds files (or is already gone): kept, that is what --wipe is for
        return 1 if errors > 0 else 0

    def _orphan_workspaces(self) -> Dict[str, Path]:
        """Directories in ~/.nihil/workspaces that no container uses: none carries that name and
        none mounts it as /workspace. Symlinks are skipped (the wipe guard refuses them anyway)."""
        root = NIHIL_HOME / "workspaces"
        if not root.is_dir():
            return {}
        names, mounts = self.manager.get_workspace_refs()
        mounted = set()
        for mount in mounts:
            try:
                mounted.add(Path(mount).resolve())
            except (OSError, RuntimeError):
                pass
        return {
            p.name: p for p in sorted(root.iterdir())
            if p.is_dir() and not p.is_symlink() and p.name not in names and p.resolve() not in mounted
        }

    @staticmethod
    def _workspace_items(path: Path) -> str:
        """Number of entries at the top of a workspace, "?" when it cannot be read."""
        try:
            return str(sum(1 for _ in path.iterdir()))
        except OSError:
            return "?"

    def _remove_orphan_workspaces(self, args) -> int:
        """nihil remove --workspaces: delete workspaces left behind by containers removed without --wipe."""
        if getattr(args, "wipe", False):
            print(self.formatter.error("--workspaces cannot be combined with --wipe."), file=sys.stderr)
            return 1
        with self._loading("Searching orphaned workspaces..."):
            orphans = self._orphan_workspaces()
        if not orphans:
            print(self.formatter.info(f"No orphaned workspace in {NIHIL_HOME / 'workspaces'}."))
            return 0
        names = list(dict.fromkeys(args.names))
        items = getattr(args, "items", None)  # --items 1,2 -> [1, 2], --empty -> [0]
        if items is not None:
            if names:
                print(self.formatter.error("--items and --empty cannot be combined with workspace names."), file=sys.stderr)
                return 1
            wanted = {str(count) for count in items}
            names = [name for name, path in orphans.items() if self._workspace_items(path) in wanted]
            if not names:
                print(self.formatter.info(f"No orphaned workspace with exactly {' or '.join(sorted(wanted, key=int))} item(s)."))
                return 0
        try:
            if names:
                refused = [name for name in names if name not in orphans]
                if refused:
                    print(self.formatter.error(
                        f"Not an orphaned workspace (still used by a container, or missing): {', '.join(refused)}"
                    ), file=sys.stderr)
                    return 1
            else:
                from nihil.features.container_selector import select_containers

                def row(path: Path) -> List[str]:
                    return [path.name, self._workspace_items(path), time.strftime("%Y-%m-%d", time.localtime(path.stat().st_mtime))]

                rows = [row(p) for p in orphans.values()]
                names = select_containers(["WORKSPACE", "ITEMS", "MODIFIED"], rows, "Choose orphaned workspaces to delete",
                                          count_column=1)
                if not names:
                    print("No workspace selected.")
                    return 0
            if not args.force:
                from rich.prompt import Confirm
                what = "empty workspace(s)" if items == [0] else "workspace(s) and everything in them"
                if not Confirm.ask(f"[?] Permanently delete {len(names)} {what}: {', '.join(names)}?", default=False):
                    print("Aborted.")
                    return 0
        except (KeyboardInterrupt, EOFError):
            print("\nAborted.")
            return 0
        errors = 0
        for name in names:
            self._wipe_workspace(name, str(orphans[name]), skip_confirm=True)
            errors += orphans[name].exists()
        return 1 if errors else 0

    @staticmethod
    def _is_nihil_workspace(path: Path, container_name: str) -> bool:
        """True only for the workspace nihil created itself: ~/.nihil/workspaces/<container>.
        Workspaces mounted with --workspace or --workspace-here belong to the user and are
        never deleted. Symlinks are resolved, so a link out of ~/.nihil is refused too.
        This guard is never bypassed, even with --force."""
        try:
            resolved = path.expanduser().resolve()
            expected = (NIHIL_HOME / "workspaces").resolve() / container_name
        except (OSError, RuntimeError):
            return False  # cannot resolve: refuse rather than risk it
        return resolved == expected

    def _wipe_workspace(self, container_name: str, workspace_path: Optional[str], skip_confirm: bool) -> None:
        """Permanently delete a container's /workspace directory on the host, once it has been removed."""
        import shutil

        if not workspace_path:
            print(self.formatter.info(f"No /workspace mount found for '{container_name}'; nothing to wipe."))
            return
        path = Path(workspace_path)
        if not self._is_nihil_workspace(path, container_name):
            print(self.formatter.error(
                f"Refusing to wipe '{path}': --wipe only deletes workspaces nihil created in "
                f"{NIHIL_HOME / 'workspaces'}. This one was mounted with --workspace or "
                "--workspace-here; delete it manually if you really mean to."
            ), file=sys.stderr)
            return
        if not path.exists():
            print(self.formatter.info(f"Workspace already gone: {path}"))
            return
        if not skip_confirm:
            try:
                from rich.prompt import Confirm
                if not Confirm.ask(f"Permanently delete workspace '{path}' and everything in it?", default=False):
                    print(self.formatter.info(f"Workspace kept: {path}"))
                    return
            except ImportError:
                pass
        try:
            with self._loading(f"Deleting workspace '{path.name}'..."):
                try:
                    shutil.rmtree(path)
                except PermissionError:
                    # Files written from inside the container belong to root: Docker created them, let it delete them.
                    self.manager.empty_directory_as_root(str(path.resolve()))
                    shutil.rmtree(path)
            print(self.formatter.success(f"Workspace wiped: {path}"))
        except (PermissionError, DockerException, RuntimeError) as e:
            print(self.formatter.warning(
                f"Could not wipe workspace '{path}': some files are owned by root from inside the container "
                f"and the cleanup through Docker failed ({e}). Try: sudo rm -rf {shlex.quote(str(path))}"
            ))
        except OSError as e:
            print(self.formatter.warning(f"Could not wipe workspace '{path}': {e}"))

    def _cmd_exec(self, args) -> int:
        container_name = args.name
        container = self.manager.get_container(container_name)
        if not container:
            print(self.formatter.error(f"Container '{container_name}' doesn't exist."), file=sys.stderr)
            return 1
        if container.status != "running":
            print(self.formatter.error(f"Container '{container_name}' is not running."), file=sys.stderr)
            return 1
        environment = self._parse_env_args(getattr(args, "env", None))
        if environment is None:
            return 1
        command = args.exec_command or self._start_shell_command(args)
        self.manager.exec_in_container(container, command, environment=environment)
        return 0

    def _cmd_update(self, args) -> int:
        image_arg = getattr(args, "image", None)

        if image_arg:
            variants_to_update = [image_arg]
        else:
            installed = self.manager.list_images()
            if not installed:
                print(self.formatter.warning("No nihil images installed locally. Use 'nihil install' first."))
                return 0
            variants_to_update = []
            for img in installed:
                for tag in img.tags:
                    variant = self.manager._variant_for_image_tag(tag)
                    if variant in self.manager.AVAILABLE_IMAGES and self.manager.image_source(tag) in {"upstream", "personal"}:
                        variants_to_update.append(variant)
                        break
            variants_to_update = list(dict.fromkeys(variants_to_update))
            if not variants_to_update:
                print(self.formatter.warning("No updatable nihil images found."))
                return 0

        errors = 0
        containers_to_upgrade: List[str] = []

        for variant in variants_to_update:
            image_tag = self.manager.AVAILABLE_IMAGES.get(variant)
            if not image_tag:
                print(self.formatter.error(f"Unknown image variant: {variant}"))
                errors += 1
                continue

            # Identifier les containers utilisant actuellement cette image (avant pull)
            old_id = None
            old_display_version = None
            affected_containers: List[str] = []
            try:
                old_img = self.manager.client.images.get(image_tag)
                old_id = old_img.short_id
                old_display_version = self.manager.get_image_display_version(old_img)
                # Containers utilisant cette image (running ou stopped)
                all_containers = self.manager.client.containers.list(all=True)
                for c in all_containers:
                    if c.image.id == old_img.id and any("nihil" in (t or "") for t in (c.image.tags or [c.attrs.get("Config", {}).get("Image", "")])):
                        affected_containers.append(c.name)
            except Exception:
                pass

            print(self.formatter.info(f"Updating '{variant}' ({image_tag})..."))
            try:
                snapshot_tag = self.manager._pull_with_progress(image_tag)
                new_img = self.manager.client.images.get(image_tag)
                new_id = new_img.short_id
                new_version = self.manager.get_image_version(new_img)
                new_display_version = self.manager.get_image_display_version(new_img)
                if old_id and old_id == new_id:
                    label = new_display_version if new_display_version else "current"
                    print(self.formatter.info(f"'{variant}' is already up to date ({label})."))
                else:
                    transition = ""
                    if old_display_version and new_display_version:
                        transition = f" ({old_display_version} -> {new_display_version})"
                    elif new_display_version:
                        transition = f" (now {new_display_version})"
                    print(self.formatter.success(f"'{variant}' updated successfully{transition}."))
                    if snapshot_tag:
                        print(self.formatter.info(
                            f"Previous image preserved as '{snapshot_tag}'."
                        ))
                    if affected_containers:
                        containers_to_upgrade.extend(affected_containers)
            except Exception as e:
                print(self.formatter.error(f"Failed to update '{variant}': {e}"))
                errors += 1

        # Avertir l'utilisateur si des containers tournent encore sur l'ancienne image
        if containers_to_upgrade:
            print()
            print(self.formatter.warning(
                f"The following container(s) still run on the previous image: "
                f"{', '.join(containers_to_upgrade)}"
            ))
            print(self.formatter.warning(
                "Run 'nihil upgrade' to recreate them with the new image:"
            ))
            print(f"    nihil upgrade {' '.join(containers_to_upgrade)}")

        return 1 if errors > 0 else 0


    def _cmd_upgrade(self, args) -> int:
        """Met à jour l'image d'un ou plusieurs containers et les recrée à l'identique."""
        container_names: List[str] = getattr(args, "names", []) or []
        upgrade_all = getattr(args, "all", False)
        upgrade_stopped = getattr(args, "stopped", False)
        start_after_upgrade = getattr(args, "start", False)

        if (upgrade_all or upgrade_stopped) and container_names:
            print(self.formatter.error("Use either explicit container names, --all, or --stopped."))
            return 1

        if upgrade_all or upgrade_stopped:
            nihil_containers = self.manager.list_containers(all=True)
            if upgrade_stopped:
                nihil_containers = [c for c in nihil_containers if c.status in {"exited", "created"}]
            if not nihil_containers:
                print(self.formatter.warning("No stopped nihil containers found." if upgrade_stopped else "No nihil containers found."))
                return 0
            container_names = [c.name for c in nihil_containers]

        # Si aucun nom fourni → sélection interactive parmi les containers nihil
        if not container_names:
            from nihil.features.container_selector import select_containers
            nihil_containers = self.manager.list_containers(all=True)
            if not nihil_containers:
                print(self.formatter.warning("No nihil containers found."))
                return 0
            rows = [[self.formatter.rich_cell(cell) for cell in row] for row in self._container_table_rows(nihil_containers)]
            try:
                selected = select_containers(["NAME", "STATUS", "IMAGE", "UPDATE", "CONFIG", "SOURCE"], rows, "Choose containers to upgrade")
            except (KeyboardInterrupt, EOFError):
                selected = None
            if not selected:
                print("No container selected.")
                return 0
            container_names = selected

        if start_after_upgrade and len(container_names) != 1:
            print(self.formatter.error("--start can only be used when upgrading exactly one container."))
            return 1

        container_to_enter = None

        do_pull = getattr(args, "pull", False)
        force_upgrade = getattr(args, "force", False)
        requested_img = getattr(args, "image", None)
        network_map = {"host": "host", "disabled": "none", "docker": "bridge", "nat": "bridge"}
        requested_network = getattr(args, "network", None)
        requested_workspace = getattr(args, "workspace", None)
        if requested_workspace is None and getattr(args, "workspace_here", False):
            requested_workspace = os.getcwd()
        if requested_workspace is not None:
            requested_workspace = str(Path(requested_workspace).expanduser().resolve())
        requested_env = self._parse_env_args(getattr(args, "env", None))
        if requested_env is None:
            return 1

        errors = 0
        pulled_images: set[str] = set()
        for container_name in container_names:

            # 1. Récupérer le container
            container = self.manager.get_container(container_name)
            if not container:
                print(self.formatter.error(f"Container '{container_name}' not found."))
                errors += 1
                continue

            # 2. Snapshot de la config + déterminer l'image cible
            snapshot = self.manager.snapshot_container_config(container)
            current_image_tag = snapshot["image"]
            config_changes: List[str] = []
            if getattr(args, "systemd", False) and not snapshot.get("systemd"):
                snapshot["systemd"] = True
                config_changes.append("systemd: enabled")

            browser_ui_enabled = snapshot.get("environment", {}).get("NIHIL_BROWSER_UI") == "1"
            enable_x11, enable_wayland, _ = self._resolve_display_forwarding(
                self.config.x11_by_default,
                self.config.wayland_by_default,
                browser_ui_enabled,
            )
            if self.manager.refresh_display_forwarding(
                snapshot,
                enable_x11=enable_x11,
                enable_wayland=enable_wayland,
            ):
                enabled_displays = ", ".join(
                    name for name, enabled in (("X11", enable_x11), ("Wayland", enable_wayland)) if enabled
                ) or "disabled"
                config_changes.append(f"display forwarding: {enabled_displays}")

            if getattr(args, "privileged", False) and not snapshot.get("privileged", False):
                snapshot["privileged"] = True
                config_changes.append("privileged: enabled")
            elif getattr(args, "standard", False) and snapshot.get("privileged", False):
                snapshot["privileged"] = False
                config_changes.append("privileged: disabled")

            if requested_network:
                new_network_mode = network_map.get(requested_network, requested_network)
                if snapshot.get("network_mode") != new_network_mode:
                    snapshot["network_mode"] = new_network_mode
                    config_changes.append(f"network: {requested_network}")

            requested_hostname = getattr(args, "hostname", None)
            if requested_hostname and snapshot.get("hostname") != requested_hostname:
                snapshot["hostname"] = requested_hostname
                config_changes.append(f"hostname: {requested_hostname}")

            if requested_workspace is not None:
                old_workspace = None
                for src, mount in list(snapshot.get("volumes", {}).items()):
                    if mount.get("bind") == "/workspace":
                        old_workspace = src
                        snapshot["volumes"].pop(src, None)
                snapshot.setdefault("volumes", {})[requested_workspace] = {"bind": "/workspace", "mode": "rw"}
                if old_workspace != requested_workspace:
                    config_changes.append(f"workspace: {requested_workspace}")

            snapshot_env = snapshot.setdefault("environment", {})
            for key, value in requested_env.items():
                if snapshot_env.get(key) != value:
                    snapshot_env[key] = value
                    config_changes.append(f"env: {key}")

            # Récupérer l'ID de l'image actuellement utilisée par le container (peut être dangling)
            try:
                old_id = container.image.id
                old_short = container.image.short_id
            except Exception:
                old_id, old_short = None, None

            # Déduire le variant (depuis label ou tag) pour cibler le :latest correspondant
            current_labels = self.manager.get_image_labels(container.image) if old_id else {}
            current_version = self.manager.get_image_version(container.image) if old_id else None
            current_display_version = self.manager.get_image_display_version(container.image) if old_id else None
            variant = self.manager._variant_for_image_tag(current_image_tag, current_labels)

            if requested_img:
                target_image = self.manager.AVAILABLE_IMAGES.get(requested_img, current_image_tag)
            elif variant and variant in self.manager.AVAILABLE_IMAGES:
                target_image = self.manager.AVAILABLE_IMAGES[variant]
            else:
                target_image = current_image_tag

            snapshot["image"] = target_image

            current_label = self.manager.short_image_name(current_image_tag)
            if current_display_version:
                current_label = f"{current_label} ({current_display_version})"
            # 3. Pull la nouvelle image (uniquement si --pull)
            if do_pull and target_image not in pulled_images:
                print(self.formatter.info(f"Pulling '{target_image}'..."))
                try:
                    self.manager._pull_with_progress(target_image)
                    pulled_images.add(target_image)
                except Exception as e:
                    print(self.formatter.error(f"Failed to pull image '{target_image}': {e}"))
                    errors += 1
                    continue
            else:
                # Vérifier que l'image cible est bien présente localement
                try:
                    self.manager.client.images.get(target_image)
                except Exception:
                    print(self.formatter.error(
                        f"Image '{target_image}' for '{container_name}' not found locally. "
                        f"Run 'nihil update' or 'nihil upgrade --pull' first."
                    ))
                    errors += 1
                    continue

            if snapshot.get("systemd"):
                try:
                    self.manager.validate_systemd_support(target_image)
                except Exception as e:
                    print(self.formatter.error(str(e)))
                    errors += 1
                    continue

            new_id = None
            new_short = None
            new_version = None
            new_display_version = None
            try:
                new_img = self.manager.client.images.get(target_image)
                new_id = new_img.id
                new_short = new_img.short_id
                new_version = self.manager.get_image_version(new_img)
                new_display_version = self.manager.get_image_display_version(new_img)
            except Exception:
                pass

            if old_id and new_id and old_id == new_id and not force_upgrade and not config_changes:
                if start_after_upgrade:
                    container_to_enter = container
                continue

            print()
            print(self.formatter.section_header(f"UPGRADING '{container_name}'", "⬆️  "))
            print(self.formatter.info(f"Container image: {current_label} ({current_image_tag})"))
            if target_image != current_image_tag:
                print(self.formatter.info(f"Targeting image: {target_image}"))
            for change in config_changes:
                print(self.formatter.info(f"Changing {change}"))

            print(self.formatter.info("Backing up container specific files..."))
            paths_to_preserve = [
                # Shell/application history
                "/root/.bash_history",
                "/root/.zsh_history",
                "/root/.python_history",
                "/root/.nihil-history",
                # Tool databases and state
                "/root/.nihil-db",
                "/root/.idapro",
                "/root/.nxc",
                "/root/.netexec",
                "/root/.cme",
                "/root/.local/share/netexec",
                "/root/.config/netexec",
                "/root/.cache/netexec",
                "/usr/share/responder/Responder.db",
                "/usr/share/responder/Responder.conf",
                "/root/.hashcat/hashcat.potfile",
                "/root/.john/john.pot",
                # Container-specific system config
                "/etc/hosts",
                "/etc/resolv.conf",
                "/etc/proxychains.conf",
                "/etc/proxychains4.conf"
            ]
            saved_files = self.manager.extract_container_data(container, paths_to_preserve)

            # 4. Stopper + supprimer l'ancien container
            was_running = container.status == "running"
            if was_running:
                print(self.formatter.info(f"Stopping container '{container_name}'..."))
                self.manager.stop_container(container)
            print(self.formatter.info(f"Removing old container '{container_name}'..."))
            self.manager.remove_container(container, force=True)

            # 5. Recréer le container en conservant son état initial
            print(self.formatter.info(f"Recreating container '{container_name}'..."))
            try:
                new_container = self.manager.recreate_container(snapshot)
                keep_running = was_running or start_after_upgrade
                if keep_running or saved_files:
                    self.manager.start_container(new_container)

                try:
                    if saved_files:
                        print(self.formatter.info("Restoring container specific files..."))
                        self.manager.restore_container_data(new_container, saved_files)
                    if keep_running:
                        self._ensure_vpn(new_container)
                finally:
                    # Restoration uses exec, so stopped containers must run temporarily.
                    if saved_files and not keep_running:
                        self.manager.stop_container(new_container)


                old_label = f"{old_short or '?'}"
                if current_display_version:
                    old_label = f"{old_label} {current_display_version}"
                new_label = f"{new_short or '?'}"
                if new_display_version:
                    new_label = f"{new_label} {new_display_version}"
                print(self.formatter.success(
                    f"Container '{container_name}' upgraded successfully "
                    f"({'running' if keep_running else 'stopped'}) "
                    f"({old_label} → {new_label})."
                ))
                if start_after_upgrade:
                    container_to_enter = new_container
            except Exception as e:
                print(self.formatter.error(f"Failed to recreate container '{container_name}': {e}"))
                errors += 1

        if start_after_upgrade and container_to_enter is not None and errors == 0:
            if container_to_enter.status != "running":
                self.manager.start_container(container_to_enter)
            command = self._start_shell_command(args)
            self.manager.exec_in_container(container_to_enter, command)

        return 1 if errors > 0 else 0

    def _cmd_install(self, args) -> int:
        variants = list(dict.fromkeys(args.images))
        if not variants:
            from rich.prompt import IntPrompt
            from rich.console import Console
            console = Console()
            print(self.formatter.info("Select an image to install/update:"))
            available = list(self.manager.AVAILABLE_IMAGES.keys())
            rows = []
            for i, variant in enumerate(available):
                rows.append([str(i+1), variant, self.manager.AVAILABLE_IMAGES[variant]])
            self.formatter.print_table(["#", "VARIANT", "IMAGE TAG"], rows)
            try:
                choice = IntPrompt.ask("Select number", choices=[str(k) for k in range(1, len(available) + 1)], default=1)
                variants = [available[choice - 1]]
            except (KeyboardInterrupt, EOFError):
                print("\nAborted.")
                return 0
        unknown = [variant for variant in variants if variant not in self.manager.AVAILABLE_IMAGES]
        if unknown:  # before any download
            print(self.formatter.error(f"Unknown image variant: {', '.join(unknown)}"))
            return 1
        if (self.config.image_source_active == "upstream"
                and self.config.image_channel == "main"
                and self.config.prompt_for_dev and sys.stdin.isatty()):
            from rich.prompt import Prompt
            try:
                choice = Prompt.ask(
                    "Switch from stable images (main) to development images (dev) "
                    "for this installation and future image commands? (never: don't ask again)",
                    choices=["y", "n", "never"], default="n",
                )
            except (KeyboardInterrupt, EOFError):
                print("\nAborted.")
                return 0
            if choice == "y":
                self.config.set_image_channel("dev")
                self._configure_image_registry()
                print(self.formatter.success("Upstream image channel: dev (saved)."))
            elif choice == "never":
                self.config.disable_dev_prompt()
                print(self.formatter.info("Keeping main; the development channel will not be offered again."))
        failed = False
        for variant in variants:
            image_tag = self.manager.AVAILABLE_IMAGES[variant]
            print(self.formatter.info(f"Pulling image '{image_tag}'..."))
            try:
                self._login_personal_registry()
                self.manager._pull_with_progress(image_tag)
                print(self.formatter.success(f"Image '{image_tag}' installed/updated successfully."))
            except Exception as e:
                print(self.formatter.error(f"Failed to pull image '{image_tag}': {e}"))
                failed = True
        return int(failed)

    def _uninstall_unused_images(self, args) -> int:
        if args.names:
            print(self.formatter.error("--unused cannot be combined with image names."), file=sys.stderr)
            return 1
        with self._loading("Searching unused Nihil images..."):
            usage = self.manager.get_image_usage()
            if usage is None:
                print(self.formatter.error("Cannot verify image usage. No images removed."), file=sys.stderr)
                return 1
            images = [img for img in self.manager.list_images() if not usage.get(img.id)]
        if not images:
            print(self.formatter.info("No unused Nihil images found."))
            return 0
        rows = [[img.short_id, ", ".join(img.tags or []) or "-",
                 f"{img.attrs['Size'] / (1024**3):.2f} GB"] for img in images]
        self.formatter.print_table(["IMAGE ID", "TAGS", "SIZE"], rows)
        if not args.force:
            try:
                answer = input(self.formatter.info("Remove these unused images? [y/N] "))
            except (EOFError, KeyboardInterrupt):
                answer = "n"
            if answer.lower() not in {"y", "yes"}:
                print("Aborted.")
                return 0
        errors = 0
        for img in images:
            # Recheck after confirmation; never remove containers or force deletion.
            usage = self.manager.get_image_usage()
            if usage is None:
                print(self.formatter.error("Cannot verify image usage. Stopping removal."), file=sys.stderr)
                return 1
            if usage.get(img.id):
                print(self.formatter.warning(f"Skipping {img.short_id}: image is now used."))
                continue
            try:
                with self._loading(f"Removing unused image {img.short_id}..."):
                    self.manager.remove_unused_image(img.id)
                print(self.formatter.success(f"Removed unused image {img.short_id}."))
            except Exception as exc:
                print(self.formatter.error(str(exc)), file=sys.stderr)
                errors += 1
        return 1 if errors else 0

    def _cmd_uninstall(self, args) -> int:
        if getattr(args, "unused", False):
            return self._uninstall_unused_images(args)
        raw_images = args.names
        resolved_images = []
        if not raw_images:
            images_list = self.manager.list_images()
            if not images_list:
                print("No installed nihil images found.")
                return 0
            print(self.formatter.info("Select image(s) to uninstall:"))
            choices_map = []
            rows = []
            for i, img in enumerate(images_list):
                short = self._image_display_name(img)
                source = self._image_source_label(img)
                size = f"{img.attrs['Size'] / (1024**3):.2f} GB"
                image_ref = img.tags[0] if img.tags else img.id
                choices_map.append(image_ref)
                rows.append([str(i+1), short, source, size])
            self.formatter.print_table(["#", "IMAGE", "SOURCE", "SIZE"], rows)
            try:
                selection = input(self.formatter.info("Select image number(s) (e.g. 2-10,12-14): ")) or "1"
                resolved_images.extend(choices_map[i] for i in self._parse_image_selection(selection, len(images_list)))
            except ValueError as exc:
                print(self.formatter.error(str(exc)), file=sys.stderr)
                return 1
            except (KeyboardInterrupt, EOFError):
                print("\nAborted.")
                return 0
        else:
            has_numeric_selection = any(self._is_numbered_image_selection(item) for item in raw_images)
            images_list = self.manager.list_images() if has_numeric_selection else []
            if has_numeric_selection:
                rows = [[str(i + 1), self._image_display_name(img), self._image_source_label(img),
                         f"{img.attrs['Size'] / (1024**3):.2f} GB"] for i, img in enumerate(images_list)]
                self.formatter.print_table(["#", "IMAGE", "SOURCE", "SIZE"], rows)
            for item in raw_images:
                if self._is_numbered_image_selection(item):
                    if not images_list:
                        images_list = self.manager.list_images()
                    try:
                        resolved_images.extend(
                            images_list[i].tags[0] if images_list[i].tags else images_list[i].id
                            for i in self._parse_image_selection(item, len(images_list))
                        )
                    except ValueError as exc:
                        print(self.formatter.error(str(exc)), file=sys.stderr)
                        return 1
                    continue
                if item in self.manager.AVAILABLE_IMAGES:
                    resolved_images.append(self.manager.AVAILABLE_IMAGES[item])
                elif item in ["nihil-ad", "nihil-ad:latest"]:
                    resolved_images.append(self.manager.AVAILABLE_IMAGES.get("ad"))
                elif item in ["nihil", "nihil:latest"]:
                    resolved_images.append(self.manager.AVAILABLE_IMAGES.get("full"))
                else:
                    if not images_list:
                        images_list = self.manager.list_images()
                    matches = [img for img in images_list
                               if item in [self._image_display_name(img), *(self.manager.short_image_name(tag) for tag in img.tags or [])]]
                    if len(matches) > 1:
                        print(self.formatter.error(f"Image name is ambiguous: {item}"), file=sys.stderr)
                        return 1
                    resolved_images.append((matches[0].tags[0] if matches[0].tags else matches[0].id) if matches else item)
        images = list(dict.fromkeys(resolved_images))
        # Map each image ref to its local id so we can match containers robustly.
        image_ids = {}
        for image in images:
            try:
                image_ids[image] = self.manager.client.images.get(image).id
            except Exception:
                image_ids[image] = None
        target_ids = {i for i in image_ids.values() if i}
        # Detect containers using any of the target images. Each container is probed
        # in its own try/except so a single dangling-image container cannot abort the
        # whole scan (which would silently leave the image in use).
        containers_to_remove = []
        try:
            all_containers = self.manager.client.containers.list(all=True)
        except Exception:
            all_containers = []
        for c in all_containers:
            try:
                used_id = c.attrs.get("Image") or (c.image.id if c.image else None)
                config_image = c.attrs.get("Config", {}).get("Image", "")
                if used_id in target_ids or config_image in images:
                    containers_to_remove.append(c.name)
            except Exception:
                continue
        print(self.formatter.warning(f"Images to be removed: {', '.join(images)}"))
        if containers_to_remove:
            print(self.formatter.warning("The following containers are using these images:"))
            for container_name in containers_to_remove:
                print(f"  • {container_name}")
            print()
            if args.force:
                remove_containers = 'y'
                print(self.formatter.info("--force: removing these containers automatically."))
            else:
                try:
                    remove_containers = input(self.formatter.info("Do you want to remove these containers too? [y/N] "))
                except EOFError:
                    remove_containers = 'n'
            if remove_containers.lower() in ['y', 'yes']:
                print()
                for container_name in containers_to_remove:
                    try:
                        container = self.manager.get_container(container_name)
                        if container:
                            if container.status == "running":
                                with self._loading(f"Stopping container '{container_name}'..."):
                                    self.manager.stop_container(container)
                            with self._loading(f"Removing container '{container_name}'..."):
                                self.manager.remove_container(container, force=True)
                            print(self.formatter.success(f"Container '{container_name}' removed successfully."))
                    except Exception as e:
                        print(self.formatter.error(f"Failed to remove container '{container_name}': {e}"), file=sys.stderr)
                print()
            else:
                print(self.formatter.error("Cannot remove images while containers are using them. Aborting."))
                return 1
        if not args.force:
            try:
                confirm = input(self.formatter.info("Proceed with image removal? [y/N] "))
            except EOFError:
                confirm = 'n'
            if confirm.lower() not in ['y', 'yes']:
                print("Aborted.")
                return 0
        errors = 0
        for image in images:
            try:
                with self._loading(f"Removing image '{image}'..."):
                    self.manager.remove_image(image, force=args.force)
                print(self.formatter.success(f"Image '{image}' removed successfully."))
            except Exception as e:
                print(self.formatter.error(str(e)), file=sys.stderr)
                errors += 1
        return 1 if errors > 0 else 0

    def _cmd_tools(self, args) -> int:
        image_key = args.image or "full"
        if image_key == "active-directory":
            image_key = "ad"
        image_tag = self.manager.AVAILABLE_IMAGES.get(image_key)
        if not image_tag:
            print(self.formatter.error(f"Unknown image variant: {image_key}"), file=sys.stderr)
            return 1

        short_name = self.manager.short_image_name(image_tag)
        print(self.formatter.info(f"Reading tools manifest from {short_name} ({image_tag})..."))

        manifest = self.manager.get_tools_manifest(image_tag)
        if not manifest:
            print(self.formatter.error("Could not read tools.json from image. Is the image installed?"), file=sys.stderr)
            return 1

        category_filter = getattr(args, "category", None)
        total = 0

        for category, tools in manifest.items():
            if category_filter and category != category_filter:
                continue
            if not tools:
                continue

            print()
            print(self.formatter.section_header(category.upper().replace("_", " "), ""))
            rows = []
            for tool in tools:
                rows.append([tool["name"], tool.get("cmd") or "-", tool.get("description", "")])
                total += 1
            self.formatter.print_table(["TOOL", "COMMAND", "DESCRIPTION"], rows)

        print()
        print(self.formatter.info(f"{total} tools available in {short_name}"))
        return 0

    def _cmd_images(self) -> int:
        print(self.formatter.section_header("AVAILABLE IMAGE VARIANTS"))
        rows = []
        variant_descriptions = VARIANT_DESCRIPTIONS
        local_v = self.manager.list_local_variants()
        all_v = {**self.manager.AVAILABLE_IMAGES, **{k: v for k, v in local_v.items() if k not in self.manager.AVAILABLE_IMAGES}}
        registry_statuses = self._image_registry_statuses(
            [tag for tag in all_v.values() if not tag.startswith("nihil/")]
        )
        for variant, image_url in all_v.items():
            description = variant_descriptions.get(variant, "Local build")
            info = self.manager.get_image_info(image_url)
            size_str = f"{info['size_bytes'] / (1024**3):.2f} GB" if info else "-"
            version = self.manager.get_image_display_version(image_url) or "-"
            status = self._format_image_status(image_url, registry_statuses.get(image_url))
            rows.append([variant, self.manager.short_image_name(image_url), version, size_str, status, description])
        self.formatter.print_table(["VARIANT", "IMAGE", "VERSION", "SIZE", "STATUS", "DESCRIPTION"], rows)
        print()
        print(self.formatter.info("Usage: nihil start <name> --image <variant>"))
        return 0

    def _cmd_info(self, args) -> int:
        if getattr(args, "containers", False):
            return self._print_containers_list()
        container_name = getattr(args, "container", None)
        if container_name:
            self.manager = self.manager or NihilManager()
            container = self.manager.get_container(container_name)
            if not container:
                print(self.formatter.error(f"Container '{container_name}' doesn't exist."), file=sys.stderr)
                return 1
            session_str = browser_ui_get_session_str(container, container_name)
            self._print_container_info(container, args, created=False, browser_ui_session=session_str)
            return 0
        print(self.formatter.info(f"Nihil version {__version__}\n"))
        print(self.formatter.info(f"Active image source: {self.formatter.image_source(self.config.image_source_active)}"))
        variant_descriptions = VARIANT_DESCRIPTIONS
        print(self.formatter.section_header("AVAILABLE IMAGE VARIANTS"))
        rows = []
        all_variants = self.manager.AVAILABLE_IMAGES
        registry_statuses = self._image_registry_statuses(list(all_variants.values()))
        for variant, image_url in all_variants.items():
            description = variant_descriptions.get(variant, "Local build")
            info = self.manager.get_image_info(image_url)
            size_str = f"{info['size_bytes'] / (1024**3):.2f} GB" if info else "-"
            version = self.manager.get_image_display_version(image_url) or "-"
            status = self._format_image_status(image_url, registry_statuses.get(image_url))
            rows.append([variant, self.manager.short_image_name(image_url), version, size_str, status, description])
        self.formatter.print_table(["VARIANT", "IMAGE", "VERSION", "SIZE", "STATUS", "DESCRIPTION"], rows)
        print()
        print(self.formatter.info("Use 'nihil start <name> --image <variant>' to create a container with a specific image."))
        print()
        print(self.formatter.section_header("INSTALLED IMAGES"))
        images = self.manager.list_images()
        if images:
            image_usage = self.manager.get_image_usage()
            rows = []
            for img in images:
                tags = img.tags if img.tags else []
                short = self._image_display_name(img)
                version = self.manager.get_image_display_version(img) or "-"
                size = f"{img.attrs['Size'] / (1024**3):.2f} GB"
                users = image_usage.get(img.id, []) if image_usage is not None else []
                if image_usage is None:
                    usage = ("Unknown", self.formatter.YELLOW)
                elif users:
                    usage = ("Used", self.formatter.GREEN)
                else:
                    usage = ("Unused", self.formatter.YELLOW)
                rows.append([short, self.formatter.image_source(self._image_source_label(img)), version, size, usage])
            self.formatter.print_table(["IMAGE", "SOURCE", "VERSION", "SIZE", "USAGE"], rows, [40, 18, 30, 12, 9])
        else:
            print("  No nihil images installed locally.")
            print("  Use 'nihil start <name> --image <variant>' to pull and use an image.")
        return 0 if getattr(args, "images", False) else self._print_containers_list()

    def _print_containers_list(self) -> int:
        print(self.formatter.section_header("CONTAINERS", "🐳"))
        containers = self.manager.list_containers()
        if containers:
            rows = self._container_table_rows(containers)
            def get_text_length(cell):
                if isinstance(cell, tuple):
                    return len(str(cell[0]))
                return len(str(cell))
            name_width = max(len("NAME"), max(get_text_length(row[0]) for row in rows)) + 2
            status_width = max(len("STATUS"), max(get_text_length(row[1]) for row in rows)) + 2
            image_width = max(len("IMAGE"), max(get_text_length(row[2]) for row in rows)) + 2
            update_width = max(len("UPDATE"), max(get_text_length(row[3]) for row in rows)) + 2
            config_width = max(len("CONFIG"), max(get_text_length(row[4]) for row in rows)) + 2
            self.formatter.print_table(["NAME", "STATUS", "IMAGE", "UPDATE", "CONFIG", "SOURCE"], rows, [name_width, status_width, image_width, update_width, config_width, 18])
        else:
            print("  No nihil containers found.")
        return 0

    def _container_table_rows(self, containers) -> list:
        """Rows NAME, STATUS, IMAGE, UPDATE, CONFIG, SOURCE, shared by the containers table and nihil remove."""
        rows = []
        for c in containers:
            name = c.name
            status_raw = c.status
            if status_raw == "running":
                status = ("Running", self.formatter.GREEN)
            elif status_raw == "exited":
                status = ("Stopped", self.formatter.RED)
            else:
                status = (f"{status_raw}", self.formatter.YELLOW)
            image_raw = c.attrs.get("Config", {}).get("Image", "<none>")
            if "/" in image_raw:
                image = image_raw.split("/")[-1]
                if image.startswith("nihil-images"):
                    image = image.replace("nihil-images-", "", 1).replace("nihil-images", "full", 1)
            else:
                image = image_raw
            try:
                is_current = self.manager.is_container_image_current(c)
            except Exception:
                is_current = None
            try:
                container_version = self.manager.get_version_label(c, is_current)
            except Exception:
                container_version = None
            if container_version:
                image = f"{image} ({container_version})"
            if is_current is True:
                update_cell = ("Current", self.formatter.GREEN)
            elif is_current is False:
                update_cell = ("Outdated", self.formatter.YELLOW)
            else:
                update_cell = "Unknown"
            is_privileged = c.attrs['HostConfig']['Privileged']
            config = ("Privileged 💥", self.formatter.RED) if is_privileged else "Standard"
            rows.append([name, status, image, update_cell, config, self.formatter.image_source(self.manager.get_container_source(c))])
        return rows

    @staticmethod
    def _editor_command(path) -> list:
        """Build the editor argv, honouring an $EDITOR that carries flags (e.g. 'code --wait')."""
        import shutil as _shutil
        editor = os.environ.get("EDITOR") or _shutil.which("nano") or _shutil.which("vi") or "vi"
        return shlex.split(editor) + [str(path)]

    def _cmd_config(self, args) -> int:
        from nihil.config import CONFIG_FILE
        if getattr(args, "config_action", None) == "preset":
            return self._cmd_config_preset(args)
        if getattr(args, "edit", False):
            import subprocess
            subprocess.run(self._editor_command(CONFIG_FILE))
            return 0
        # Affichage de la config courante
        try:
            from rich.console import Console
            from rich.panel import Panel
            from rich.table import Table
            console = Console()
            cfg = self.config
            table = Table(show_header=False, box=None, padding=(0, 2))
            table.add_column(style="bold cyan")
            table.add_column(style="white")
            table.add_row("Config file", str(CONFIG_FILE))
            table.add_row("", "")
            table.add_row("[bold]network.default_network[/]", cfg.default_network)
            table.add_row("[bold]workspace.default_path[/]", str(cfg.default_workspace) if cfg.default_workspace else "[dim]none[/]")
            table.add_row("[bold]container_defaults.privileged[/]", "[green]yes[/]" if cfg.default_privileged else "[red]no[/]")
            table.add_row("[bold]container_defaults.systemd[/]", "[green]yes[/]" if cfg.default_systemd else "[red]no[/]")
            table.add_row("[bold]container_defaults.image[/]", cfg.default_image or "[dim]ask[/]")
            table.add_row("[bold]container_defaults.browser_ui[/]", "[green]yes[/]" if cfg.default_browser_ui else "[red]no[/]")
            table.add_row("[bold]container_defaults.browser_ui_resolution[/]", cfg.default_browser_ui_resolution)
            table.add_row("[bold]container_defaults.env[/]", ", ".join(cfg.default_env) or "[dim]none[/]")
            table.add_row("[bold]shell.default_shell[/]", cfg.default_shell)
            table.add_row("[bold]shell.logging.always_enable[/]", "[green]yes[/]" if cfg.logging_always_enable else "[red]no[/]")
            table.add_row("[bold]shell.logging.method[/]", cfg.logging_method)
            table.add_row("[bold]my_resources.enabled[/]", "[green]yes[/]" if cfg.my_resources_enabled else "[red]no[/]")
            table.add_row("[bold]my_resources.path[/]", str(cfg.my_resources_path))
            table.add_row("[bold]nihil_resources.enabled[/]", "[green]yes[/]" if cfg.nihil_resources_enabled else "[red]no[/]")
            table.add_row("[bold]nihil_resources.path[/]", str(cfg.nihil_resources_path))
            table.add_row("[bold]nihil_resources.auto_update[/]", "[green]yes[/]" if cfg.nihil_resources_auto_update else "[red]no[/]")
            table.add_row("[bold]display.x11_by_default[/]", "[green]yes[/]" if cfg.x11_by_default else "[red]no[/]")
            table.add_row("[bold]display.wayland_by_default[/]", "[green]yes[/]" if cfg.wayland_by_default else "[red]no[/]")
            table.add_row("[bold]updates.auto_check[/]", "[green]yes[/]" if cfg.auto_check_updates else "[red]no[/]")
            console.print(Panel(table, title="[bold]Nihil Configuration[/]", border_style="blue", padding=(0, 1)))
            print(self.formatter.info(f"Edit: nihil config --edit  or  $EDITOR {CONFIG_FILE}"))
        except ImportError:
            print(f"Config file: {CONFIG_FILE}")
        return 0

    def _cmd_config_preset(self, args) -> int:
        from nihil.features.config_presets import (
            create_preset, delete_preset, list_presets, save_preset, preset_path,
        )

        try:
            if args.preset_action == "create":
                from nihil.features.config_presets import edit_preset_config
                fields = (
                    "privileged", "systemd", "network", "image", "workspace", "workspace_here", "vpn", "env",
                    "disable_x11", "disable_wayland", "no_my_resources", "no_nihil_resources",
                    "browser_ui", "browser_ui_resolution", "browser_ui_port", "browser_ui_password",
                    "log", "tmux", "zellij", "no_shell",
                )
                options = {
                    field: getattr(args, field)
                    for field in fields
                    if getattr(args, field) is not None
                    and (field != "browser_ui_resolution" or args.browser_ui_resolution_explicit)
                }
                scripts = None
                if args.script:
                    if not sys.stdin.isatty():
                        print(self.formatter.error("Use --startup-script NAME when selecting scripts without a terminal."), file=sys.stderr)
                        return 1
                    from nihil.features.startup_scripts import select_startup_scripts
                    from nihil.features.config_presets import SETUP_DIR
                    scripts = select_startup_scripts()
                    if scripts is None:
                        print(self.formatter.info("Preset creation cancelled."))
                        return 1
                    options["scripts"] = [str(script.relative_to(SETUP_DIR)) for script in scripts]
                elif args.startup_script:
                    from nihil.features.config_presets import SETUP_DIR
                    from nihil.features.startup_scripts import resolve_startup_scripts
                    scripts = resolve_startup_scripts(args.startup_script)
                    options["scripts"] = [str(script.relative_to(SETUP_DIR)) for script in scripts]
                noninteractive_options = set(options) - {"scripts"}
                config_data = None
                if not noninteractive_options and not args.startup_script and sys.stdin.isatty():
                    edited = edit_preset_config()
                    if edited is None:
                        print(self.formatter.info("Preset creation cancelled."))
                        return 1
                    config_data, edited_options = edited
                    options.update(edited_options)
                path = create_preset(args.name, options=options, config_data=config_data)
                print(self.formatter.success(f"Created config preset '{args.name}'."))
            elif args.preset_action == "save":
                path = save_preset(args.name, overwrite=args.force)
                print(self.formatter.success(f"Saved config preset '{args.name}' to {path}."))
            elif args.preset_action == "edit":
                path = preset_path(args.name)
                import subprocess
                if subprocess.run(self._editor_command(path)).returncode:
                    print(self.formatter.error(f"Editor failed. Preset remains at {path}."), file=sys.stderr)
                    return 1
                NihilConfig.from_file(path)
                print(self.formatter.success(f"Updated config preset '{args.name}'."))
            elif args.preset_action == "list":
                presets = list_presets()
                print("\n".join(presets) if presets else self.formatter.info("No config presets saved yet."))
            elif args.preset_action == "delete":
                delete_preset(args.name)
                print(self.formatter.success(f"Deleted config preset '{args.name}'."))
        except (FileExistsError, FileNotFoundError, OSError, ValueError) as e:
            print(self.formatter.error(str(e)), file=sys.stderr)
            return 1
        return 0

    def _cmd_build(self, args) -> int:
        import subprocess
        import select
        import tempfile
        import re
        from datetime import datetime, timezone

        def build_time() -> str:
            return datetime.now().strftime("%H:%M:%S")

        def build_timestamp() -> str:
            return self.formatter._colorize(f"[{build_time()}]", self.formatter.CYAN)

        def build_error(message: str) -> str:
            return self.formatter._colorize(f"[{build_time()}] [-] {message}", self.formatter.RED)

        def build_success(message: str) -> str:
            return self.formatter._colorize(f"[{build_time()}] [+] {message}", self.formatter.GREEN)

        def build_info(label: str, detail: str, color: str) -> str:
            marker = self.formatter._colorize("[*]", self.formatter.BLUE)
            label = self.formatter._colorize(f"{label}:", color)
            return f"{build_timestamp()} {marker} {label} {detail}"

        DOCKERFILES = self._VARIANT_DOCKERFILES

        variant = args.variant or "full"

        if getattr(args, "web", False):
            import copy
            import io
            import contextlib
            from nihil.features.tool_selector_web import select_tools_web

            local_args = copy.copy(args)
            local_args.web = False
            local_args.verbose = True
            result = {}
            phase_buffer = ""
            phase_state = {"completed": 0, "total": 0, "label": "Preparing local Docker build", "last_action": ""}
            action_names = {
                "package_base": "Base system", "install_core_tools": "Core tools",
                "healthcheck": "Healthcheck", "filter_tools_json": "Tool manifest",
                "post_install": "Final cleanup", "install_mod_ad": "Active Directory tools",
                "install_mod_c2": "C2 tools", "install_mod_web": "Web tools",
                "install_mod_osint": "OSINT tools", "install_mod_pwn": "Pwn tools",
                "install_mod_network": "Network tools", "install_mod_credential": "Credential tools",
                "install_mod_misc": "Miscellaneous tools", "install_mod_reverse": "Reverse engineering tools",
                "install_mod_crypto": "Crypto tools", "install_mod_forensics": "Forensics tools",
                "install_mod_hunt": "Threat hunting tools", "install_mod_dfir": "DFIR tools",
                "install_mod_wordlists": "Wordlists",
            }

            def run_local_build(_selection, report, cancel_event, *, allow_tool_failures=False):
                local_args.allow_tool_failures = allow_tool_failures
                captured = ""

                class BuildOutput(io.TextIOBase):
                    def write(self, text):
                        nonlocal captured, phase_buffer
                        if not text:
                            return 0
                        captured = (captured + text)[-2_000_000:]
                        phase_buffer += re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
                        lines = phase_buffer.splitlines(keepends=True)
                        phase_buffer = ""
                        if lines and not lines[-1].endswith(("\n", "\r")):
                            phase_buffer = lines.pop()
                        for line in lines:
                            plan = re.search(r"Build plan:\s*(\d+) phases", line)
                            if plan:
                                phase_state["total"] = int(plan.group(1))
                                phase_state["label"] = f"Build plan · {plan.group(1)} phases"
                            step = re.search(r"Starting build step:\s*([\w]+)", line)
                            if step and step.group(1) != phase_state["last_action"]:
                                phase_state["last_action"] = step.group(1)
                                phase_state["completed"] = min(
                                    phase_state["completed"] + 1,
                                    max(phase_state["total"] - 1, 0),
                                )
                                phase_state["label"] = action_names.get(step.group(1), step.group(1))
                            setup = re.search(r"\[internal\] (load build definition|load metadata for|load build context)", line)
                            if setup:
                                phase_state["label"] = {
                                    "load build definition": "Loading Dockerfile",
                                    "load metadata for": "Resolving base image",
                                    "load build context": "Preparing build context",
                                }[setup.group(1)]
                            docker_step = re.search(r"\[(\d+)/(\d+)\] (.+)$", line)
                            if docker_step and not step:
                                _, _, label = docker_step.groups()
                                phase_state["label"] = "Starting Nihil build phases" if "./entrypoint.sh" in label else label
                        report(phase_state["completed"], phase_state["total"], phase_state["label"], logs=captured)
                        return len(text)

                    def flush(self):
                        pass

                output = BuildOutput()
                local_args._web_cancel_event = cancel_event
                with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                    result["code"] = self._cmd_build(local_args)
                if result["code"]:
                    if cancel_event.is_set():
                        result["code"] = 130
                        class LocalBuildCancelled(RuntimeError):
                            cancelled = True

                        raise LocalBuildCancelled("Local Docker build cancelled.")
                    raise RuntimeError(f"Local Docker build failed with exit code {result['code']}.")
                report(1, 1, "Build complete", logs=captured)

            try:
                selected = select_tools_web(
                    [], set(), f"Local Docker build · {variant}",
                    on_save=run_local_build, action_label="Start build",
                    allow_tool_failures=getattr(args, "allow_tool_failures", False),
                    page_context="Nihil · Local Docker",
                    page_title="Building your local image…",
                    success_title="Local build complete",
                    initial_label="Preparing local Docker build",
                    plain_logs=True,
                    can_cancel=True,
                )
                return result.get("code", 0 if selected is None else 1)
            except RuntimeError as exc:
                print(build_error(str(exc)), file=sys.stderr)
                return result.get("code", 1)

        raw_source = getattr(args, "source", None) or self.config.images_path
        remote_ref = getattr(args, "ref", None)
        temp_source = None
        if not raw_source and (remote_ref or not (Path.cwd() / "build" / "entrypoint.sh").is_file()):
            from nihil.features.image_sources import ImageSourceManager

            sources = ImageSourceManager(self.config, self.formatter)
            if self.config.image_source_active == "upstream":
                raw_source = sources.upstream_repo
                remote_ref = remote_ref or self.config.image_channel
            elif self.config.image_source_active == "personal":
                raw_source = self.config.personal_image_repo
                remote_ref = remote_ref or self.config.personal_image_branch
                if not raw_source or not remote_ref:
                    print(build_error("No personal image repository and branch are configured."), file=sys.stderr)
                    return 1
            else:
                print(build_error("Unknown source. Choose 'upstream' or 'personal'."), file=sys.stderr)
                return 1
        if raw_source:
            raw_source = str(raw_source)
            source = Path(raw_source).expanduser().resolve()
            is_remote = raw_source.startswith(("https://", "http://", "ssh://", "git@")) or (
                not source.exists() and re.fullmatch(r"[\w.-]+/[\w.-]+", raw_source) is not None
            )
            if is_remote:
                if re.fullmatch(r"[\w.-]+/[\w.-]+", raw_source):
                    raw_source = f"https://github.com/{raw_source.removesuffix('.git')}.git"
                temp_source = tempfile.TemporaryDirectory(prefix="nihil-build-")
                source = Path(temp_source.name) / "nihil-images"
                clone_cmd = ["git", "clone", "--depth", "1"]
                if remote_ref:
                    clone_cmd.extend(["--branch", remote_ref])
                clone_cmd.extend([raw_source, str(source)])
                print(self.formatter.info(f"Cloning image source {raw_source}..."))
                try:
                    with self._loading("Cloning image source..."):
                        subprocess.run(
                            clone_cmd, check=True, text=True, capture_output=True,
                            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                        )
                except (FileNotFoundError, subprocess.CalledProcessError) as exc:
                    if temp_source:
                        temp_source.cleanup()
                    detail = getattr(exc, "stderr", "") or str(exc)
                    print(build_error(f"Could not clone image source: {detail.strip()}"), file=sys.stderr)
                    return 1
            elif remote_ref:
                print(build_error("--ref can only be used with a remote Git source."), file=sys.stderr)
                return 1
        else:
            if remote_ref:
                print(build_error("--ref can only be used with a remote Git source."), file=sys.stderr)
                return 1
            cwd = Path.cwd()
            if (cwd / "build" / "entrypoint.sh").is_file():
                source = cwd
            else:
                print(build_error(
                    "Run this command from the nihil-images directory, or set the path once:\n"
                    "  nihil build --source /path/to/nihil-images\n"
                    "  nihil config --edit  →  build.images_path: /path/to/nihil-images"
                ), file=sys.stderr)
                return 1
        if not source.is_dir():
            if temp_source:
                temp_source.cleanup()
            print(build_error(f"Source directory not found: {source}"), file=sys.stderr)
            return 1

        dockerfile = source / DOCKERFILES[variant]
        if not dockerfile.is_file():
            if temp_source:
                temp_source.cleanup()
            print(build_error(f"Dockerfile not found: {dockerfile}"), file=sys.stderr)
            return 1

        build_actions = re.findall(
            r"\./entrypoint\.sh\s+(package_base|install_[\w]+|healthcheck|filter_tools_json|post_install)\b",
            dockerfile.read_text(encoding="utf-8"),
        )
        module_labels = {
            "core_tools": "Core tools", "ad": "AD tools", "c2": "C2 tools",
            "web": "Web tools", "osint": "OSINT tools", "pwn": "Pwn tools",
            "network": "Network tools", "credential": "Credential tools",
            "misc": "Misc tools", "reverse": "Reverse tools", "crypto": "Crypto tools",
            "forensics": "Forensics tools", "hunt": "Threat hunting tools",
            "dfir": "DFIR tools", "wordlists": "Wordlists",
        }
        action_files = {
            "package_base": source / "build/modules/base.sh",
            "healthcheck": source / "build/lib/healthcheck.sh",
            "filter_tools_json": source / "build/lib/healthcheck.sh",
            "post_install": source / "build/modules/post_install.sh",
        }
        step_labels = []
        action_log_prefixes = {}
        for action in build_actions:
            if action == "package_base":
                step_labels.append("Base system")
            elif action.startswith("install_"):
                module = action.removeprefix("install_").removeprefix("mod_")
                step_labels.append(module_labels.get(module, f"{module.replace('_', ' ').title()} tools"))
                action_files[action] = source / f"build/modules/{action.removeprefix('install_')}.sh"
            elif action == "healthcheck":
                step_labels.append("Healthcheck")
            elif action == "filter_tools_json":
                step_labels.append("Tool manifest")
            else:
                step_labels.append("Final cleanup")
            action_file = action_files.get(action)
            if action_file and action_file.is_file():
                contents = action_file.read_text(encoding="utf-8")
                function = re.search(rf"(?m)^function\s+{re.escape(action)}\s*\(\)\s*\{{", contents)
                if function:
                    body = contents[function.end():]
                    next_function = re.search(r"(?m)^function\s+", body)
                    if next_function:
                        body = body[:next_function.start()]
                    message = re.search(r'(?m)^\s*colorecho\s+"([^"]+)"', body)
                    if message:
                        action_log_prefixes[action] = message.group(1).split("$", 1)[0].strip()

        tag = getattr(args, "tag", None) or f"nihil/{variant}:local"
        build_date = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        cmd = [
            "docker", "build",
            "--file", str(dockerfile),
            "--tag", tag,
            "--build-arg", "TAG=local",
            "--build-arg", "VERSION=local",
            "--build-arg", f"BUILD_DATE={build_date}",
        ]
        if getattr(args, "allow_tool_failures", False):
            cmd.extend(["--build-arg", "NIHIL_AUDIT=1"])
        from nihil.utils import get_image_platform
        image_platform = get_image_platform()
        if image_platform:
            cmd.extend(["--platform", image_platform])
        if getattr(args, "no_cache", False):
            cmd.append("--no-cache")
        verbose = getattr(args, "verbose", False)
        if not verbose:
            cmd.extend(["--progress", "plain"])
        cmd.append(str(source))

        log_path = getattr(args, "log", None)
        cancel_event = getattr(args, "_web_cancel_event", None)

        module_count = sum(action.startswith("install_") for action in build_actions)
        print(build_info("Building variant", f"'{variant}' -> {tag}", self.formatter.CYAN))
        print(build_info("Build plan", f"{len(step_labels)} phases ({module_count} modules)", self.formatter.BLUE))
        print(build_info("Source", str(source), self.formatter.GREEN))
        print(build_info("Dockerfile", DOCKERFILES[variant], self.formatter.MAGENTA))
        if getattr(args, "allow_tool_failures", False):
            print(build_info("Tool failures", "Allowed for non-core tools; report: /opt/nihil/build/config/build-failures.log", self.formatter.YELLOW))
        if log_path:
            print(build_info("Build log", f"{log_path}  (tail -f {log_path})", self.formatter.CYAN))
        print()

        log_file = open(log_path, "a", buffering=1) if log_path else None
        returncode = 0
        pending_output = ""
        log_pending = ""
        verbose_pending = ""
        completed_steps = 0
        active_step = None
        next_step_index = 0
        ansi_escape = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

        def emit_timestamped(text: str, pending: str, stream, *, colored: bool = False, final: bool = False) -> str:
            pending += text
            lines = pending.splitlines(keepends=True)
            pending = ""
            if lines and not lines[-1].endswith(("\n", "\r")) and not final:
                pending = lines.pop()
            for line in lines:
                stamp = build_timestamp() if colored else f"[{build_time()}]"
                stream.write(f"{stamp} {line}")
            stream.flush()
            return pending

        def complete_build_step() -> None:
            if active_step:
                print(build_success(f"Phase {completed_steps}/{len(step_labels)}: {active_step}"))

        def start_build_step(action: str) -> None:
            nonlocal active_step, completed_steps, next_step_index
            try:
                index = build_actions.index(action, next_step_index)
            except ValueError:
                return
            complete_build_step()
            completed_steps = index + 1
            next_step_index = index + 1
            active_step = step_labels[index]
            print(build_info(f"Phase {completed_steps}/{len(step_labels)}", active_step, self.formatter.YELLOW))

        def show_build_step(line: str) -> None:
            line = ansi_escape.sub("", line.rstrip("\r\n"))
            setup = re.match(r"^#(\d+) \[internal\] (load build definition|load metadata for|load build context)", line)
            if setup:
                labels = {
                    "load build definition": "Load Dockerfile",
                    "load metadata for": "Resolve base image",
                    "load build context": "Prepare build context",
                }
                label = next(name for prefix, name in labels.items() if setup.group(2).startswith(prefix))
                print(build_info("Setup", label, self.formatter.CYAN))
                return
            docker_step = re.match(r"^#(\d+) \[(\d+)/(\d+)\] (.*)", line)
            if docker_step:
                number, index, total, label = docker_step.groups()
                if label.startswith("RUN"):
                    label = "RUN Nihil build phases" if "./entrypoint.sh" in label else "RUN prepare runtime"
                print(build_info(f"Dockerfile {index}/{total}", label, self.formatter.MAGENTA))
                return
            if "[NIHIL AUDIT]" in line:
                print(build_info("Tools", line.split("[NIHIL AUDIT]", 1)[1].strip(), self.formatter.YELLOW))
                return
            marker = re.search(r"\[NIHIL\]\s+Starting build step:\s+([\w]+)", line)
            if marker:
                start_build_step(marker.group(1))
                return
            for action, prefix in action_log_prefixes.items():
                if prefix and f"[NIHIL] {prefix}" in line:
                    start_build_step(action)
                    return
            if re.search(r"(?:\[NIHIL ERROR\]|\bERROR:|\berror:|failed to solve:)", line, re.IGNORECASE):
                print(build_error(line), file=sys.stderr)

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            termination_sent = False
            while True:
                if cancel_event and cancel_event.is_set() and proc.poll() is None and not termination_sent:
                    proc.terminate()
                    termination_sent = True
                if cancel_event:
                    ready, _, _ = select.select([proc.stdout], [], [], 0.25)
                    if not ready:
                        continue
                chunk = proc.stdout.read1(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                if log_file:
                    log_pending = emit_timestamped(text, log_pending, log_file)
                if verbose:
                    verbose_pending = emit_timestamped(text, verbose_pending, sys.stdout, colored=True)
                    continue
                pending_output += text
                lines = pending_output.splitlines(keepends=True)
                pending_output = ""
                if lines and not lines[-1].endswith(("\n", "\r")):
                    pending_output = lines.pop()
                for line in lines:
                    show_build_step(line)
            if pending_output:
                show_build_step(pending_output)
            if log_file and log_pending:
                emit_timestamped("", log_pending, log_file, final=True)
            if verbose_pending:
                emit_timestamped("", verbose_pending, sys.stdout, colored=True, final=True)
            proc.wait()
            returncode = proc.returncode
        finally:
            if log_file:
                log_file.close()
            if temp_source:
                temp_source.cleanup()
        if returncode != 0:
            if cancel_event and cancel_event.is_set():
                print(build_info("Build", "Stop requested; Docker build terminated", self.formatter.YELLOW))
                return 130
            if active_step:
                print(build_error(f"Phase {completed_steps}/{len(step_labels)} failed: {active_step}"), file=sys.stderr)
            print(build_error(f"Build failed (exit {returncode})."), file=sys.stderr)
            return returncode

        if active_step:
            complete_build_step()
        elif step_labels:
            print(build_info("Build", "Docker reused the cached steps", self.formatter.CYAN))

        print()
        print(build_success(f"Build complete: {tag}"))
        print(build_info("Next", f"Start a container with nihil start mytest --image {variant}", self.formatter.CYAN))
        return 0

    # ------------------------------------------------------------------
    # Catalogue partagé : nihil-resources
    # ------------------------------------------------------------------

    def _cmd_image(self, args) -> int:
        from nihil.features.image_sources import ImageSourceError, ImageSourceManager

        manager = ImageSourceManager(
            self.config, self.formatter, upstream_repo=getattr(args, "repo", None)
        )
        action = getattr(args, "image_action", None)
        if action is None:
            self.parser.parse_args(["image", "--help"])
            return 0

        if action == "status":
            print(self.formatter.section_header("NIHIL IMAGE SOURCES"))
            print(f"Active source:     {self.formatter.image_source(self.config.image_source_active)}")
            print(f"Upstream channel:  {self.config.image_channel}")
            print(f"Upstream repo:     {manager.upstream_repo}")
            print("Upstream checkout: cloned on demand")
            print(f"Personal path:     {self.config.personal_image_path or '-'}")
            print(f"Personal repo:     {self.config.personal_image_repo or '-'}")
            print(f"Personal branch:   {self.config.personal_image_branch or '-'}")
            return 0

        if action == "list":
            return self._cmd_images()

        if action == "build":
            try:
                if args.web:
                    from nihil.features.tool_selector_web import select_tools_web

                    def run_github_build(_selection, report, cancel_event, *, allow_tool_failures=False):
                        manager.trigger_build(
                            variant=args.variant, wait=True,
                            allow_tool_failures=allow_tool_failures,
                            progress_callback=report, cancel_event=cancel_event,
                        )

                    selected = select_tools_web(
                        [], set(), f"GitHub Actions build · {args.variant}",
                        on_save=run_github_build, action_label="Start build",
                        allow_tool_failures=getattr(args, "allow_tool_failures", False),
                        can_cancel=True, page_context="Nihil · GitHub Actions",
                        page_title="Building your image…",
                        success_title="Image build complete",
                        initial_label="Dispatching GitHub Actions",
                    )
                    if selected is None:
                        print("Build cancelled.")
                        return 0
                    print(self.formatter.success(f"Image build finished: {args.variant}"))
                    return 0

                repo, branch = manager.trigger_build(
                    variant=args.variant, wait=args.wait,
                    allow_tool_failures=getattr(args, "allow_tool_failures", False),
                )
                print(self.formatter.success(
                    f"Docker build workflow dispatched for {repo}:{branch}"
                ))
                return 0
            except RuntimeError as exc:
                print(self.formatter.error(str(exc)), file=sys.stderr)
                return 1

        if action == "channel":
            if args.channel:
                self.config.set_image_channel(args.channel)
                print(self.formatter.success(f"Upstream image channel: {args.channel}"))
                print(self.formatter.info("Use 'nihil update' to pull images from this channel."))
                print(self.formatter.info("Use 'nihil resources update' to move nihil-resources to this channel."))
            else:
                print(self.formatter.info(f"Upstream image channel: {self.config.image_channel}"))
            return 0

        try:
            if action == "switch":
                path = manager.switch(args.source)
                print(self.formatter.success(f"Active image source: {self.formatter.image_source(args.source)}"))
                if path:
                    print(self.formatter.info(f"Source path: {path}"))
                else:
                    print(self.formatter.info(
                        f"Source: {manager.upstream_repo}@{self.config.image_channel} (cloned on demand for local builds)"
                    ))
                return 0

            if action == "customize":
                return self._customize_image(args, manager)
        except ImageSourceError as exc:
            print(self.formatter.error(str(exc)), file=sys.stderr)
            return 1
        return 1

    def _customize_image(self, args, source_manager) -> int:
        from contextlib import nullcontext
        from rich.prompt import Confirm
        from nihil.features.image_sources import ImageSourceError
        import json
        import subprocess

        if not getattr(args, "web", False) and not Confirm.ask(
            "Create or use your GitHub fork of nihil-images?",
            default=True,
        ):
            print("Aborted.")
            return 0

        delete_mode = getattr(args, "git_del", None)
        if delete_mode in {"distant", "all"} and not Confirm.ask(
            f"Delete the distant branch and GHCR packages ({delete_mode}) before setup?",
            default=False,
        ):
            print("Aborted.")
            return 0

        console = getattr(self.formatter, "console", None)
        loading = (
            console.status("[cyan]Preparing the GitHub fork and image source...[/]", spinner="dots")
            if console
            else nullcontext()
        )
        try:
            with loading:
                path, fork_repo, branch = source_manager.ensure_personal_fork(
                    variant=args.variant,
                    git_protocol=args.git_protocol,
                    base_branch=getattr(args, "branch", None),
                    delete_existing=delete_mode or False,
                )
        except ImageSourceError as exc:
            message = str(exc)
            refresh_command = ["gh", "auth", "refresh", "-h", "github.com", "-s", "read:packages,delete:packages"]
            if "gh auth refresh -h github.com -s read:packages,delete:packages" in message:
                if Confirm.ask("Missing GitHub package scopes. Run 'gh auth refresh -h github.com -s read:packages,delete:packages' now?", default=True):
                    try:
                        subprocess.run(refresh_command, check=True)
                        with loading:
                            path, fork_repo, branch = source_manager.ensure_personal_fork(
                                variant=args.variant,
                                git_protocol=args.git_protocol,
                                base_branch=getattr(args, "branch", None),
                                delete_existing=delete_mode or False,
                            )
                    except (subprocess.CalledProcessError, ImageSourceError) as retry_exc:
                        print(self.formatter.error(str(retry_exc)), file=sys.stderr)
                        return 1
                else:
                    print(self.formatter.error(message), file=sys.stderr)
                    return 1
            else:
                print(self.formatter.error(message), file=sys.stderr)
                return 1

        manifest_path = path / "build" / "config" / "tools.json"
        if not manifest_path.is_file():
            print(self.formatter.error(f"Tools manifest not found: {manifest_path}"), file=sys.stderr)
            return 1
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(self.formatter.error(f"Could not read tools manifest: {exc}"), file=sys.stderr)
            return 1

        keep_tools = getattr(args, "keep_tools", False)
        repos = [
            entry["github_repo"] for entries in manifest.values() for entry in entries
            if isinstance(entry.get("github_repo"), str)
        ]
        about = {}
        if repos and not keep_tools:
            with self._loading("Fetching GitHub tool descriptions..."):
                about = source_manager.github_about(repos)
        tools = []
        for category, entries in manifest.items():
            for entry in entries:
                tools.append({
                    "name": entry["name"],
                    "cmd": entry.get("cmd") or "-",
                    "category": category,
                    "mandatory": category == "core_tools",
                    "description": about.get(entry.get("github_repo")) or entry.get("description", ""),
                })
        tools.sort(key=lambda item: (item["category"], item["name"].lower()))

        selection_path = path / "build" / "config" / "tool-selection.json"
        if keep_tools and not selection_path.is_file():
            print(self.formatter.error("No saved tool selection found. Run customize without --keep-tools first."), file=sys.stderr)
            return 1
        disabled: set[str] = set()
        if selection_path.is_file():
            try:
                selection = json.loads(selection_path.read_text(encoding="utf-8"))
                if keep_tools and (
                    not isinstance(selection, dict)
                    or not any(key in selection for key in ("enabled_tools", "disabled_tools"))
                    or any(not isinstance(selection[key], list) or not all(isinstance(name, str) for name in selection[key])
                           for key in ("enabled_tools", "disabled_tools") if key in selection)
                ):
                    raise ValueError("Invalid saved tool selection")
                if "enabled_tools" in selection:
                    enabled = {str(name) for name in selection.get("enabled_tools", [])}
                    selected_names = {name.lower() for name in enabled}
                    disabled = {
                        tool["name"] for tool in tools
                        if not tool["mandatory"] and tool["name"].lower() not in selected_names
                    }
                else:
                    disabled = {
                        name for name in selection.get("disabled_tools", [])
                        if str(name).lower() != "nihil-history"
                    }
            except (OSError, ValueError) as exc:
                if keep_tools:
                    print(self.formatter.error(f"Cannot reuse saved tool selection: {exc}"), file=sys.stderr)
                    return 1
                disabled = set()

        mandatory_names = {tool["name"].lower() for tool in tools if tool["mandatory"]}
        disabled = {name for name in disabled if str(name).lower() not in mandatory_names}

        def save_selection(selected: set[str]) -> int:
            enabled = sorted(
                tool["name"] for tool in tools
                if tool["mandatory"] or tool["name"] not in selected
            )
            selection_path.write_text(
                json.dumps({"version": 2, "enabled_tools": enabled}, indent=2) + "\n",
                encoding="utf-8",
            )
            return len(enabled)

        def push_selection() -> None:
            selection_file = "build/config/tool-selection.json"
            subprocess.run(["git", "add", selection_file], cwd=path, check=True)
            changed = subprocess.run(
                ["git", "diff", "--cached", "--quiet", "--", selection_file], cwd=path,
            )
            if changed.returncode == 1:
                subprocess.run(
                    ["git", "commit", "-m", f"Customize {args.variant} image tools", "--", selection_file],
                    cwd=path, check=True,
                )
            elif changed.returncode != 0:
                raise subprocess.CalledProcessError(changed.returncode, changed.args)
            subprocess.run(["git", "push", "--set-upstream", "origin", branch], cwd=path, check=True)

        if getattr(args, "web", False):
            def apply_and_build(selected: set[str], report, cancel_event, *, allow_tool_failures=False) -> None:
                report(0, 0, "Saving tool selection")
                save_selection(selected)
                if args.no_push:
                    source_manager.activate_personal(path, fork_repo, branch)
                    report(1, 1, "Customization saved locally")
                    return
                report(0, 0, f"Committing and pushing {branch}")
                push_selection()
                source_manager.activate_personal(path, fork_repo, branch)
                source_manager.trigger_build(
                    variant=args.variant, wait=True, progress_callback=report,
                    cancel_event=cancel_event, allow_tool_failures=allow_tool_failures,
                )

            try:
                selected = self._select_tools_web(
                    tools,
                    disabled,
                    title=f"{fork_repo}:{branch}",
                    on_save=apply_and_build,
                    action_label="Save locally" if args.no_push else "Apply & build",
                    can_cancel=not args.no_push,
                    allow_tool_failures=None if args.no_push else False,
                )
            except (RuntimeError, subprocess.CalledProcessError, ImageSourceError) as exc:
                print(self.formatter.error(f"Web customization failed: {exc}"), file=sys.stderr)
                return 1
            if selected is None:
                print("Tool selection cancelled.")
                return 0
            if args.no_push:
                print(self.formatter.success(f"Customization saved locally on {branch}"))
            else:
                print(self.formatter.success(f"Customization built from {fork_repo}:{branch}"))
            return 0

        while True:
            selected = disabled if keep_tools else self._select_tools_tui(tools, disabled, title=f"{fork_repo}:{branch}")
            if selected is None:
                print("Tool selection cancelled.")
                return 0
            disabled = selected

            if keep_tools:
                print(self.formatter.info("Reusing saved tool selection."))
            else:
                enabled_count = save_selection(disabled)
                print(self.formatter.success(f"Saved tool selection: {enabled_count} enabled"))

            if args.no_push:
                source_manager.activate_personal(path, fork_repo, branch)
                print(self.formatter.info(f"Prepared branch {branch} locally at {path}."))
                return 0

            if Confirm.ask(f"Commit and push {branch} to {fork_repo}?", default=True):
                try:
                    with self._loading(f"Pushing {branch} to {fork_repo}..."):
                        push_selection()
                except subprocess.CalledProcessError as exc:
                    print(self.formatter.error(f"Git operation failed (exit {exc.returncode})."), file=sys.stderr)
                    return exc.returncode or 1
                source_manager.activate_personal(path, fork_repo, branch)
                print(self.formatter.success(f"Customization pushed to {fork_repo}:{branch}"))
                return 0

            print(self.formatter.info(f"Changes remain local on {branch}: {path}"))
            if keep_tools or not Confirm.ask("Relaunch the tool selector?", default=True):
                source_manager.activate_personal(path, fork_repo, branch)
                return 0

    def _select_tools_tui(self, tools: list[dict], disabled: set[str], *, title: str) -> set[str] | None:
        """Run the Textual selector and return the disabled tools."""
        try:
            from nihil.features.tool_selector import ToolSelectorApp
        except ImportError as exc:
            print(self.formatter.error(f"Textual is required for the tool selector: {exc}"), file=sys.stderr)
            return None

        app = ToolSelectorApp(tools, disabled, title)
        app.run()
        return app.return_value

    def _select_tools_web(
        self, tools: list[dict], disabled: set[str], *, title: str,
        on_save=None, action_label: str = "Apply selection", can_cancel: bool = False,
        allow_tool_failures: bool | None = None,
    ) -> set[str] | None:
        """Run the localhost browser selector and return the disabled tools."""
        from nihil.features.tool_selector_web import select_tools_web

        return select_tools_web(
            tools, disabled, title, on_save=on_save, action_label=action_label,
            can_cancel=can_cancel, allow_tool_failures=allow_tool_failures,
        )

    def _cmd_resources(self, args) -> int:
        from nihil.config import NIHIL_RESOURCES_REPO

        action = getattr(args, "resources_action", None)
        if action is None:
            self.parser.parse_args(["resources", "--help"])
            return 0
        if action == "install":
            return self._resources_install(args, NIHIL_RESOURCES_REPO)
        if action == "update":
            return self._resources_update(pinned=getattr(args, "pinned", False))
        if action == "sync":
            return self._resources_sync(args)
        if action == "status":
            return self._resources_status()
        return 1

    def _resources_install(self, args, repo_url: str) -> int:
        import shutil

        target = Path(getattr(args, "path", None) or self.config.nihil_resources_path).expanduser().resolve()
        if target.exists() and any(target.iterdir()):
            if not getattr(args, "force", False):
                print(self.formatter.error(
                    f"Destination not empty: {target}\n"
                    f"Use --force to delete it and re-clone, or run: nihil resources update"
                ), file=sys.stderr)
                return 1
            try:
                from rich.prompt import Confirm
                if not Confirm.ask(f"Delete '{target}' and re-clone?", default=False):
                    print("Aborted.")
                    return 1
            except ImportError:
                pass
            shutil.rmtree(target)
        rc = self._clone_nihil_resources(target, repo_url=repo_url)
        if rc != 0:
            return rc
        if target.resolve() != self.config.nihil_resources_path.resolve():
            print(self.formatter.warning(
                f"Cloned to {target}, but config points to {self.config.nihil_resources_path}.\n"
                f"Update nihil_resources.path in ~/.nihil/config.yml or move the clone."
            ))
        print(self.formatter.info("Next: nihil resources sync   (to fetch tools listed in catalog/resources.toml)"))
        return 0

    def _prompt_install_nihil_resources(self, target: Path) -> bool:
        """Demande à l'utilisateur s'il veut télécharger nihil-resources. Renvoie False si stdin n'est pas un TTY."""
        if not sys.stdin.isatty():
            return False
        print(self.formatter.warning(
            f"Shared catalog 'nihil-resources' is not installed at {target}."
        ))
        try:
            from rich.prompt import Confirm
            return bool(Confirm.ask("Do you want to download it now?", default=True))
        except ImportError:
            try:
                resp = input("Do you want to download it now? [Y/n] ").strip().lower()
            except EOFError:
                return False
            return resp in ("", "y", "yes", "o", "oui")

    def _clone_nihil_resources(self, target: Path, repo_url: Optional[str] = None) -> int:
        import shutil
        import subprocess

        from nihil.config import NIHIL_RESOURCES_REPO

        if not shutil.which("git"):
            print(self.formatter.error("git is required to install nihil-resources."), file=sys.stderr)
            return 1
        url = repo_url or NIHIL_RESOURCES_REPO
        target.parent.mkdir(parents=True, exist_ok=True)
        print(self.formatter.info(f"Cloning {url} into {target} (with submodules)..."))
        try:
            with self._loading("Downloading nihil-resources..."):
                # Canal dev : même branche que les images. Canal main : branche par défaut du dépôt.
                branch = ["--branch", "dev"] if self.config.image_channel == "dev" else []
                subprocess.run(
                    ["git", "clone", "--quiet", "--recurse-submodules", *branch, url, str(target)],
                    check=True,
                )
        except subprocess.CalledProcessError as e:
            print(self.formatter.error(f"git clone failed (exit {e.returncode})."), file=sys.stderr)
            return e.returncode or 1
        print(self.formatter.success("nihil-resources installed."))
        return 0

    def _resources_update(self, pinned: bool = False) -> int:
        path = self.config.nihil_resources_path
        if not (path / ".git").is_dir():
            print(self.formatter.error(
                f"No git repository at {path}. Run 'nihil resources install' first."
            ), file=sys.stderr)
            return 1
        self._resources_restore_managed(path)
        rc = self._resources_follow_channel(path)
        if rc != 0:
            return rc
        rc = self._nihil_resources_pull(path, quiet=False, pinned=pinned)
        # --pinned : on s'arrête à ce que nihil-resources publie, sans rien prendre en amont.
        if rc != 0 or pinned:
            return rc
        return self._resources_refresh(path)

    def _resources_follow_channel(self, path: Path) -> int:
        """Bascule le clone sur la branche du canal d'images (main | dev)."""
        import subprocess

        def git(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)

        channel = self.config.image_channel
        current = git("branch", "--show-current").stdout.strip()
        # Seul un clone posé sur l'autre canal est basculé : une branche de travail reste en place.
        if current == channel or current not in ("main", "dev"):
            return 0
        with self._loading(f"Switching nihil-resources to the {channel} channel..."):
            git("fetch", "--quiet", "origin")
            result = git("switch", "--quiet", channel)
        if result.returncode != 0:
            print(self.formatter.error(
                f"Could not switch nihil-resources to the {channel} channel (exit {result.returncode})."
            ), file=sys.stderr)
            if result.stderr.strip():
                print(result.stderr.strip(), file=sys.stderr)
            return result.returncode
        print(self.formatter.info(f"nihil-resources switched to the {channel} channel."))
        return 0

    def _resources_restore_managed(self, path: Path) -> None:
        """Annule les modifications locales des fichiers gérés par le catalogue.

        Un refresh précédent les a réécrits : sans ça, git pull --ff-only échoue dès que
        nihil-resources publie une nouvelle version de l'un d'eux. Rien n'est perdu,
        _resources_refresh les re-télécharge juste après.
        """
        import subprocess
        import tomllib

        try:
            with (path / "catalog" / "resources.toml").open("rb") as handle:
                resources = tomllib.load(handle).get("resource", [])
        except (OSError, tomllib.TOMLDecodeError):
            return
        targets = [
            r["target"] for r in resources
            if r.get("kind") in ("url", "release_asset") and r.get("target")
        ]
        # shortcut: ne couvre que les fichiers suivis par git ; un fichier du catalogue
        # jamais commité puis ajouté upstream bloquerait encore le pull, à traiter si ça arrive.
        listed = subprocess.run(
            ["git", "-C", str(path), "ls-files", "-m", "-z", "--", "resources_list.csv", *targets],
            capture_output=True,
            text=True,
        )
        modified = [name for name in listed.stdout.split("\0") if name]
        if modified:
            subprocess.run(
                ["git", "-C", str(path), "checkout", "--quiet", "HEAD", "--", *modified],
                capture_output=True,
                text=True,
            )

    def _resources_refresh(self, path: Path) -> int:
        """Re-télécharge les fichiers du catalogue (url, release_asset) à leur dernière version.

        Réservé à la commande explicite : trop lent et trop gourmand en appels API GitHub
        pour l'auto-update fait à chaque démarrage de container.
        """
        import subprocess

        script = path / "scripts" / "update.py"
        fetched: List[str] = []
        errors: List[str] = []
        rc = 0
        # Deux passes par kind : les submodules viennent d'être mis à jour par git.
        with self._loading("Refreshing nihil-resources tools..."):
            for kind in ("url", "release_asset"):
                result = subprocess.run(
                    [sys.executable, str(script), "--force", "--kind", kind],
                    cwd=str(path),
                    capture_output=True,
                    text=True,
                )
                fetched += [line for line in result.stdout.splitlines() if line.startswith("fetch ")]
                errors += [line for line in result.stderr.splitlines() if line.strip()]
                rc = rc or result.returncode

        fallbacks = [line for line in fetched if "pinned fallback used" in line]
        print(self.formatter.success(f"{len(fetched)} tool(s) refreshed to their latest version."))
        if fallbacks:
            print(self.formatter.warning(
                f"{len(fallbacks)} tool(s) fell back to their pinned version (latest release not resolved)."
            ))
        if rc != 0:
            print(self.formatter.warning(
                "Some tools could not be refreshed and keep the version shipped by nihil-resources:"
            ))
            for line in errors:
                print(line, file=sys.stderr)
        return rc

    def _resources_sync(self, args) -> int:
        import subprocess

        path = self.config.nihil_resources_path
        sync_script = path / "scripts" / "sync.py"
        if not sync_script.is_file():
            print(self.formatter.error(
                f"sync.py not found at {sync_script}. Run 'nihil resources install' first."
            ), file=sys.stderr)
            return 1
        cmd = [sys.executable, str(sync_script), "sync"]
        profile = getattr(args, "profile", None)
        if profile:
            cmd.extend(["--profile", profile])

        verbose = getattr(args, "verbose", False)
        if verbose:
            print(self.formatter.info(f"Running {' '.join(cmd)}..."))
            sys.stdout.flush()
            try:
                return subprocess.run(cmd, cwd=str(path)).returncode
            except FileNotFoundError as e:
                print(self.formatter.error(f"Failed to run sync.py: {e}"), file=sys.stderr)
                return 1

        # Par défaut : masque le détail par ressource (bruyant avec un gros catalogue)
        # et n'affiche qu'un résumé, sauf en cas d'échec ou de --verbose.
        try:
            with self._loading("Syncing nihil-resources catalog..."):
                result = subprocess.run(cmd, cwd=str(path), capture_output=True, text=True)
        except FileNotFoundError as e:
            print(self.formatter.error(f"Failed to run sync.py: {e}"), file=sys.stderr)
            return 1

        lines = result.stdout.splitlines()
        synced = [line for line in lines if line.startswith("sync ")]
        skipped = [line for line in lines if line.startswith("skip ")]
        other = [line for line in lines if line not in synced and line not in skipped]
        for line in other:
            print(line)
        for line in synced:
            print(self.formatter.success(line.strip()))

        if result.returncode != 0:
            print(self.formatter.error(f"resources sync failed (exit {result.returncode})."), file=sys.stderr)
            if result.stderr.strip():
                print(result.stderr.strip(), file=sys.stderr)
            return result.returncode

        if synced:
            print(self.formatter.info(f"{len(synced)} resource(s) synced, {len(skipped)} already up to date."))
        elif skipped:
            print(self.formatter.info(f"All resources already up to date ({len(skipped)})."))
        return 0

    def _resources_status(self) -> int:
        import subprocess

        path = self.config.nihil_resources_path
        try:
            from rich.console import Console
            from rich.panel import Panel
            from rich.table import Table
        except ImportError:
            Console = Panel = Table = None  # type: ignore
        if not path.exists():
            print(self.formatter.warning(f"Not installed: {path}"))
            print(self.formatter.info("Run: nihil resources install"))
            return 0
        if not (path / ".git").is_dir():
            print(self.formatter.warning(f"{path} exists but is not a git repository."))
            return 0
        def _git(*git_args: str) -> str:
            try:
                return subprocess.check_output(
                    ["git", "-C", str(path), *git_args],
                    stderr=subprocess.DEVNULL,
                    text=True,
                ).strip()
            except (subprocess.CalledProcessError, FileNotFoundError):
                return ""
        branch = _git("rev-parse", "--abbrev-ref", "HEAD") or "?"
        last_commit = _git("log", "-1", "--format=%h %ai %s") or "?"
        remote = _git("remote", "get-url", "origin") or "?"
        dirty = _git("status", "--porcelain")
        if Console is not None:
            console = Console()
            table = Table(show_header=False, box=None, padding=(0, 2))
            table.add_column(style="bold cyan")
            table.add_column(style="white")
            table.add_row("Path", str(path))
            table.add_row("Remote", remote)
            table.add_row("Branch", branch)
            table.add_row("Last commit", last_commit)
            table.add_row("Working tree", "[red]dirty[/]" if dirty else "[green]clean[/]")
            console.print(Panel(table, title="[bold]nihil-resources[/]", border_style="blue", padding=(0, 1)))
        else:
            print(f"Path:        {path}")
            print(f"Remote:      {remote}")
            print(f"Branch:      {branch}")
            print(f"Last commit: {last_commit}")
            print(f"Working tree: {'dirty' if dirty else 'clean'}")
        return 0

    def _resources_reset_to_remote(self, path: Path) -> bool:
        """Réaligne le clone sur sa branche distante quand l'avance rapide est impossible.

        Cas typique : l'historique de nihil-resources a été réécrit en amont. Renvoie False
        sans rien toucher si le distant est injoignable ou si un reset détruirait du travail.
        """
        import subprocess

        def git(*args: str) -> subprocess.CompletedProcess:
            return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)

        with self._loading("Resetting nihil-resources to the remote branch..."):
            if git("fetch", "--quiet").returncode != 0:
                return False
            # Garde-fou : reset --hard effacerait des modifications non commitées.
            # Les pointeurs de submodules bougent à chaque update, ils ne comptent pas.
            if git("status", "--porcelain", "--untracked-files=no", "--ignore-submodules=all").stdout.strip():
                print(self.formatter.warning(
                    f"{path} has uncommitted changes: not resetting it. Commit or discard them, then retry."
                ))
                return False
            # Les commits locaux restent récupérables dans une branche de sauvegarde.
            backup = ""
            if git("rev-list", "--max-count=1", "@{u}..HEAD").stdout.strip():
                backup = f"nihil-backup-{time.strftime('%Y%m%d-%H%M%S')}"
                git("branch", backup)
            if git("reset", "--hard", "--quiet", "@{u}").returncode != 0:
                return False
        message = "nihil-resources could not be fast-forwarded: reset to the remote branch."
        if backup:
            message += f" Previous local commits are kept in branch '{backup}'."
        print(self.formatter.warning(message))
        return True

    def _nihil_resources_pull(self, path: Path, quiet: bool = False, pinned: bool = False) -> int:
        import subprocess

        if not quiet:
            print(self.formatter.info(f"git -C {path} pull --ff-only"))
        try:
            with self._loading("Updating nihil-resources..."):
                result = subprocess.run(
                    ["git", "-C", str(path), "pull", "--ff-only", "--quiet"],
                    capture_output=True,
                    text=True,
                )
        except FileNotFoundError:
            if not quiet:
                print(self.formatter.error("git is required to update nihil-resources."), file=sys.stderr)
            return 1
        # Commande explicite uniquement : l'auto-update au start ne réécrit jamais le clone.
        if result.returncode != 0 and not quiet and self._resources_reset_to_remote(path):
            result.returncode = 0
        if result.returncode != 0:
            if quiet:
                # Erreur silencieuse (auto-update au start) : on prévient sans bloquer
                print(self.formatter.warning(
                    f"nihil-resources auto-update failed (exit {result.returncode}). Run 'nihil resources update' for details."
                ))
            else:
                print(self.formatter.error(f"git pull failed (exit {result.returncode})."), file=sys.stderr)
                if result.stderr.strip():
                    print(result.stderr.strip(), file=sys.stderr)
                if re.search(r"fast-forward|diverg", result.stderr, re.I):
                    print(self.formatter.warning(
                        "Your local catalog and upstream have diverged (for example after upstream history was rewritten). "
                        f"If you have no local changes to keep: git -C {path} fetch origin && "
                        f"git -C {path} reset --hard @{{upstream}}"
                    ), file=sys.stderr)
            return result.returncode
        # Sans --remote, git se cale sur les commits épinglés par nihil-resources.
        sub_args = ["submodule", "update", "--init", "--recursive"]
        if not pinned:
            sub_args += ["--remote", "--merge"]
        if not quiet:
            print(self.formatter.info(f"git -C {path} {' '.join(sub_args)}"))
        # --quiet masque le détail par submodule (checkout, progression de fetch) :
        # avec des dizaines de submodules, c'est le principal contributeur de bruit.
        with self._loading("Updating nihil-resources submodules..."):
            sub_result = subprocess.run(
                ["git", "-C", str(path), *sub_args, "--quiet"],
                capture_output=True,
                text=True,
            )
        if sub_result.returncode != 0:
            if quiet:
                print(self.formatter.warning(
                    f"nihil-resources submodule update failed (exit {sub_result.returncode})."
                ))
            else:
                print(self.formatter.error(f"submodule update failed (exit {sub_result.returncode})."), file=sys.stderr)
                if sub_result.stderr.strip():
                    print(sub_result.stderr.strip(), file=sys.stderr)
            return sub_result.returncode
        if not quiet:
            print(self.formatter.success("nihil-resources up to date."))
        return 0

    def _cmd_completion(self, args) -> int:
        import shutil
        import subprocess
        shell = args.shell
        tool = shutil.which("register-python-argcomplete")
        if not tool:
            print(
                self.formatter.error(
                    "register-python-argcomplete n'est pas disponible dans le PATH.\n"
                    "Installez argcomplete dans le même environnement que Nihil, "
                    "puis réessayez."
                ),
                file=sys.stderr,
            )
            return 1
        cmd = [tool]
        if shell == "zsh":
            cmd.extend(["--shell", "zsh"])
        cmd.append("nihil")
        try:
            result = subprocess.run(cmd, check=True, capture_output=True, text=True)
            print(result.stdout, end="")
            return 0
        except subprocess.CalledProcessError as e:
            print(self.formatter.error(f"Échec de la génération du script de complétion pour {shell} : {e}"), file=sys.stderr)
            return 1


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    exit_code: int
    try:
        controller = NihilController()
        exit_code = controller.run(argv)
    except KeyboardInterrupt:
        formatter = NihilFormatter()
        print(f"\n\n{formatter.warning('User interruption.')}")
        exit_code = 130
    except NihilError as e:
        formatter = NihilFormatter()
        print(formatter.error(str(e)), file=sys.stderr)
        exit_code = e.exit_code
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        exit_code = 1
    try:
        log_command(argv, exit_code)
    except Exception:
        pass
    return exit_code

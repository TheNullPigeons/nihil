#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Docker management: Nihil images and containers."""

import io
import os
import random
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import docker

from nihil.config import ensure_filesystem, MY_RESOURCES_DIR, NIHIL_RESOURCES_DIR, NIHIL_HOME
from nihil.features.images import (
    DEFAULT_IMAGE,
    AVAILABLE_IMAGES,
    short_image_name as _short_image_name,
)
from nihil.console import NihilFormatter
from nihil.manager.systemd import BOOTSTRAP, BOOTSTRAP_PATH, POSTGRESQL_DROPIN
from nihil.exceptions import (
    DockerUnavailable,
    ImagePullFailed,
    ContainerCreateFailed,
    ContainerStartFailed,
    ContainerStopFailed,
    ContainerRemoveFailed,
    ImageRemoveFailed,
)


VPN_AUTH_PATH = "/tmp/nihil_vpn_auth"
OPENVPN_CONFIG = "/opt/nihil/vpn/client.ovpn"
# wg-quick names the interface after the file: this one comes up as wg0.
WIREGUARD_CONFIG = "/opt/nihil/vpn/wg0.conf"


def is_wireguard_config(path: str) -> bool:
    """WireGuard configs are .conf files; anything else is handed to OpenVPN."""
    return str(path).lower().endswith(".conf")


# wg-quick hands DNS= to resolvconf, which cannot manage Docker's bind-mounted
# /etc/resolv.conf and makes wg-quick tear the tunnel down. So DNS= is stripped
# and applied here, with a backup restored by WIREGUARD_DOWN. Arg: config path.
WIREGUARD_UP = r"""
src="$1"; iface=$(basename "$src" .conf); dir=/tmp/nihil-wg
mkdir -p -m 700 "$dir"
grep -viE '^[[:space:]]*DNS[[:space:]]*=' "$src" > "$dir/$iface.conf" || exit 1
chmod 600 "$dir/$iface.conf"
wg-quick up "$dir/$iface.conf" || exit 1
dns=$(sed -nE 's/^[[:space:]]*DNS[[:space:]]*=[[:space:]]*//Ip' "$src" | tr ',' ' ')
[ -n "$dns" ] || exit 0
[ -f /etc/resolv.conf.nihil-vpn ] || cp /etc/resolv.conf /etc/resolv.conf.nihil-vpn
search=""
for x in $dns; do
    case "$x" in *:*) echo "nameserver $x" ;; *[!0-9.]*) search="$search $x" ;; *) echo "nameserver $x" ;; esac
done > /tmp/nihil-wg/resolv.conf
if [ -n "$search" ]; then echo "search$search" >> /tmp/nihil-wg/resolv.conf; fi
cat /tmp/nihil-wg/resolv.conf > /etc/resolv.conf
"""

WIREGUARD_DOWN = r"""
iface=$(basename "$1" .conf)
ip link show "$iface" >/dev/null 2>&1 && wg-quick down "/tmp/nihil-wg/$iface.conf"
if [ -f /etc/resolv.conf.nihil-vpn ]; then
    cat /etc/resolv.conf.nihil-vpn > /etc/resolv.conf && rm -f /etc/resolv.conf.nihil-vpn
fi
true
"""


class NihilManager:
    DEFAULT_IMAGE = DEFAULT_IMAGE
    AVAILABLE_IMAGES = AVAILABLE_IMAGES

    @classmethod
    def short_image_name(cls, full_tag: str) -> str:
        return _short_image_name(full_tag)


    @staticmethod
    def _env_as_dict(value) -> Dict[str, str]:
        """Normalize an environment value (dict, list of 'K=V' strings, or None) to a dict."""
        if isinstance(value, list):
            return dict(kv.split("=", 1) for kv in value if "=" in kv)
        return dict(value or {})

    def __init__(self):
        ensure_filesystem()
        try:
            self.client = docker.from_env()
            self.client.ping()
            self.formatter = NihilFormatter()
        except docker.errors.DockerException as e:
            raise DockerUnavailable(f"Cannot connect to Docker: {e}")

    def ensure_image_exists(self, image: str = None) -> bool:
        if image is None:
            image = self.DEFAULT_IMAGE
        try:
            self.client.images.get(image)
            return True
        except docker.errors.ImageNotFound:
            print(self.formatter.info(f"Image '{image}' not found locally."))
            print(self.formatter.info(f"Pulling '{image}' from registry..."))
            try:
                self._pull_with_progress(image)
                print(self.formatter.success(f"Image '{image}' pulled successfully."))
                return True
            except docker.errors.APIError as e:
                raise ImagePullFailed(image=image, message=f"Failed to pull image '{image}': {e}")

    def get_image_labels(self, image_or_tag) -> Dict[str, str]:
        """Return the labels of an image (docker.Image object or tag string)."""
        try:
            img = image_or_tag if hasattr(image_or_tag, "attrs") else self.client.images.get(image_or_tag)
            return img.attrs.get("Config", {}).get("Labels") or {}
        except docker.errors.ImageNotFound:
            return {}
        except docker.errors.APIError:
            return {}

    def get_image_version(self, image_or_tag) -> Optional[str]:
        """Return org.nihil.version of the image (None if missing or local)."""
        version = self.get_image_labels(image_or_tag).get("org.nihil.version")
        if not version or version == "local":
            return None
        return version

    @staticmethod
    def _is_stable_version(version: str) -> bool:
        """True if the version looks like a release tag (1.2.3, v1.2.3), False for a moving ref (main, dev, etc.)."""
        v = version[1:] if version.startswith("v") else version
        return bool(v) and v[0].isdigit() and "." in v

    def get_version_label(self, image_or_container, is_current: Optional[bool]) -> Optional[str]:
        """Version label to display (None = display nothing).

        Rules:
        - Stable version (v1.2.3): always displayed, never followed by a short_id.
        - Non-stable version (a branch such as 'main'):
            - is_current=True  -> None (redundant with the 'Current' badge).
            - is_current=False -> 'main @<short_id>' to tell several builds apart.
            - is_current=None  -> 'main @<short_id>' too (to be safe).
        """
        image = getattr(image_or_container, "image", image_or_container)
        version = self.get_image_version(image)
        if not version:
            return None
        if self._is_stable_version(version):
            return version
        if is_current is True:
            return None
        return self.get_image_display_version(image)

    def image_source(self, reference: str, labels: Optional[Dict[str, str]] = None) -> str:
        """Classify a reference independently of the active image registry."""
        repository = reference.split("@", 1)[0].rsplit(":", 1)[0]
        if repository in {tag.rsplit(":", 1)[0] for tag in AVAILABLE_IMAGES.values()}:
            return "upstream"
        if reference.startswith("nihil/"):
            return "local"
        personal_repo = getattr(self, "personal_image_repo", None)
        if personal_repo:
            owner = personal_repo.split("/", 1)[0].lower()
            if repository in {f"ghcr.io/{owner}/{variant}" for variant in AVAILABLE_IMAGES}:
                return "personal"
        if (labels or {}).get("org.nihil.app", "").lower() == "nihil":
            if reference.startswith("ghcr.io/"):
                return "personal"
            return "local"
        return "Unknown"

    def get_image_source(self, image) -> str:
        labels = self.get_image_labels(image)
        sources = {self.image_source(tag, labels) for tag in image.tags or []}
        sources.discard("Unknown")
        # A local snapshot alias does not hide an existing registry reference.
        registry_sources = sources - {"local"}
        return ", ".join(sorted(registry_sources or sources)) or self.image_source("", labels)

    def get_container_source(self, container) -> str:
        reference = container.attrs.get("Config", {}).get("Image", "")
        try:
            labels = self.get_image_labels(container.image)
        except docker.errors.DockerException:
            labels = {}
        return self.image_source(reference, labels)

    def is_container_image_current(self, container) -> Optional[bool]:
        """Compare with the original reference locally; no remote update check."""
        reference = container.attrs.get("Config", {}).get("Image", "")
        # An image ID has no tracked source to compare against.
        if not reference or reference.startswith("sha256:") or (
            len(reference) == 64 and all(c in "0123456789abcdef" for c in reference.lower())
        ):
            return None
        try:
            return container.image.id == self.client.images.get(reference).id
        except (docker.errors.ImageNotFound, docker.errors.APIError):
            return None

    def get_image_display_version(self, image_or_tag) -> Optional[str]:
        """Version to display: adds the short_id when the label is not a stable tag.

        For release tags (v1.2.3), return the version as is because the git tag
        is already unique. For a moving ref (main, dev), add @<short_id>
        to tell successive builds of the same branch apart.
        An upstream :latest reference is displayed as main, even after a promotion from dev.
        """
        version = self.get_image_version(image_or_tag)
        if not version:
            return None
        if self._is_stable_version(version):
            return version
        try:
            img = image_or_tag if hasattr(image_or_tag, "short_id") else self.client.images.get(image_or_tag)
            references = [image_or_tag] if isinstance(image_or_tag, str) else (img.tags or [])
            if any(reference in AVAILABLE_IMAGES.values() for reference in references):
                version = "main"
            short = img.short_id
            if short.startswith("sha256:"):
                short = short[len("sha256:"):]
            return f"{version} @{short}"
        except (docker.errors.ImageNotFound, docker.errors.APIError):
            return version

    def _variant_for_image_tag(self, image_tag: str, labels: Optional[Dict[str, str]] = None) -> Optional[str]:
        """Find the variant ('full', 'ad', ...) from an image tag or its labels."""
        if labels is None:
            labels = {}
        variant = labels.get("org.nihil.variant")
        if variant:
            return variant
        if image_tag.startswith("nihil/"):
            rest = image_tag[len("nihil/"):]
            return rest.partition(":")[0] or None
        repo_in = image_tag.rsplit(":", 1)[0]
        for v, tag in self.AVAILABLE_IMAGES.items():
            if tag.rsplit(":", 1)[0] == repo_in:
                return v
        return None

    def snapshot_local_image_as_version(self, image_tag: str) -> Optional[str]:
        """Before a pull, keep the image as nihil/<variant>:<version>-<image-id>.

        This keeps a named reference to the old version instead of leaving it dangling.
        Return the new tag, or None if there is nothing to do.
        """
        try:
            img = self.client.images.get(image_tag)
        except docker.errors.ImageNotFound:
            return None
        except docker.errors.APIError:
            return None

        labels = self.get_image_labels(img)
        version = self.get_image_version(img)
        if not version:
            return None
        variant = self._variant_for_image_tag(image_tag, labels)
        if not variant:
            return None

        # Sanitize the version for use in a docker tag (alphanum, '.', '-', '_')
        safe_version = "".join(c if (c.isalnum() or c in "._-") else "_" for c in version)
        if not safe_version:
            return None

        image_id = img.short_id.split(":")[-1]
        new_tag_suffix = f"{safe_version}-{image_id}"
        new_tag = f"nihil/{variant}:{new_tag_suffix}"
        if new_tag in (img.tags or []):
            return new_tag
        try:
            img.tag(repository=f"nihil/{variant}", tag=new_tag_suffix)
            return new_tag
        except docker.errors.APIError:
            return None

    def _pull_with_progress(self, image: str) -> Optional[str]:
        # Keep a named reference to the current local image before the pull
        # (otherwise it would become dangling when the :latest tag moves).
        try:
            before = self.client.images.get(image)
        except docker.errors.APIError:
            before = None
        snapshot_tag = self.snapshot_local_image_as_version(image)
        try:
            self._stream_pull(image)
        finally:  # the pull may also fail
            if before is not None and snapshot_tag and snapshot_tag not in (before.tags or []):
                try:
                    if self.client.images.get(image).id == before.id:  # nothing new: no old version to keep
                        self.client.images.remove(snapshot_tag, noprune=True)
                        snapshot_tag = None
                except docker.errors.APIError:
                    pass  # one name too many, the image itself is fine
        return snapshot_tag

    def _stream_pull(self, image: str) -> None:
        from rich.progress import (
            Progress,
            BarColumn,
            DownloadColumn,
            TransferSpeedColumn,
            TimeRemainingColumn,
            TextColumn,
        )
        from rich.console import Console
        from nihil.utils.platform_info import get_image_platform
        console = Console()
        tasks: dict = {}
        totals: dict = {}
        image_platform = get_image_platform()
        with Progress(
            TextColumn("[bold cyan]{task.fields[layer]:<14}[/]"),
            TextColumn("[bold white]{task.fields[status]:<20}[/]"),
            BarColumn(bar_width=30),
            DownloadColumn(),
            TransferSpeedColumn(),
            TimeRemainingColumn(),
            console=console,
            transient=False,
            disable=not console.is_terminal,
        ) as progress:
            pull_options = {"stream": True, "decode": True}
            if image_platform:
                pull_options["platform"] = image_platform
            for event in self.client.api.pull(image, **pull_options):
                layer_id = event.get("id", "")
                status = event.get("status", "")
                detail = event.get("progressDetail") or {}
                current = detail.get("current", 0)
                total = detail.get("total", 0)
                if not layer_id:
                    if status:
                        console.print(f"[dim]{status}[/]")
                    continue
                if not console.is_terminal and status in ("Pull complete", "Already exists"):
                    console.print(f"{layer_id} {status}")  # no live bar without a terminal (nht's Activity)
                if layer_id not in tasks:
                    task_id = progress.add_task(
                        "",
                        layer=layer_id,
                        status=status,
                        total=total or 0,
                        completed=0,
                    )
                    tasks[layer_id] = task_id
                    totals[layer_id] = total
                task_id = tasks[layer_id]
                if total and totals[layer_id] != total:
                    progress.update(task_id, total=total)
                    totals[layer_id] = total
                progress.update(
                    task_id,
                    status=status,
                    completed=current if current else (totals[layer_id] if status in ("Pull complete", "Already exists") else None),
                )

    def get_container(self, name: str):
        try:
            return self.client.containers.get(name)
        except docker.errors.NotFound:
            return None

    def create_container(
        self,
        name: str,
        image: str = None,
        privileged: bool = False,
        volumes: Optional[Dict] = None,
        network_mode: Optional[str] = None,
        workspace: Optional[str] = None,
        vpn: bool = False,
        vpn_config_path: Optional[str] = None,
        enable_x11: bool = False,
        enable_wayland: bool = False,
        disable_my_resources: bool = False,
        my_resources_path: Optional[Path] = None,
        disable_nihil_resources: bool = False,
        nihil_resources_path: Optional[Path] = None,
        browser_ui: bool = False,
        browser_ui_resolution: Optional[str] = None,
        browser_ui_port: Optional[int] = None,
        browser_ui_password: Optional[str] = None,
        environment: Optional[Dict[str, str]] = None,
        systemd: bool = False,
        hostname: Optional[str] = None,
    ):
        if image is None:
            image = self.DEFAULT_IMAGE
        self.ensure_image_exists(image)
        if systemd:
            self.validate_systemd_support(image)
        container_config = {
            "name": name,
            "image": image,
            "detach": True,
            "tty": True,
            "stdin_open": True,
            "privileged": privileged,
            "hostname": hostname or name,
        }
        if volumes is None:
            volumes = {}
        if workspace:
            volumes[workspace] = {"bind": "/workspace", "mode": "rw"}
        if enable_x11:
            from nihil.utils.platform_info import get_host_os, HostOS
            _host_os = get_host_os()
            if _host_os != HostOS.MACOS:
                display = os.environ.get("DISPLAY")
                x11_socket = Path("/tmp/.X11-unix")
                if display and x11_socket.exists():
                    volumes[str(x11_socket)] = {"bind": "/tmp/.X11-unix", "mode": "rw"}
        if enable_wayland:
            wayland_display = os.environ.get("WAYLAND_DISPLAY")
            xdg_runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
            if wayland_display and xdg_runtime_dir:
                wayland_socket = Path(xdg_runtime_dir) / wayland_display
                if wayland_socket.exists():
                    container_runtime_dir = f"/run/user/{os.getuid()}"
                    volumes[str(wayland_socket)] = {
                        "bind": f"{container_runtime_dir}/{wayland_display}",
                        "mode": "rw",
                    }
        if volumes:
            container_config["volumes"] = volumes
        if vpn and network_mode == "host":
            network_mode = "bridge"
        if network_mode:
            container_config["network_mode"] = network_mode
        if vpn and vpn_config_path:
            vpn_file = Path(vpn_config_path).expanduser().resolve()
            if not vpn_file.is_file():
                raise ContainerCreateFailed(
                    name=name,
                    message=f"VPN config is not a file or does not exist: {vpn_file}",
                )
            if "volumes" not in container_config:
                container_config["volumes"] = {}
            wireguard = is_wireguard_config(vpn_file.name)
            target = WIREGUARD_CONFIG if wireguard else OPENVPN_CONFIG
            container_config["volumes"][str(vpn_file)] = {"bind": target, "mode": "ro"}
            container_config["environment"] = self._env_as_dict(container_config.get("environment"))
            container_config["environment"]["NIHIL_VPN"] = "managed"
            if wireguard:
                container_config["environment"]["NIHIL_VPN_TYPE"] = "wireguard"
        if enable_x11:
            from nihil.utils.platform_info import get_host_os, HostOS
            _host_os = get_host_os()
            container_config["environment"] = self._env_as_dict(container_config.get("environment"))
            if _host_os == HostOS.MACOS:
                container_config["environment"]["DISPLAY"] = "host.docker.internal:0"
                container_config["environment"]["NIHIL_X_MODE"] = "xquartz"
            else:
                display = os.environ.get("DISPLAY")
                if display:
                    container_config["environment"]["DISPLAY"] = display
                    session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()
                    wayland_display = os.environ.get("WAYLAND_DISPLAY")
                    if session_type == "wayland" or wayland_display:
                        x_mode = "xwayland"
                    elif session_type == "x11":
                        x_mode = "x11"
                    else:
                        x_mode = "unknown"
                    container_config["environment"]["NIHIL_X_MODE"] = x_mode
                    # xhost +si:localuser:root grants root access without relying on XAUTHORITY
                    # ownership (which would be uid 1000 and cause Firefox/Chromium to refuse).
                    if shutil.which("xhost"):
                        subprocess.run(
                            ["xhost", "+si:localuser:root"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    else:
                        xauth_stable = str(NIHIL_HOME / ".xauth")
                        if self._refresh_xauth(xauth_stable):
                            if "volumes" not in container_config:
                                container_config["volumes"] = {}
                            container_config["volumes"][xauth_stable] = {
                                "bind": xauth_stable,
                                "mode": "ro",
                            }
                            container_config["environment"]["XAUTHORITY"] = xauth_stable
            # Required by Java/Swing and Qt applications when using a forwarded
            # X11 display (Ghidra, for example), especially through XWayland.
            container_config["environment"]["_JAVA_AWT_WM_NONREPARENTING"] = "1"
            container_config["environment"]["QT_X11_NO_MITSHM"] = "1"
        if enable_wayland:
            wayland_display = os.environ.get("WAYLAND_DISPLAY")
            xdg_runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
            if wayland_display and xdg_runtime_dir and (Path(xdg_runtime_dir) / wayland_display).exists():
                container_runtime_dir = f"/run/user/{os.getuid()}"
                container_config["environment"] = self._env_as_dict(container_config.get("environment"))
                container_config["environment"]["XDG_RUNTIME_DIR"] = container_runtime_dir
                container_config["environment"]["WAYLAND_DISPLAY"] = wayland_display
                container_config["environment"]["NIHIL_WAYLAND"] = "1"
        effective_my_resources = my_resources_path if my_resources_path is not None else MY_RESOURCES_DIR
        if not disable_my_resources and effective_my_resources.exists():
            if "volumes" not in container_config:
                container_config["volumes"] = {}
            container_config["volumes"][str(effective_my_resources)] = {
                "bind": "/opt/my-resources",
                "mode": "rw"
            }
        effective_nihil_resources = nihil_resources_path if nihil_resources_path is not None else NIHIL_RESOURCES_DIR
        if not disable_nihil_resources and effective_nihil_resources.exists():
            if "volumes" not in container_config:
                container_config["volumes"] = {}
            container_config["volumes"][str(effective_nihil_resources)] = {
                "bind": "/opt/resources",
                "mode": "ro"
            }
        if vpn and vpn_config_path:
            container_config["cap_add"] = ["NET_ADMIN"]
            container_config["devices"] = ["/dev/net/tun"]
            # wg-quick sets this for full-tunnel configs, but /proc/sys is read-only in a container.
            container_config["sysctls"] = {"net.ipv4.conf.all.src_valid_mark": "1"}
        if browser_ui:
            if browser_ui_port is None:
                used_ports = self.get_used_browser_ui_ports()
                for lo, hi in [(6901, 7000), (7000, 7100)]:
                    candidates = [p for p in range(lo, hi) if p not in used_ports]
                    if candidates:
                        browser_ui_port = random.choice(candidates)
                        break
                else:
                    browser_ui_port = 6901
            container_config["environment"] = self._env_as_dict(container_config.get("environment"))
            container_config["environment"]["NIHIL_BROWSER_UI"] = "1"
            container_config["environment"]["NIHIL_BROWSER_UI_RESOLUTION"] = browser_ui_resolution or "1280x720"
            container_config["environment"]["NIHIL_BROWSER_UI_PORT"] = str(browser_ui_port)
            container_config["environment"]["NIHIL_BROWSER_UI_VNC_PORT"] = str(browser_ui_port - 1000)
            # In "host" network mode the container shares the host's network namespace
            # directly, so whatever address the in-container noVNC proxy binds to is the
            # address it binds to *on the host* too: restrict it to loopback there. In
            # bridge mode, Docker's own port publishing already restricts the host side to
            # 127.0.0.1 (below), and the proxy must stay reachable on the container's own
            # interface for that NAT to work, so it keeps listening on every interface.
            container_config["environment"]["NIHIL_BROWSER_UI_BIND"] = (
                "127.0.0.1" if network_mode == "host" else "0.0.0.0"
            )
            # Keep Java/Qt GUI applications compatible with the browser desktop.
            container_config["environment"]["_JAVA_AWT_WM_NONREPARENTING"] = "1"
            container_config["environment"]["QT_X11_NO_MITSHM"] = "1"
            if browser_ui_password:
                container_config["environment"]["NIHIL_BROWSER_UI_PASSWORD"] = browser_ui_password
            if network_mode not in ("host", "none", "disabled"):
                port_key = f"{browser_ui_port}/tcp"
                host_binding = ("127.0.0.1", browser_ui_port)
                container_config["ports"] = container_config.get("ports") or {}
                container_config["ports"][port_key] = host_binding
        if environment:
            container_config["environment"] = self._env_as_dict(container_config.get("environment"))
            # Merged last: the variables given by the user (--env)
            # take precedence over the ones nihil sets above.
            container_config["environment"].update(environment)
        if systemd:
            self._configure_systemd(container_config)
        from nihil.utils.platform_info import get_image_platform
        image_platform = get_image_platform()
        if image_platform:
            container_config["platform"] = image_platform
        try:
            container = self.client.containers.create(**container_config)
            self._prepare_systemd_container(container, container_config)
            return container
        except docker.errors.APIError as e:
            raise ContainerCreateFailed(name=name, message=f"Container creation error: {e}")

    def validate_systemd_support(self, image: str) -> None:
        """Check before creation, especially before upgrade removes the old container."""
        version = self.client.version()
        if version.get("Os") != "linux" or int(version["Version"].split(".")[0]) < 28:
            raise ContainerCreateFailed(name=image, message="--systemd requires a Linux Docker Engine 28 or newer.")
        if self.client.info().get("CgroupVersion") != "2":
            raise ContainerCreateFailed(name=image, message="--systemd requires cgroup v2.")
        if self.get_image_labels(image).get("org.nihil.systemd") != "1":
            try:
                self.client.containers.run(
                    image, entrypoint="/bin/sh",
                    command=["-c", "test -x /usr/lib/systemd/systemd && test -x /bin/bash && test -x /opt/nihil/runtime/entrypoint.sh"],
                    network_mode="none", remove=True,
                )
            except (docker.errors.ContainerError, docker.errors.APIError) as e:
                raise ContainerCreateFailed(name=image, message="--systemd requires systemd, bash and the Nihil runtime in the image.") from e

    def _configure_systemd(self, container_config: Dict) -> None:
        container_config["command"] = ["systemd"]
        if self.get_image_labels(container_config["image"]).get("org.nihil.systemd") == "1":
            container_config["entrypoint"] = ["/opt/nihil/runtime/entrypoint.sh"]
        else:
            container_config["entrypoint"] = ["/bin/bash", BOOTSTRAP_PATH]
        container_config.setdefault("environment", {})["container"] = "docker"
        security_opt = container_config.setdefault("security_opt", [])
        if "writable-cgroups=true" not in security_opt:
            security_opt.append("writable-cgroups=true")
        container_config["cgroupns"] = "private"
        tmpfs = container_config.setdefault("tmpfs", {})
        # Docker archive uploads must reach /tmp (VPN files and startup scripts).
        for path in ("/run", "/run/lock"):
            tmpfs.setdefault(path, "mode=755")
        container_config["stop_signal"] = "SIGRTMIN+3"

    @staticmethod
    def _prepare_systemd_container(container, container_config: Dict) -> None:
        if container_config.get("command") != ["systemd"]:
            return
        try:
            archive = io.BytesIO()
            files = {}
            if container_config.get("entrypoint") == ["/bin/bash", BOOTSTRAP_PATH]:
                files[BOOTSTRAP_PATH.lstrip("/")] = BOOTSTRAP
            caps = container_config.get("cap_add", [])
            if not container_config.get("privileged") and not any(cap in caps for cap in ("SYS_ADMIN", "CAP_SYS_ADMIN")):
                try:
                    stream, _ = container.get_archive("/usr/lib/systemd/system/postgresql.service")
                    b"".join(stream)
                except docker.errors.NotFound:
                    pass
                else:
                    files["etc/systemd/system/postgresql.service.d/20-nihil-container.conf"] = POSTGRESQL_DROPIN
            if not files:
                return
            with tarfile.open(fileobj=archive, mode="w") as tar:
                for path, text in files.items():
                    content = text.encode("utf-8")
                    info = tarfile.TarInfo(path)
                    info.size = len(content)
                    info.mode = 0o644
                    tar.addfile(info, io.BytesIO(content))
            if not container.put_archive("/", archive.getvalue()):
                raise RuntimeError("Docker rejected the systemd bootstrap archive")
        except Exception as e:
            container.remove(force=True)
            raise ContainerCreateFailed(name=container_config["name"], message=f"Could not prepare systemd: {e}") from e

    def _refresh_xauth(self, dest: str) -> bool:
        xauth = os.environ.get("XAUTHORITY") or str(Path.home() / ".Xauthority")
        xauth_path = Path(xauth).expanduser()
        if not xauth_path.is_file():
            return False
        shutil.copy2(str(xauth_path), dest)
        return True

    def _hosts_backup_path(self, container) -> Path:
        return NIHIL_HOME / "state" / getattr(container, "name", "<unknown>") / "hosts.tar"

    def _backup_hosts(self, container) -> None:
        """Save /etc/hosts before a stop, because Docker regenerates it at each start
        and would otherwise overwrite the entries added by hand in the container."""
        tar_bytes = self.extract_container_data(container, ["/etc/hosts"]).get("/etc/hosts")
        if not tar_bytes:
            return
        backup_path = self._hosts_backup_path(container)
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_bytes(tar_bytes)

    def _restore_hosts_backup(self, container) -> None:
        backup_path = self._hosts_backup_path(container)
        if not backup_path.is_file():
            return
        self.restore_container_data(container, {"/etc/hosts": backup_path.read_bytes()})

    def start_container(self, container) -> bool:
        env_list = container.attrs.get("Config", {}).get("Env") or []
        env_dict = dict(kv.split("=", 1) for kv in env_list if "=" in kv)
        xauth_stable = str(NIHIL_HOME / ".xauth")
        uses_nihil_xauth = any(e == f"XAUTHORITY={xauth_stable}" for e in env_list)
        if uses_nihil_xauth:
            self._refresh_xauth(xauth_stable)
        if "DISPLAY" in env_dict and shutil.which("xhost"):
            subprocess.run(
                ["xhost", "+si:localuser:root"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        try:
            container.start()
            if container.attrs.get("Config", {}).get("Cmd") == ["systemd"]:
                for _ in range(20):
                    code, output = container.exec_run(["systemctl", "start", "nihil-boot.service"])
                    if code == 0:
                        break
                    if b"Failed to connect" not in output and b"Failed to open" not in output:
                        raise ContainerStartFailed(name=container.name, message=output.decode("utf-8", errors="replace"))
                    time.sleep(0.25)
                else:
                    raise ContainerStartFailed(name=container.name, message=output.decode("utf-8", errors="replace"))
            self._restore_hosts_backup(container)
            return True
        except docker.errors.APIError as e:
            raise ContainerStartFailed(name=getattr(container, "name", "<unknown>"), message=f"Start error: {e}")

    def stop_container(self, container, timeout: int = 10) -> bool:
        self._backup_hosts(container)
        try:
            container.stop(timeout=timeout)
            return True
        except docker.errors.APIError as e:
            raise ContainerStopFailed(name=getattr(container, "name", "<unknown>"), message=f"Stop error: {e}")

    def remove_container(self, container, force: bool = False) -> bool:
        name = getattr(container, "name", None)
        try:
            container.remove(force=force)
            if name:
                shutil.rmtree(NIHIL_HOME / "state" / name, ignore_errors=True)
            return True
        except docker.errors.APIError as e:
            raise ContainerRemoveFailed(name=getattr(container, "name", "<unknown>"), message=f"Remove error: {e}")

    def get_container_workspace_path(self, container) -> Optional[str]:
        """Return the host path bind-mounted as /workspace in this container, if any."""
        for mount in container.attrs.get("Mounts") or []:
            if mount.get("Type") == "bind" and mount.get("Destination") == "/workspace":
                return mount.get("Source")
        return None

    def empty_directory_as_root(self, path: str) -> None:
        """Delete everything inside a host directory from a throwaway container. Files written from
        inside a container belong to root on the host, so the user cannot remove them without sudo.
        The caller must have checked that path is a workspace nihil created."""
        images = self.list_images()
        if not images:
            raise RuntimeError("no local Nihil image to run the cleanup from")
        self.client.containers.run(
            images[0].id, entrypoint="/bin/sh", command=["-c", "find /wipe -mindepth 1 -delete"],
            volumes={path: {"bind": "/wipe", "mode": "rw"}}, network_mode="none", remove=True,
        )

    def get_workspace_refs(self) -> Tuple[Set[str], Set[str]]:
        """Names of all Docker containers, and every host path bind-mounted as /workspace.
        Docker errors propagate on purpose: an empty answer would make every workspace look orphaned."""
        names: Set[str] = set()
        paths: Set[str] = set()
        for container in self.client.containers.list(all=True):
            names.add(container.name)
            path = self.get_container_workspace_path(container)
            if path:
                paths.add(path)
        return names, paths

    def get_used_browser_ui_ports(self) -> Set[int]:
        used: Set[int] = set()
        for c in self.list_containers(all=True):
            env_list = c.attrs.get("Config", {}).get("Env") or []
            for kv in env_list:
                if kv.startswith("NIHIL_BROWSER_UI_PORT="):
                    try:
                        used.add(int(kv.split("=", 1)[1]))
                    except ValueError:
                        pass
                    break
        return used

    def list_containers(self, all: bool = True) -> List:
        try:
            return [container for container in self.client.containers.list(all=all)
                    if self.get_container_source(container) != "Unknown"]
        except docker.errors.APIError as e:
            print(f"Error retrieving containers: {e}", file=sys.stderr)
            return []

    def remove_unused_image(self, image_id: str) -> None:
        """Remove an unused image and its references without forced deletion."""
        def check_usage():
            usage = self.get_image_usage()
            if usage is None:
                raise RuntimeError("Cannot verify image usage. Removal stopped.")
            if usage.get(image_id):
                raise RuntimeError(f"it is used by {', '.join(usage[image_id])}. Remove these containers first with 'nihil remove'.")

        check_usage()
        try:
            self.client.images.remove(image_id, force=False, noprune=True)
            return
        except docker.errors.APIError as exc:
            if exc.status_code != 409:
                raise
            img = self.client.images.get(image_id)
            references = list(dict.fromkeys(
                (img.attrs.get("RepoTags") or []) + (img.attrs.get("RepoDigests") or [])
            ))
            if len(references) < 2:
                raise

        for reference in references:
            check_usage()
            try:
                referenced_image = self.client.images.get(reference)
            except docker.errors.ImageNotFound:
                continue
            if referenced_image.id != image_id:
                raise RuntimeError(f"Reference {reference} changed. Removal stopped.")
            self.client.images.remove(reference, force=False, noprune=True)
        try:
            self.client.images.get(image_id)
        except docker.errors.ImageNotFound:
            return
        check_usage()
        self.client.images.remove(image_id, force=False, noprune=True)

    def get_image_usage(self) -> Optional[Dict[str, List[str]]]:
        """Map exact image IDs to all containers, including stopped containers.

        None means Docker could not supply a complete inventory.
        """
        try:
            usage: Dict[str, List[str]] = {}
            for container in self.client.containers.list(all=True):
                image_id = container.attrs.get("Image")
                if not image_id:
                    return None
                usage.setdefault(image_id, []).append(container.name)
            return {image_id: sorted(names) for image_id, names in usage.items()}
        except docker.errors.APIError:
            return None

    def list_images(self) -> List:
        try:
            return [image for image in self.client.images.list()
                    if self.get_image_source(image) != "Unknown"]
        except docker.errors.APIError as e:
            print(f"Error retrieving images: {e}", file=sys.stderr)
            return []

    def list_local_variants(self) -> Dict[str, str]:
        """Return the local builds nihil/<variant>:local as {variant: tag}."""
        local: Dict[str, str] = {}
        try:
            for img in self.client.images.list():
                for tag in (img.tags or []):
                    if tag.startswith("nihil/") and tag.endswith(":local"):
                        variant = tag[len("nihil/"):-len(":local")]
                        local[variant] = tag
        except docker.errors.APIError:
            pass
        return local

    def resolve_image_tag(self, image_arg: str) -> Optional[str]:
        """Resolve a variant name to a Docker tag (registry or local build)."""
        if image_arg in self.AVAILABLE_IMAGES:
            return self.AVAILABLE_IMAGES[image_arg]
        local_tag = f"nihil/{image_arg}:local"
        try:
            self.client.images.get(local_tag)
            return local_tag
        except docker.errors.ImageNotFound:
            pass
        return None

    def get_tools_manifest(self, image_tag: str) -> Optional[Dict]:
        """Extract tools.json from a nihil image."""
        import json
        try:
            container = self.client.containers.create(image_tag, command="true")
            try:
                bits, _ = container.get_archive("/opt/nihil/build/config/tools.json")
                buf = io.BytesIO()
                for chunk in bits:
                    buf.write(chunk)
                buf.seek(0)
                with tarfile.open(fileobj=buf, mode="r") as tar:
                    member = tar.getmembers()[0]
                    f = tar.extractfile(member)
                    if f:
                        return json.loads(f.read().decode("utf-8"))
            finally:
                container.remove(force=True)
        except Exception as e:
            print(f"Warning: could not read tools manifest from '{image_tag}': {e}", file=sys.stderr)
            return None

    def get_image_info(self, image_tag: str) -> Optional[Dict]:
        try:
            img = self.client.images.get(image_tag)
            size = img.attrs.get("Size", 0)
            return {"size_bytes": size, "id": img.short_id}
        except docker.errors.ImageNotFound:
            return None

    def container_has_tun(self, container) -> bool:
        try:
            exit_code, _ = container.exec_run("test -c /dev/net/tun")
            return exit_code == 0
        except Exception:
            return False

    def stop_vpn(self, container) -> None:
        """Bring down every tunnel nihil may have started, so only one VPN runs at a time."""
        container.exec_run(["killall", "openvpn"])
        for config in (WIREGUARD_CONFIG, "/tmp/nihil_vpn.conf"):
            container.exec_run(["sh", "-c", WIREGUARD_DOWN, "sh", config])

    def managed_vpn_config(self, container) -> str:
        """Path of the VPN config nihil mounted when the container was created."""
        env = container.attrs.get("Config", {}).get("Env") or []
        return WIREGUARD_CONFIG if "NIHIL_VPN_TYPE=wireguard" in env else OPENVPN_CONFIG

    def start_vpn(self, container, config_path: str = OPENVPN_CONFIG,
                  auth: Optional[Tuple[str, str]] = None) -> bool:
        """Start the VPN inside the container and wait for the tunnel.

        auth is a (user, password) pair passed to OpenVPN with --auth-user-pass.
        """
        env = container.attrs.get("Config", {}).get("Env") or []
        # Legacy entrypoints still own startup, even when their setup is slow.
        if "NIHIL_VPN=1" in env and config_path == OPENVPN_CONFIG:
            return self.wait_for_vpn(container)
        container.exec_run(["mkdir", "-p", "/var/log/nihil"])
        if is_wireguard_config(config_path):
            exit_code, _ = container.exec_run(
                ["sh", "-c", "{" + WIREGUARD_UP + "} >>/var/log/nihil/vpn.log 2>&1", "sh", config_path])
            # wg-quick is synchronous: a failure is final, no point waiting.
            return exit_code == 0 and self.wait_for_vpn(container, interface=Path(config_path).stem)
        command = ["openvpn", "--log-append", "/var/log/nihil/vpn.log", "--config", config_path]
        if auth:
            user, password = auth
            data = f"{user}\n{password}\n".encode()
            info = tarfile.TarInfo(VPN_AUTH_PATH.rsplit("/", 1)[1])
            info.size, info.mode = len(data), 0o600
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tar:
                tar.addfile(info, io.BytesIO(data))
            container.put_archive("/tmp", buf.getvalue())
            command += ["--auth-user-pass", VPN_AUTH_PATH]
        container.exec_run(command, detach=True)
        connected = self.wait_for_vpn(container, process="openvpn")
        if auth and connected:
            # OpenVPN keeps the credentials in memory once read, unless the profile says auth-nocache.
            container.exec_run(["sh", "-c", f'grep -qs "^[[:space:]]*auth-nocache" "$1" || rm -f {VPN_AUTH_PATH}',
                                "sh", config_path])
        return connected

    def _running_vpn_config(self, container) -> Optional[str]:
        """Return the config path of the VPN running in the container (OpenVPN or WireGuard), if any."""
        try:
            exit_code, output = container.exec_run(["pgrep", "-a", "-x", "openvpn"])
            if exit_code == 0 and output:
                for line in output.decode("utf-8", errors="replace").splitlines():
                    args = line.split()
                    if "--config" in args[:-1]:
                        return args[args.index("--config") + 1]
            for config in (WIREGUARD_CONFIG, "/tmp/nihil_vpn.conf"):
                if container.exec_run(["ip", "link", "show", Path(config).stem])[0] == 0:
                    return config
        except Exception:
            return None
        return None

    def _container_file_digest(self, container, path: str) -> Optional[str]:
        try:
            exit_code, output = container.exec_run(["sha256sum", path])
        except Exception:
            return None
        if exit_code != 0 or not output:
            return None
        return output.decode("utf-8", errors="replace").split()[0]

    def find_vpn_conflicts(self, container, config_path: str) -> List[str]:
        """Names of other running containers whose OpenVPN uses the same config.

        VPN servers usually allow one session per identity, so two tunnels with
        the same config kick each other off until ping-restart fires.
        """
        digest = self._container_file_digest(container, config_path)
        if not digest:
            return []
        return [name for name, other_digest in self.running_vpn_sessions(exclude_id=container.id)
                if other_digest == digest]

    def running_vpn_sessions(self, exclude_id: Optional[str] = None) -> List[Tuple[str, str]]:
        """(container name, config digest) for each running container with an active OpenVPN."""
        sessions = []
        for container in self.list_containers(all=False):
            if container.id == exclude_id:
                continue
            devices = (container.attrs.get("HostConfig") or {}).get("Devices") or []
            if not any(d.get("PathOnHost") == "/dev/net/tun" for d in devices):
                continue
            config = self._running_vpn_config(container)
            digest = self._container_file_digest(container, config) if config else None
            if digest:
                sessions.append((container.name, digest))
        return sessions

    def wait_for_vpn(self, container, timeout: int = 30, interface: Optional[str] = None,
                     process: Optional[str] = None) -> bool:
        """Wait for the VPN interface (tun0, or the managed WireGuard one) to come up.

        With process, give up as soon as that process is gone (bad credentials, bad config).
        """
        if interface is None:
            config = self.managed_vpn_config(container)
            interface = Path(config).stem if is_wireguard_config(config) else "tun0"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                exit_code, _ = container.exec_run(
                    ["sh", "-c", 'ip link show "$1" 2>/dev/null | grep -q UP', "sh", interface]
                )
                if exit_code == 0:
                    return True
                if process and container.exec_run(["pgrep", "-x", process])[0] != 0:
                    return False
            except Exception:
                pass
            time.sleep(1)
        return False

    def vpn_log_tail(self, container, lines: int = 5) -> str:
        try:
            exit_code, output = container.exec_run(["tail", "-n", str(lines), "/var/log/nihil/vpn.log"])
        except Exception:
            return ""
        return output.decode("utf-8", errors="replace").strip() if exit_code == 0 and output else ""

    def run_user_setup_script(self, container) -> Optional[str]:
        """Run /opt/my-resources/setup/load_user_setup.sh in the container.

        Return the output (stdout+stderr) if the script exists, None otherwise.
        Raise an exception if the script exists but fails (exit code != 0).
        """
        script = "/opt/my-resources/setup/load_user_setup.sh"
        try:
            exit_code, _ = container.exec_run(f"test -f {script}")
            if exit_code != 0:
                return None
            exit_code, output = container.exec_run(
                ["bash", script], stdout=True, stderr=True
            )
            decoded = output.decode("utf-8", errors="replace").strip() if output else ""
            if exit_code != 0:
                raise RuntimeError(decoded or f"script exited with code {exit_code}")
            return decoded
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(str(e)) from e

    def run_startup_script(self, container, script: Path) -> Optional[str]:
        """Copy and run a selected startup script from the host."""
        try:
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode="w") as tar:
                tar.add(script, arcname=script.name)
            container.put_archive("/tmp", archive.getvalue())
            target = f"/tmp/{script.name}"
            exit_code, output = container.exec_run(["bash", target], stdout=True, stderr=True)
            decoded = output.decode("utf-8", errors="replace").strip() if output else ""
            if exit_code != 0:
                raise RuntimeError(decoded or f"script exited with code {exit_code}")
            return decoded
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(str(e)) from e

    def copy_file_into_container(self, container, host_path: str, container_path: str) -> bool:
        try:
            path = Path(host_path).expanduser().resolve()
            if not path.is_file():
                return False
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tar:
                tar.add(path, arcname=Path(container_path).name)
            buf.seek(0)
            parent = str(Path(container_path).parent)
            container.put_archive(parent, buf.getvalue())
            return True
        except Exception as e:
            print(f"Warning: could not copy file into container: {e}", file=sys.stderr)
            return False

    def exec_in_container(
        self,
        container,
        command: str | list[str] = "zsh",
        environment: Optional[Dict[str, str]] = None,
    ):
        import shlex
        import signal
        container_id = container.id
        cmd_args = command if isinstance(command, list) else shlex.split(command)
        exec_mode = "-it" if sys.stdin.isatty() and sys.stdout.isatty() else "-i"
        env_args = [arg for key, value in (environment or {}).items() for arg in ("-e", f"{key}={value}")]
        full_command = ["docker", "exec", exec_mode, *env_args, container_id] + cmd_args
        old = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            subprocess.run(full_command)
        finally:
            signal.signal(signal.SIGINT, old)

    def check_image_update(self, image_tag: str) -> Optional[bool]:
        """Return True if an update is available, False if up to date, None if the check failed."""
        import json
        import ssl
        import urllib.request

        try:
            if "/" not in image_tag:
                return None
            registry, rest = image_tag.split("/", 1)
            repo, tag = rest.rsplit(":", 1) if ":" in rest else (rest, "latest")

            # Local digest
            try:
                local_img = self.client.images.get(image_tag)
                local_digest = None
                for d in local_img.attrs.get("RepoDigests", []):
                    if "@" in d and repo in d:
                        local_digest = d.split("@", 1)[1]
                        break
            except Exception:
                return None

            if not local_digest:
                return None

            ctx = ssl.create_default_context()

            # Anonymous GHCR token
            token_url = f"https://{registry}/token?scope=repository:{repo}:pull"
            with urllib.request.urlopen(urllib.request.Request(token_url), timeout=5, context=ctx) as resp:
                token = json.loads(resp.read()).get("token", "")

            # Remote digest from the manifest
            manifest_url = f"https://{registry}/v2/{repo}/manifests/{tag}"
            req = urllib.request.Request(manifest_url)
            req.add_header("Authorization", f"Bearer {token}")
            req.add_header("Accept", "application/vnd.oci.image.index.v1+json")
            with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
                remote_digest = resp.headers.get("Docker-Content-Digest", "")

            if not remote_digest:
                return None

            return local_digest != remote_digest

        except Exception:
            return None

    def check_image_available(self, image_tag: str) -> Optional[bool]:
        """Check that a tag exists in the registry without downloading the image.

        The request only fetches the Docker/OCI manifest. It returns
        ``True`` if the tag exists, ``False`` on a 404 and ``None`` if the
        registry is unreachable or asks for an unknown authentication.
        """
        import json
        import ssl
        import urllib.error
        import urllib.request

        try:
            if "/" not in image_tag:
                return None
            registry, rest = image_tag.split("/", 1)
            repo, tag = rest.rsplit(":", 1) if ":" in rest else (rest, "latest")
            ctx = ssl.create_default_context()
            token_url = f"https://{registry}/token?scope=repository:{repo}:pull"
            with urllib.request.urlopen(token_url, timeout=5, context=ctx) as resp:
                token = json.loads(resp.read()).get("token", "")

            manifest_url = f"https://{registry}/v2/{repo}/manifests/{tag}"
            request = urllib.request.Request(manifest_url, method="HEAD")
            request.add_header("Authorization", f"Bearer {token}")
            request.add_header(
                "Accept",
                ", ".join((
                    "application/vnd.oci.image.index.v1+json",
                    "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.docker.distribution.manifest.v2+json",
                )),
            )
            with urllib.request.urlopen(request, timeout=5, context=ctx):
                return True
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            return None
        except Exception:
            return None

    def snapshot_container_config(self, container) -> Dict:
        """Extract the full configuration of a container to recreate it identically."""
        attrs = container.attrs
        host_config = attrs.get("HostConfig") or {}
        config = attrs.get("Config") or {}

        # Image
        image_tag = container.image.tags[0] if container.image.tags else config.get("Image", self.DEFAULT_IMAGE)

        # Volumes / mounts
        volumes: Dict = {}
        for mount in attrs.get("Mounts") or []:
            if mount.get("Type") == "bind":
                src = mount.get("Source", "")
                dst = mount.get("Destination", "")
                mode = mount.get("Mode", "rw") or "rw"
                if src and dst:
                    volumes[src] = {"bind": dst, "mode": mode}

        # Env: Config.Env also holds the image's own ENV. Copying it would pin the old image's
        # values (PATH first) over the new image's, so keep only what was set on the container.
        image_env = (getattr(container.image, "attrs", None) or {}).get("Config", {}).get("Env") or []
        env_list = config.get("Env") or []
        environment: Dict = {}
        for kv in env_list:
            if "=" in kv and kv not in image_env:
                k, v = kv.split("=", 1)
                # PATH is the image's alone; containers upgraded before this fix carry a stale copy.
                if k != "PATH":
                    environment[k] = v

        # Ports
        port_bindings = host_config.get("PortBindings") or {}
        ports: Dict = {}
        for container_port, bindings in port_bindings.items():
            if bindings:
                binding = bindings[0]
                host_ip = binding.get("HostIp", "127.0.0.1") or "127.0.0.1"
                host_port = int(binding.get("HostPort", 0))
                ports[container_port] = (host_ip, host_port)

        # Devices
        devices = [d.get("PathOnHost") for d in (host_config.get("Devices") or []) if d.get("PathOnHost")]

        return {
            "name": container.name,
            "image": image_tag,
            "privileged": bool(host_config.get("Privileged")),
            "network_mode": host_config.get("NetworkMode") or "host",
            "volumes": volumes,
            "environment": environment,
            "ports": ports,
            "cap_add": host_config.get("CapAdd") or [],
            "devices": devices,
            "hostname": config.get("Hostname") or container.name,
            "systemd": config.get("Cmd") == ["systemd"],
            "command": config.get("Cmd"),
            "entrypoint": config.get("Entrypoint"),
            "stop_signal": config.get("StopSignal"),
            "security_opt": host_config.get("SecurityOpt"),
            "tmpfs": host_config.get("Tmpfs"),
            "cgroupns": host_config.get("CgroupnsMode"),
            "sysctls": host_config.get("Sysctls"),
        }

    def refresh_display_forwarding(
        self,
        snapshot: Dict,
        *,
        enable_x11: bool,
        enable_wayland: bool,
    ) -> bool:
        """Apply the host's current display forwarding settings to an upgrade snapshot.

        Display sockets are ephemeral host resources.  Keeping their old bind mounts
        during an upgrade means containers created before Wayland support can never
        receive it.  The remaining volumes and user-provided environment stay intact.
        """
        volumes = snapshot.setdefault("volumes", {})
        environment = snapshot["environment"] = self._env_as_dict(snapshot.setdefault("environment", {}))

        before_volumes = dict(volumes)
        before_environment = dict(environment)
        previous_xauthority = environment.get("XAUTHORITY")

        for source, mount in list(volumes.items()):
            destination = mount.get("bind", "")
            if destination == "/tmp/.X11-unix" or Path(destination).name.startswith("wayland-"):
                volumes.pop(source, None)
        if previous_xauthority:
            volumes.pop(previous_xauthority, None)

        for key in (
            "DISPLAY",
            "NIHIL_X_MODE",
            "XAUTHORITY",
            "_JAVA_AWT_WM_NONREPARENTING",
            "QT_X11_NO_MITSHM",
            "XDG_RUNTIME_DIR",
            "WAYLAND_DISPLAY",
            "NIHIL_WAYLAND",
        ):
            environment.pop(key, None)

        from nihil.utils.platform_info import get_host_os, HostOS

        host_os = get_host_os()
        if enable_x11:
            if host_os == HostOS.MACOS:
                environment["DISPLAY"] = "host.docker.internal:0"
                environment["NIHIL_X_MODE"] = "xquartz"
            else:
                display = os.environ.get("DISPLAY")
                x11_socket = Path("/tmp/.X11-unix")
                if display and x11_socket.exists():
                    volumes[str(x11_socket)] = {"bind": "/tmp/.X11-unix", "mode": "rw"}
                    environment["DISPLAY"] = display
                    session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()
                    environment["NIHIL_X_MODE"] = (
                        "xwayland" if session_type == "wayland" or os.environ.get("WAYLAND_DISPLAY")
                        else "x11" if session_type == "x11" else "unknown"
                    )
                    if shutil.which("xhost"):
                        subprocess.run(
                            ["xhost", "+si:localuser:root"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                    else:
                        xauth_stable = str(NIHIL_HOME / ".xauth")
                        if self._refresh_xauth(xauth_stable):
                            volumes[xauth_stable] = {"bind": xauth_stable, "mode": "ro"}
                            environment["XAUTHORITY"] = xauth_stable
            environment["_JAVA_AWT_WM_NONREPARENTING"] = "1"
            environment["QT_X11_NO_MITSHM"] = "1"

        if enable_wayland:
            wayland_display = os.environ.get("WAYLAND_DISPLAY")
            xdg_runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
            if wayland_display and xdg_runtime_dir:
                wayland_socket = Path(xdg_runtime_dir) / wayland_display
                if wayland_socket.exists():
                    container_runtime_dir = f"/run/user/{os.getuid()}"
                    volumes[str(wayland_socket)] = {
                        "bind": f"{container_runtime_dir}/{wayland_display}",
                        "mode": "rw",
                    }
                    environment["XDG_RUNTIME_DIR"] = container_runtime_dir
                    environment["WAYLAND_DISPLAY"] = wayland_display
                    environment["NIHIL_WAYLAND"] = "1"

        return volumes != before_volumes or environment != before_environment

    def recreate_container(self, snapshot: Dict):
        """Recreate a container from a configuration snapshot."""
        container_config = {
            "name": snapshot["name"],
            "image": snapshot["image"],
            "detach": True,
            "tty": True,
            "stdin_open": True,
            "privileged": snapshot["privileged"],
            "hostname": snapshot.get("hostname", snapshot["name"]),
        }
        if snapshot["volumes"]:
            container_config["volumes"] = snapshot["volumes"]
        environment = self._env_as_dict(snapshot.get("environment"))
        if environment.get("NIHIL_VPN") in ("1", "managed") and snapshot.get("network_mode") == "host":
            snapshot["network_mode"] = "bridge"
        if snapshot["network_mode"]:
            container_config["network_mode"] = snapshot["network_mode"]
        if environment:
            container_config["environment"] = environment
        if snapshot["ports"]:
            container_config["ports"] = snapshot["ports"]
        if snapshot["cap_add"]:
            container_config["cap_add"] = snapshot["cap_add"]
        if snapshot["devices"]:
            container_config["devices"] = snapshot["devices"]
        for key in ("command", "entrypoint", "stop_signal", "security_opt", "tmpfs", "cgroupns", "sysctls"):
            if snapshot.get(key) is not None:
                container_config[key] = snapshot[key]
        if snapshot.get("systemd"):
            self.validate_systemd_support(snapshot["image"])
            self._configure_systemd(container_config)
        try:
            container = self.client.containers.create(**container_config)
            self._prepare_systemd_container(container, container_config)
            return container
        except docker.errors.APIError as e:
            raise ContainerCreateFailed(name=snapshot["name"], message=f"Container recreation error: {e}")

    def extract_container_data(self, container, paths: list[str]) -> dict:
        """Get a tar archive of each given path from the container (if it exists)."""
        data = {}
        for path in paths:
            try:
                stream, _ = container.get_archive(path)
                data[path] = b"".join(chunk for chunk in stream)
            except Exception:
                pass  # The file or folder does not exist: ignore it
        return data

    @staticmethod
    def _merge_zsh_history(saved_tar: bytes, image_tar: bytes) -> bytes:
        """Put the commands that only the image has before the saved history, which is kept as is."""
        import io
        import re
        import tarfile

        def read(archive):
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r") as tar:
                member = tar.getmembers()[0]
                return member, tar.extractfile(member).read()

        def entries(content):
            # A line ending with a backslash continues on the next one.
            for entry in re.findall(rb"(?:[^\n]*\\\n)*[^\n]*\n?", content):
                if entry.strip():
                    entry = entry.rstrip(b"\n")
                    yield re.sub(rb"^: \d+:\d+;", b"", entry), entry

        member, saved = read(saved_tar)
        known = {command for command, _ in entries(saved)}
        missing = [entry + b"\n" for command, entry in entries(read(image_tar)[1]) if command not in known]
        merged = b"".join(missing) + saved
        member.size = len(merged)
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w") as tar:
            tar.addfile(member, io.BytesIO(merged))
        return output.getvalue()

    def restore_container_data(self, container, data: dict):
        """Put the saved tar archives back into the new container."""
        import os
        for path, tar_bytes in data.items():
            parent_dir = os.path.dirname(path)
            if path == "/root/.zsh_history":
                image_tar = self.extract_container_data(container, [path]).get(path)
                if image_tar:
                    try:
                        tar_bytes = self._merge_zsh_history(tar_bytes, image_tar)
                    except Exception as e:
                        print(f"Warning: could not add the new history commands of the image: {e}", file=sys.stderr)
            try:
                self.exec_in_container(container, f"mkdir -p \"{parent_dir}\"")
                if path in ["/etc/hosts", "/etc/resolv.conf"]:
                    import tarfile
                    import io
                    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r") as tar:
                        members = tar.getmembers()
                        if members:
                            filename = members[0].name
                            container.put_archive("/tmp", tar_bytes)
                            self.exec_in_container(container, f"sh -c 'cat \"/tmp/{filename}\" > \"{path}\"'")
                else:
                    container.put_archive(parent_dir, tar_bytes)
            except Exception as e:
                print(f"Warning: could not restore '{path}': {e}", file=sys.stderr)




    def remove_image(self, image: str, force: bool = False) -> bool:
        try:
            try:
                img_obj = self.client.images.get(image)
                image_id = img_obj.id
            except docker.errors.ImageNotFound:
                raise ImageRemoveFailed(image=image, message=f"Image '{image}' not found locally.")
            if force:
                self.client.images.remove(image=image_id, force=True, noprune=False)
            else:  # Docker refuses an ID with references in two repositories, which snapshots have
                self.remove_unused_image(image_id)
            return True
        except RuntimeError as e:
            raise ImageRemoveFailed(image=image, message=f"Could not remove image '{image}': {e}")
        except docker.errors.APIError as e:
            if e.response.status_code == 409:
                raise ImageRemoveFailed(
                    image=image,
                    message=f"Docker refused to remove image '{image}': {e.explanation or e}"
                )
            elif e.response.status_code == 404:
                raise ImageRemoveFailed(image=image, message=f"Image '{image}' not found.")
            else:
                # Any other Docker error (daemon busy, permission, disk) must
                # surface instead of silently returning None.
                raise ImageRemoveFailed(image=image, message=f"Could not remove image '{image}': {e}")

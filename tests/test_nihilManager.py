#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for nihilManager.py"""

import pytest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch, call
import docker.errors

from nihil.manager import NihilManager
from nihil.config import ensure_filesystem
from nihil.exceptions import (
    DockerUnavailable,
    ImagePullFailed,
    ContainerCreateFailed,
    ContainerStartFailed,
    ContainerStopFailed,
    ContainerRemoveFailed,
)


class TestNihilManager:
    """Tests for the NihilManager class"""
    
    def test_init_success(self, mock_docker_client):
        """Initialization succeeds when Docker is available"""
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                assert manager.client == mock_docker_client
                mock_docker_client.ping.assert_called_once()
    
    def test_init_docker_unavailable(self, mock_docker_client):
        """Initialization fails when Docker is unavailable"""
        mock_docker_client.ping.side_effect = docker.errors.DockerException("Connection refused")
        
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                with pytest.raises(DockerUnavailable):
                    NihilManager()

    @pytest.mark.parametrize(("is_tty", "expected_mode"), [(True, "-it"), (False, "-i")])
    def test_exec_in_container_adapts_to_terminal(self, is_tty, expected_mode):
        """Use a TTY only when both standard streams provide one."""
        manager = object.__new__(NihilManager)
        stdin = MagicMock()
        stdout = MagicMock()
        stdin.isatty.return_value = is_tty
        stdout.isatty.return_value = is_tty

        with (
            patch("nihil.manager.manager.sys.stdin", stdin),
            patch("nihil.manager.manager.sys.stdout", stdout),
            patch("nihil.manager.manager.subprocess.run") as run,
            patch("signal.signal"),
        ):
            manager.exec_in_container(SimpleNamespace(id="container-id"), "nmap -V")

        run.assert_called_once_with(
            ["docker", "exec", expected_mode, "container-id", "nmap", "-V"]
        )

    def test_exec_in_container_preserves_argument_boundaries(self):
        """Pass quoted scripts to Docker without joining and reparsing them."""
        manager = object.__new__(NihilManager)
        command = ["bash", "-c", "for item in 1 2; do echo \"$item -> ok\"; done"]

        with (
            patch("nihil.manager.manager.sys.stdin.isatty", return_value=False),
            patch("nihil.manager.manager.subprocess.run") as run,
            patch("signal.signal"),
        ):
            manager.exec_in_container(SimpleNamespace(id="container-id"), command)

        run.assert_called_once_with(
            ["docker", "exec", "-i", "container-id", *command]
        )
    
    def test_exec_in_container_passes_environment(self):
        """Forward per-command environment variables to docker exec."""
        manager = object.__new__(NihilManager)

        with (
            patch("nihil.manager.manager.sys.stdin.isatty", return_value=False),
            patch("nihil.manager.manager.subprocess.run") as run,
            patch("signal.signal"),
        ):
            manager.exec_in_container(
                SimpleNamespace(id="container-id"), ["env"], environment={"A": "1", "B": "x=y"}
            )

        run.assert_called_once_with(
            ["docker", "exec", "-i", "-e", "A=1", "-e", "B=x=y", "container-id", "env"]
        )

    def test_ensure_image_exists_image_found(self, mock_docker_client):
        """ensure_image_exists when the image already exists"""
        mock_image = MagicMock()
        mock_docker_client.images.get.return_value = mock_image
        
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                result = manager.ensure_image_exists("test-image:latest")
                
                assert result is True
                mock_docker_client.images.get.assert_called_once_with("test-image:latest")
    
    def test_ensure_image_exists_pull_success(self, mock_docker_client, mock_formatter):
        """ensure_image_exists when the image must be pulled (the manager uses _pull_with_progress)."""
        mock_docker_client.images.get.side_effect = docker.errors.ImageNotFound("Not found")
        
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                with patch('builtins.print'):
                    with patch.object(NihilManager, '_pull_with_progress') as mock_pull:
                        manager = NihilManager()
                        result = manager.ensure_image_exists("test-image:latest")
                        
                        assert result is True
                        mock_pull.assert_called_once_with("test-image:latest")
    
    def test_pull_with_progress_sets_platform_on_arm(self, mock_docker_client):
        """The pull forces linux/amd64 on an ARM host."""
        mock_docker_client.api.pull.return_value = []

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                with patch('nihil.utils.platform_info.get_image_platform', return_value='linux/amd64'):
                    with patch.object(NihilManager, 'snapshot_local_image_as_version'):
                        manager = NihilManager()
                        manager._pull_with_progress("test-image:latest")

        mock_docker_client.api.pull.assert_called_once_with(
            "test-image:latest", stream=True, decode=True, platform="linux/amd64"
        )

    def test_pull_without_terminal_prints_one_line_per_layer(self, mock_docker_client, capsys):
        """Piped (nht's Activity panel): no live bar, but layer progress still shows as plain lines."""
        mock_docker_client.api.pull.return_value = [
            {"status": "Pulling from thenullpigeons/full"},
            {"id": "a1", "status": "Downloading", "progressDetail": {"current": 5, "total": 10}},
            {"id": "a1", "status": "Pull complete"},
            {"id": "b2", "status": "Already exists"},
        ]
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                with patch('nihil.utils.platform_info.get_image_platform', return_value=None):
                    with patch.object(NihilManager, 'snapshot_local_image_as_version'):
                        NihilManager()._pull_with_progress("test-image:latest")
        out = capsys.readouterr().out
        assert "a1 Pull complete" in out and "b2 Already exists" in out and "━" not in out

    def test_pull_with_progress_uses_native_platform_on_amd64(self, mock_docker_client):
        """The pull lets Docker choose on an amd64 host."""
        mock_docker_client.api.pull.return_value = []

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                with patch('nihil.utils.platform_info.get_image_platform', return_value=None):
                    with patch.object(NihilManager, 'snapshot_local_image_as_version'):
                        manager = NihilManager()
                        manager._pull_with_progress("test-image:latest")

        mock_docker_client.api.pull.assert_called_once_with(
            "test-image:latest", stream=True, decode=True
        )

    @pytest.mark.parametrize("tags,new_id,error,kept", [
        ([], "sha256:old", None, False),  # already up to date
        ([], "sha256:old", RuntimeError("network"), False),
        ([], "sha256:new", None, True),
        (["nihil/full:dev-old"], "sha256:old", None, True),  # not made by this pull
    ])
    def test_pull_keeps_the_snapshot_name_only_for_an_old_version(self, tags, new_id, error, kept):
        manager = NihilManager.__new__(NihilManager)
        manager.client = MagicMock()
        manager.client.images.get.side_effect = [MagicMock(id="sha256:old", tags=tags), MagicMock(id=new_id)]
        manager.snapshot_local_image_as_version = MagicMock(return_value="nihil/full:dev-old")
        manager._stream_pull = MagicMock(side_effect=error)
        if error:
            with pytest.raises(RuntimeError):
                manager._pull_with_progress("full:dev")
        else:
            assert manager._pull_with_progress("full:dev") == ("nihil/full:dev-old" if kept else None)
        if kept:
            manager.client.images.remove.assert_not_called()
        else:
            manager.client.images.remove.assert_called_once_with("nihil/full:dev-old", noprune=True)

    def test_ensure_image_exists_pull_fails(self, mock_docker_client):
        """ensure_image_exists when the pull fails (the manager uses _pull_with_progress)."""
        mock_docker_client.images.get.side_effect = docker.errors.ImageNotFound("Not found")
        
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                with patch('builtins.print'):
                    with patch.object(NihilManager, '_pull_with_progress', side_effect=ImagePullFailed(image="test-image:latest", message="Pull error")):
                        manager = NihilManager()
                        with pytest.raises(ImagePullFailed):
                            manager.ensure_image_exists("test-image:latest")
    
    def test_create_container_config_defaults(self, mock_docker_client):
        """Container creation with default values"""
        mock_container = MagicMock()
        mock_docker_client.containers.create.return_value = mock_container
        mock_docker_client.images.get.return_value = MagicMock()
        
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                container = manager.create_container("test-container")
                
                call_args = mock_docker_client.containers.create.call_args
                assert call_args is not None
                config = call_args.kwargs
                
                assert config["name"] == "test-container"
                assert config["image"] == NihilManager.DEFAULT_IMAGE
                assert config["detach"] is True
                assert config["tty"] is True
                assert config["stdin_open"] is True
                assert config["privileged"] is False
                assert config["hostname"] == "test-container"

                manager.create_container("test-container", hostname="WS01")
                assert mock_docker_client.containers.create.call_args.kwargs["hostname"] == "WS01"

    def test_create_container_gui_sets_java_and_qt_compatibility(self, mock_docker_client):
        mock_docker_client.containers.create.return_value = MagicMock()
        mock_docker_client.images.get.return_value = MagicMock()

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                with patch('nihil.manager.manager.os.environ', {'DISPLAY': ':1', 'XDG_SESSION_TYPE': 'wayland'}):
                    with patch('nihil.utils.platform_info.get_host_os'):
                        manager = NihilManager()
                        manager.create_container("gui-container", enable_x11=True)

        environment = mock_docker_client.containers.create.call_args.kwargs["environment"]
        assert environment["_JAVA_AWT_WM_NONREPARENTING"] == "1"
        assert environment["QT_X11_NO_MITSHM"] == "1"

    def test_create_container_with_wayland_mounts_socket(self, mock_docker_client, tmp_path):
        """Wayland only exposes the socket the container needs."""
        wayland_socket = tmp_path / "wayland-1"
        wayland_socket.write_text("", encoding="utf-8")
        mock_docker_client.containers.create.return_value = MagicMock()
        mock_docker_client.images.get.return_value = MagicMock()

        env = {
            "WAYLAND_DISPLAY": "wayland-1",
            "XDG_RUNTIME_DIR": str(tmp_path),
        }
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                with patch('nihil.manager.manager.os.environ', env):
                    with patch('nihil.manager.manager.os.getuid', return_value=1000):
                        manager = NihilManager()
                        manager.create_container("wayland-container", enable_wayland=True)

        config = mock_docker_client.containers.create.call_args.kwargs
        assert config["volumes"][str(wayland_socket)] == {
            "bind": "/run/user/1000/wayland-1",
            "mode": "rw",
        }
        assert config["environment"]["XDG_RUNTIME_DIR"] == "/run/user/1000"
        assert config["environment"]["WAYLAND_DISPLAY"] == "wayland-1"
        assert config["environment"]["NIHIL_WAYLAND"] == "1"
    
    def test_create_container_sets_platform_on_arm(self, mock_docker_client):
        """Container creation forces linux/amd64 on an ARM host."""
        mock_container = MagicMock()
        mock_docker_client.containers.create.return_value = mock_container
        mock_docker_client.images.get.return_value = MagicMock()

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                with patch('nihil.utils.platform_info.get_image_platform', return_value='linux/amd64'):
                    manager = NihilManager()
                    manager.create_container("test-container")

                    assert mock_docker_client.containers.create.call_args.kwargs["platform"] == "linux/amd64"

    def test_create_container_uses_native_platform_on_amd64(self, mock_docker_client):
        """Container creation lets Docker choose on an amd64 host."""
        mock_container = MagicMock()
        mock_docker_client.containers.create.return_value = mock_container
        mock_docker_client.images.get.return_value = MagicMock()

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                with patch('nihil.utils.platform_info.get_image_platform', return_value=None):
                    manager = NihilManager()
                    manager.create_container("test-container")

                    assert "platform" not in mock_docker_client.containers.create.call_args.kwargs

    def test_create_container_with_privileged(self, mock_docker_client):
        """Container creation with --privileged"""
        mock_container = MagicMock()
        mock_docker_client.containers.create.return_value = mock_container
        mock_docker_client.images.get.return_value = MagicMock()
        
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                container = manager.create_container("test-container", privileged=True)
                
                call_args = mock_docker_client.containers.create.call_args
                assert call_args.kwargs["privileged"] is True
    
    def test_create_container_with_workspace(self, mock_docker_client):
        """Container creation with a workspace volume"""
        mock_container = MagicMock()
        mock_docker_client.containers.create.return_value = mock_container
        mock_docker_client.images.get.return_value = MagicMock()
        
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                container = manager.create_container("test-container", workspace="/tmp/test")
                
                call_args = mock_docker_client.containers.create.call_args
                volumes = call_args.kwargs.get("volumes", {})
                
                assert "/tmp/test" in volumes
                assert volumes["/tmp/test"]["bind"] == "/workspace"
                assert volumes["/tmp/test"]["mode"] == "rw"
    
    def test_create_container_with_network_mode(self, mock_docker_client):
        """Container creation with network_mode"""
        mock_container = MagicMock()
        mock_docker_client.containers.create.return_value = mock_container
        mock_docker_client.images.get.return_value = MagicMock()
        
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                container = manager.create_container("test-container", network_mode="host")
                
                call_args = mock_docker_client.containers.create.call_args
                assert call_args.kwargs["network_mode"] == "host"

    def test_create_container_browser_ui_binds_loopback_on_host_network(self, mock_docker_client):
        """--network host shares the host's namespace: the in-container noVNC proxy must
        bind to loopback there, or it is reachable from the whole LAN, not just localhost."""
        mock_docker_client.containers.create.return_value = MagicMock()
        mock_docker_client.images.get.return_value = MagicMock()

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                manager.create_container("bui-host", network_mode="host", browser_ui=True, browser_ui_resolution="1920x1080", browser_ui_port=6901)

        environment = mock_docker_client.containers.create.call_args.kwargs["environment"]
        assert environment["NIHIL_BROWSER_UI_BIND"] == "127.0.0.1"
        assert environment["NIHIL_BROWSER_UI_RESOLUTION"] == "1920x1080"
        assert environment["NIHIL_BROWSER_UI_VNC_PORT"] == "5901"

    def test_create_container_browser_ui_binds_all_interfaces_on_bridge_network(self, mock_docker_client):
        """In bridge mode, Docker's own port publishing (below) restricts the host side to
        127.0.0.1; the in-container proxy must stay on every interface for that NAT to work."""
        mock_docker_client.containers.create.return_value = MagicMock()
        mock_docker_client.images.get.return_value = MagicMock()

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                manager.create_container("bui-bridge", network_mode="bridge", browser_ui=True, browser_ui_port=6901)

        call_args = mock_docker_client.containers.create.call_args
        assert call_args.kwargs["environment"]["NIHIL_BROWSER_UI_BIND"] == "0.0.0.0"
        assert call_args.kwargs["environment"]["NIHIL_BROWSER_UI_VNC_PORT"] == "5901"
        assert call_args.kwargs["ports"]["6901/tcp"] == ("127.0.0.1", 6901)

    def test_create_container_with_vpn(self, mock_docker_client, tmp_path):
        """Container creation with OpenVPN."""
        vpn_file = tmp_path / "client.ovpn"
        vpn_file.write_text("client\n", encoding="utf-8")
        mock_container = MagicMock()
        mock_docker_client.containers.create.return_value = mock_container
        mock_docker_client.images.get.return_value = MagicMock()

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                manager.create_container("test-container", vpn=True, vpn_config_path=str(vpn_file))

        config = mock_docker_client.containers.create.call_args.kwargs
        assert config["volumes"][str(vpn_file.resolve())]["bind"] == "/opt/nihil/vpn/client.ovpn"
        assert config["volumes"][str(vpn_file.resolve())]["mode"] == "ro"
        assert config["environment"]["NIHIL_VPN"] == "managed"
        assert "NIHIL_VPN_TYPE" not in config["environment"]
        assert config["cap_add"] == ["NET_ADMIN"]
        assert config["devices"] == ["/dev/net/tun"]

    def test_create_container_with_wireguard(self, mock_docker_client, tmp_path):
        """A .conf is mounted as a WireGuard config (wg0 interface)."""
        vpn_file = tmp_path / "htb.conf"
        vpn_file.write_text("[Interface]\n", encoding="utf-8")
        mock_docker_client.containers.create.return_value = MagicMock()
        mock_docker_client.images.get.return_value = MagicMock()

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                NihilManager().create_container("wg", vpn=True, vpn_config_path=str(vpn_file))

        config = mock_docker_client.containers.create.call_args.kwargs
        assert config["volumes"][str(vpn_file.resolve())]["bind"] == "/opt/nihil/vpn/wg0.conf"
        assert config["environment"]["NIHIL_VPN_TYPE"] == "wireguard"
        assert config["sysctls"] == {"net.ipv4.conf.all.src_valid_mark": "1"}
        assert config["cap_add"] == ["NET_ADMIN"]

    def test_create_container_with_vpn_never_uses_host_network(self, mock_docker_client, tmp_path):
        """The VPN must stay isolated from the host network namespace."""
        vpn_file = tmp_path / "client.ovpn"
        vpn_file.write_text("client\n", encoding="utf-8")
        mock_docker_client.containers.create.return_value = MagicMock()
        mock_docker_client.images.get.return_value = MagicMock()

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                manager.create_container(
                    "test-container",
                    vpn=True,
                    vpn_config_path=str(vpn_file),
                    network_mode="host",
                )

        config = mock_docker_client.containers.create.call_args.kwargs
        assert config["network_mode"] == "bridge"
    
    def test_recreate_vpn_container_never_uses_host_network(self, mock_docker_client):
        """Recreating a VPN container keeps the VPN out of the host network namespace."""
        mock_docker_client.containers.create.return_value = MagicMock()
        snapshot = {
            "name": "vpn-container",
            "image": "nihil/full:latest",
            "privileged": False,
            "hostname": "vpn-container",
            "volumes": {},
            "network_mode": "host",
            "environment": {"NIHIL_VPN": "1"},
            "ports": {},
            "cap_add": ["NET_ADMIN"],
            "devices": ["/dev/net/tun"],
            "sysctls": {"net.ipv4.conf.all.src_valid_mark": "1"},
        }

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                manager.recreate_container(snapshot)

        config = mock_docker_client.containers.create.call_args.kwargs
        assert config["network_mode"] == "bridge"
        assert config["sysctls"] == {"net.ipv4.conf.all.src_valid_mark": "1"}

    def test_refresh_display_forwarding_removes_legacy_display_mounts(self, mock_docker_client):
        """An upgrade must discard stale X11/Wayland state while preserving other mounts."""
        snapshot = {
            "volumes": {
                "/workspace": {"bind": "/workspace", "mode": "rw"},
                "/tmp/.X11-unix": {"bind": "/tmp/.X11-unix", "mode": "rw"},
                "/run/user/999/wayland-0": {"bind": "/run/user/999/wayland-0", "mode": "rw"},
            },
            "environment": {
                "DISPLAY": ":0",
                "NIHIL_X_MODE": "xwayland",
                "XDG_RUNTIME_DIR": "/run/user/999",
                "WAYLAND_DISPLAY": "wayland-0",
                "NIHIL_WAYLAND": "1",
                "CUSTOM_VALUE": "keep",
            },
        }

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                changed = manager.refresh_display_forwarding(
                    snapshot, enable_x11=False, enable_wayland=False
                )

        assert changed is True
        assert snapshot["volumes"] == {"/workspace": {"bind": "/workspace", "mode": "rw"}}
        assert snapshot["environment"] == {"CUSTOM_VALUE": "keep"}

    def test_refresh_display_forwarding_adds_current_wayland_socket(self, mock_docker_client, tmp_path, monkeypatch):
        """An upgrade receives the current Wayland socket rather than an old one."""
        wayland_socket = tmp_path / "wayland-1"
        wayland_socket.touch()
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
        monkeypatch.delenv("DISPLAY", raising=False)
        snapshot = {"volumes": {}, "environment": {}}

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                with patch('nihil.manager.manager.os.getuid', return_value=1000):
                    manager = NihilManager()
                    changed = manager.refresh_display_forwarding(
                        snapshot, enable_x11=False, enable_wayland=True
                    )

        assert changed is True
        assert snapshot["volumes"][str(wayland_socket)] == {
            "bind": "/run/user/1000/wayland-1", "mode": "rw"
        }
        assert snapshot["environment"] == {
            "XDG_RUNTIME_DIR": "/run/user/1000",
            "WAYLAND_DISPLAY": "wayland-1",
            "NIHIL_WAYLAND": "1",
        }

    def test_create_container_fails(self, mock_docker_client):
        """Container creation fails"""
        mock_docker_client.images.get.return_value = MagicMock()
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_docker_client.containers.create.side_effect = docker.errors.APIError("Create failed", response=mock_response)
        
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                with pytest.raises(ContainerCreateFailed):
                    manager.create_container("test-container")
    
    def test_list_containers_filters_nihil(self, mock_docker_client):
        """list_containers filters the nihil containers correctly"""
        # Create container mocks
        nihil_container = MagicMock()
        nihil_container.image.tags = ["ghcr.io/thenullpigeons/full:latest"]
        nihil_container.attrs = {"Config": {"Image": "ghcr.io/thenullpigeons/full:latest"}}
        
        other_container = MagicMock()
        other_container.image.tags = ["ubuntu:latest"]
        other_container.attrs = {"Config": {"Image": "ubuntu:latest"}}
        
        mock_docker_client.containers.list.return_value = [nihil_container, other_container]
        
        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                containers = manager.list_containers()
                
                assert len(containers) == 1
                assert containers[0] == nihil_container
    
    def test_list_containers_filters_by_config_image(self, mock_docker_client):
        """list_containers filters on Config.Image even without tags"""
        nihil_container = MagicMock()
        nihil_container.image.tags = []  # No tags (image removed)
        nihil_container.attrs = {"Config": {"Image": "ghcr.io/thenullpigeons/full:latest"}}

        mock_docker_client.containers.list.return_value = [nihil_container]

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                containers = manager.list_containers()

                assert len(containers) == 1
                assert containers[0] == nihil_container

    def test_get_image_version_reads_label(self, mock_docker_client):
        """get_image_version returns the value of the org.nihil.version label."""
        mock_image = MagicMock()
        mock_image.attrs = {"Config": {"Labels": {"org.nihil.version": "1.2.3"}}}
        mock_docker_client.images.get.return_value = mock_image

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                assert manager.get_image_version("ghcr.io/thenullpigeons/full:latest") == "1.2.3"

    def test_get_image_version_ignores_local(self, mock_docker_client):
        """get_image_version returns None for local builds."""
        mock_image = MagicMock()
        mock_image.attrs = {"Config": {"Labels": {"org.nihil.version": "local"}}}
        mock_docker_client.images.get.return_value = mock_image

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                assert manager.get_image_version("nihil/full:local") is None

    def test_snapshot_local_image_retags_before_pull(self, mock_docker_client):
        """snapshot_local_image_as_version gives a unique tag with the image ID."""
        mock_image = MagicMock()
        mock_image.tags = ["ghcr.io/thenullpigeons/full:latest"]
        mock_image.short_id = "sha256:abc123def456"
        mock_image.attrs = {"Config": {"Labels": {"org.nihil.version": "1.0.0", "org.nihil.variant": "full"}}}
        mock_docker_client.images.get.return_value = mock_image

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                new_tag = manager.snapshot_local_image_as_version("ghcr.io/thenullpigeons/full:latest")

                assert new_tag == "nihil/full:1.0.0-abc123def456"
                mock_image.tag.assert_called_once_with(repository="nihil/full", tag="1.0.0-abc123def456")

    def test_snapshot_local_image_skips_when_no_version(self, mock_docker_client):
        """snapshot_local_image_as_version does nothing without a version label."""
        mock_image = MagicMock()
        mock_image.tags = ["ghcr.io/thenullpigeons/full:latest"]
        mock_image.attrs = {"Config": {"Labels": {}}}
        mock_docker_client.images.get.return_value = mock_image

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                assert manager.snapshot_local_image_as_version("ghcr.io/thenullpigeons/full:latest") is None
                mock_image.tag.assert_not_called()

    def test_is_container_image_current_true(self, mock_docker_client):
        """is_container_image_current is True when the container image == local :latest."""
        latest_img = MagicMock()
        latest_img.id = "sha256:abc"
        container_img = MagicMock()
        container_img.id = "sha256:abc"
        container_img.tags = ["ghcr.io/thenullpigeons/full:latest"]
        container_img.attrs = {"Config": {"Labels": {"org.nihil.variant": "full"}}}
        container = MagicMock()
        container.image = container_img
        container.attrs = {"Config": {"Image": "ghcr.io/thenullpigeons/full:latest"}}
        mock_docker_client.images.get.return_value = latest_img

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                assert manager.is_container_image_current(container) is True

    def test_is_container_image_current_false(self, mock_docker_client):
        """is_container_image_current is False when the container image != local :latest."""
        latest_img = MagicMock()
        latest_img.id = "sha256:new"
        container_img = MagicMock()
        container_img.id = "sha256:old"
        container_img.tags = ["nihil/full:main"]
        container_img.attrs = {"Config": {"Labels": {"org.nihil.variant": "full"}}}
        container = MagicMock()
        container.image = container_img
        container.attrs = {"Config": {"Image": "ghcr.io/thenullpigeons/full:latest"}}
        mock_docker_client.images.get.return_value = latest_img

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                assert manager.is_container_image_current(container) is False

    def test_display_version_stable_semver_unchanged(self, mock_docker_client):
        """A semver version (v1.2.3) is displayed as is, without a short_id."""
        mock_image = MagicMock()
        mock_image.short_id = "sha256:abc123def456"
        mock_image.attrs = {"Config": {"Labels": {"org.nihil.version": "v1.2.3"}}}
        mock_docker_client.images.get.return_value = mock_image

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                assert manager.get_image_display_version("ghcr.io/thenullpigeons/full:latest") == "v1.2.3"

    def test_display_version_branch_appends_short_id(self, mock_docker_client):
        """A branch version (main) gets the short_id to tell several builds apart."""
        mock_image = MagicMock()
        mock_image.short_id = "sha256:abc123def456"
        mock_image.attrs = {"Config": {"Labels": {"org.nihil.version": "main"}}}
        mock_docker_client.images.get.return_value = mock_image

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                assert manager.get_image_display_version("ghcr.io/thenullpigeons/full:latest") == "main @abc123def456"

    def test_snapshot_local_image_idempotent(self, mock_docker_client):
        """snapshot_local_image_as_version does not tag again if the tag already exists."""
        mock_image = MagicMock()
        mock_image.tags = ["ghcr.io/thenullpigeons/full:latest", "nihil/full:1.0.0-abc123def456"]
        mock_image.short_id = "sha256:abc123def456"
        mock_image.attrs = {"Config": {"Labels": {"org.nihil.version": "1.0.0"}}}
        mock_docker_client.images.get.return_value = mock_image

        with patch('nihil.manager.manager.docker.from_env', return_value=mock_docker_client):
            with patch('nihil.manager.manager.ensure_filesystem'):
                manager = NihilManager()
                assert manager.snapshot_local_image_as_version("ghcr.io/thenullpigeons/full:latest") == "nihil/full:1.0.0-abc123def456"
                mock_image.tag.assert_not_called()


class TestEnvAsDict:
    """The shared env normalizer replaces seven inline copies; it must handle every input shape."""

    def test_env_as_dict_shapes(self):
        from nihil.manager import NihilManager
        f = NihilManager._env_as_dict
        assert f(None) == {}
        assert f({}) == {}
        assert f({"A": "1"}) == {"A": "1"}
        assert f(["A=1", "B=2"]) == {"A": "1", "B": "2"}
        # A value that itself contains '=' is kept whole (split once).
        assert f(["TOKEN=a=b=c"]) == {"TOKEN": "a=b=c"}
        # Malformed entries without '=' are dropped, not crashed on.
        assert f(["NOEQUALS", "C=3"]) == {"C": "3"}


def test_get_container_returns_none_when_missing():
    # get_container is the single membership check (dead container_exists was removed).
    from unittest.mock import Mock
    import docker
    from nihil.manager import NihilManager
    manager = NihilManager.__new__(NihilManager)
    manager.client = Mock()
    manager.client.containers.get.side_effect = docker.errors.NotFound("absent")
    assert manager.get_container("ghost") is None
    assert not hasattr(manager, "container_exists")


def _history_tar(content):
    import io
    import tarfile
    member = tarfile.TarInfo(".zsh_history")
    member.size = len(content)
    member.mode = 0o600
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as tar:
        tar.addfile(member, io.BytesIO(content))
    return output.getvalue()


@pytest.mark.parametrize(("image", "added"), [
    # Known commands are skipped whatever their timestamp, multi-line ones stay whole.
    (_history_tar(b": 1:0;nmap\n: 2:0;new\n: 3:0;for x\\\ndo y\n: 4:0;one\\\ntwo\n"), b": 2:0;new\n: 4:0;one\\\ntwo\n"),
    (b"not a tar", b""),  # the saved history is still restored
    (None, b""),
])
def test_restore_adds_new_image_commands_before_the_saved_history(image, added):
    import io
    import tarfile
    saved = b": 9:5;nmap\n: 10:0;for x\\\ndo y\nplain \x83\xa9\n: 11:0;last"
    manager = NihilManager.__new__(NihilManager)
    manager.exec_in_container = Mock()
    container = Mock()
    container.get_archive.side_effect = [([image], {})] if image else docker.errors.NotFound("absent")

    manager.restore_container_data(container, {"/root/.zsh_history": _history_tar(saved)})

    parent, archive = container.put_archive.call_args.args
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        member = tar.getmember(".zsh_history")
        assert (parent, member.mode) == ("/root", 0o600)
        assert tar.extractfile(member).read() == added + saved

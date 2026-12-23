#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests basiques pour le point d'entrée CLI (main, --version)."""

import pytest
from types import SimpleNamespace
from unittest.mock import patch, MagicMock


class TestMainEntryPoint:
    """Vérification que main() et le parser répondent correctement."""

    def test_main_returns_int(self):
        from nihil.cli.controller import main
        with patch("sys.argv", ["nihil", "version"]):
            exit_code = main()
        assert isinstance(exit_code, int)
        assert exit_code == 0

    def test_main_with_version_exits_zero(self):
        """--version (via 'version' subcommand) retourne 0."""
        from nihil.cli.controller import main
        with patch("sys.argv", ["nihil", "version"]):
            assert main() == 0

    def test_exec_does_not_write_banner_to_command_stdout(self):
        """Keep redirected command output byte-for-byte clean."""
        from nihil.cli.controller import NihilController
        controller = object.__new__(NihilController)
        parsed = SimpleNamespace(command="exec")
        controller.parser = MagicMock()
        controller.parser.parse_args.return_value = parsed
        controller.formatter = MagicMock()
        controller.config = SimpleNamespace(image_source_active="upstream")
        controller._configure_image_registry = MagicMock()
        controller._cmd_exec = MagicMock(return_value=0)

        with (
            patch("nihil.cli.controller.NihilManager", return_value=MagicMock()),
            patch("nihil.cli.controller.print_compact_banner") as banner,
        ):
            assert controller.run(["exec", "harness", "--", "true"]) == 0

        banner.assert_not_called()

    def test_info_containers_only_skips_image_queries(self, capsys):
        from nihil.cli.controller import NihilController

        controller = object.__new__(NihilController)
        controller.manager = MagicMock()
        controller.manager.list_containers.return_value = []
        controller.formatter = MagicMock()
        controller.formatter.section_header.return_value = "CONTAINERS"

        assert controller._cmd_info(SimpleNamespace(containers=True)) == 0

        output = capsys.readouterr().out
        assert "CONTAINERS" in output
        assert "No nihil containers found." in output
        assert "AVAILABLE IMAGE VARIANTS" not in output
        controller.manager.list_images.assert_not_called()


class TestUpgradeContainerState:
    @pytest.mark.parametrize("status", ["running", "exited"])
    @pytest.mark.parametrize("saved_files", [{}, {"/root/.zsh_history": b"archive"}])
    @pytest.mark.parametrize("mode", ["named", "all", "stopped", "start", "restore-error"])
    def test_upgrade_preserves_state(self, status, saved_files, mode):
        from nihil.cli.controller import NihilController

        controller = NihilController.__new__(NihilController)
        controller.formatter = MagicMock()
        controller.config = SimpleNamespace(
            x11_by_default=False, wayland_by_default=False, default_shell="zsh"
        )
        manager = controller.manager = MagicMock()
        container = SimpleNamespace(
            name="lab", status=status, image=SimpleNamespace(id="old", short_id="old")
        )
        new_container = SimpleNamespace(status="created", attrs={})
        manager.get_container.return_value = container
        manager.list_containers.return_value = [container]
        if mode == "stopped":
            manager.list_containers.return_value += [
                SimpleNamespace(name="active", status="running"),
                SimpleNamespace(name="paused", status="paused"),
            ]
        manager.snapshot_container_config.return_value = {
            "image": "nihil/full:local", "environment": {}
        }
        manager.refresh_display_forwarding.return_value = False
        manager._variant_for_image_tag.return_value = None
        manager.client.images.get.return_value = SimpleNamespace(id="new", short_id="new")
        manager.extract_container_data.return_value = saved_files
        manager.recreate_container.return_value = new_container
        manager.start_container.side_effect = lambda c: setattr(c, "status", "running")
        manager.stop_container.side_effect = lambda c: setattr(c, "status", "exited")
        if mode == "restore-error":
            manager.restore_container_data.side_effect = RuntimeError("restore failed")
        args = SimpleNamespace(
            names=[] if mode in {"all", "stopped"} else ["lab"],
            all=mode == "all", stopped=mode == "stopped", start=mode == "start",
        )

        if mode == "stopped" and status == "running":
            assert controller._cmd_upgrade(args) == 0
            manager.get_container.assert_not_called()
            manager.recreate_container.assert_not_called()
            return

        failed = mode == "restore-error" and bool(saved_files)
        assert controller._cmd_upgrade(args) == (1 if failed else 0)

        if mode == "stopped":
            manager.get_container.assert_called_once_with("lab")
        keep_running = status == "running" or mode == "start"
        assert (new_container.status == "running") == keep_running
        if keep_running or saved_files:
            manager.start_container.assert_called_once_with(new_container)
        else:
            manager.start_container.assert_not_called()
        if status == "running":
            manager.stop_container.assert_any_call(container)
        if saved_files:
            manager.restore_container_data.assert_called_once_with(new_container, saved_files)
            if not keep_running:
                manager.stop_container.assert_called_once_with(new_container)
        else:
            manager.restore_container_data.assert_not_called()
        if mode == "start":
            manager.exec_in_container.assert_called_once_with(new_container, "zsh")
        else:
            manager.exec_in_container.assert_not_called()
        if mode == "all":
            manager.list_containers.assert_called_once_with(all=True)


class TestExecEnv:
    """Tests pour `nihil exec --env`."""

    def test_exec_forwards_env_to_manager(self, monkeypatch):
        from nihil.cli.controller import NihilController
        monkeypatch.setenv("HOST_VAR", "from-host")
        controller = object.__new__(NihilController)
        controller.formatter = MagicMock()
        controller.manager = MagicMock()
        container = SimpleNamespace(status="running")
        controller.manager.get_container.return_value = container
        args = SimpleNamespace(name="c1", exec_command=["env"], env=["A=1", "HOST_VAR"])

        assert controller._cmd_exec(args) == 0
        controller.manager.exec_in_container.assert_called_once_with(
            container, ["env"], environment={"A": "1", "HOST_VAR": "from-host"}
        )

    @pytest.mark.parametrize("shell,expected", [
        ("zsh", "zsh"), ("zellij", "zellij attach --create nihil options --default-shell zsh"),
    ])
    def test_exec_without_command_opens_configured_shell(self, shell, expected):
        from nihil.cli.controller import NihilController
        controller = object.__new__(NihilController)
        controller.formatter = MagicMock()
        controller.manager = MagicMock()
        controller.config = SimpleNamespace(default_shell=shell)
        container = SimpleNamespace(status="running")
        controller.manager.get_container.return_value = container

        assert controller._cmd_exec(SimpleNamespace(name="c1", exec_command=[], env=None)) == 0
        controller.manager.exec_in_container.assert_called_once_with(container, expected, environment={})

    def test_exec_rejects_invalid_env(self):
        from nihil.cli.controller import NihilController
        controller = object.__new__(NihilController)
        controller.formatter = MagicMock()
        controller.manager = MagicMock()
        controller.manager.get_container.return_value = SimpleNamespace(status="running")
        args = SimpleNamespace(name="c1", exec_command=[], env=["=oops"])

        assert controller._cmd_exec(args) == 1
        controller.manager.exec_in_container.assert_not_called()


class TestStartShellCommand:
    """Tests pour le shell interactif lance par `nihil start`."""

    @staticmethod
    def _make_controller(default_shell):
        from nihil.cli.controller import NihilController
        controller = NihilController.__new__(NihilController)
        controller.config = SimpleNamespace(default_shell=default_shell)
        return controller

    def test_tmux_flag_overrides_default_shell(self):
        controller = self._make_controller("zsh")
        args = SimpleNamespace(tmux=True)
        assert controller._start_shell_command(args) == "tmux new-session -A -s nihil"

    def test_tmux_config_opens_tmux(self):
        controller = self._make_controller("tmux")
        args = SimpleNamespace(tmux=False)
        assert controller._start_shell_command(args) == "tmux new-session -A -s nihil"

    def test_zellij_flag_overrides_default_shell(self):
        controller = self._make_controller("bash")
        args = SimpleNamespace(tmux=False, zellij=True)
        assert controller._start_shell_command(args) == "zellij attach --create nihil options --default-shell zsh"

    def test_zellij_config_opens_zellij(self):
        controller = self._make_controller("zellij")
        args = SimpleNamespace(tmux=False, zellij=False)
        assert controller._start_shell_command(args) == "zellij attach --create nihil options --default-shell zsh"

    def test_bash_config_opens_bash(self):
        controller = self._make_controller("bash")
        args = SimpleNamespace(tmux=False)
        assert controller._start_shell_command(args) == "bash"

    def test_unknown_config_falls_back_to_zsh(self):
        controller = self._make_controller("fish")
        args = SimpleNamespace(tmux=False)
        assert controller._start_shell_command(args) == "zsh"


class TestVpnConfigResolution:
    """Tests pour `nihil start --vpn` sans chemin explicite."""

    @staticmethod
    def _make_controller():
        from nihil.cli.controller import NihilController
        return NihilController.__new__(NihilController)

    def test_vpn_file_is_returned_as_explicit_path(self, tmp_path):
        controller = self._make_controller()
        vpn_file = tmp_path / "lab.ovpn"
        vpn_file.write_text("client\n", encoding="utf-8")

        assert controller._resolve_vpn_config_path(str(vpn_file)) == str(vpn_file.resolve())

    def test_vpn_without_file_uses_default_client_ovpn(self, tmp_path, monkeypatch):
        import nihil.cli.controller as controller_module

        monkeypatch.setattr(controller_module, "NIHIL_HOME", tmp_path)
        vpn_dir = tmp_path / "vpn"
        vpn_dir.mkdir()
        vpn_file = vpn_dir / "client.ovpn"
        vpn_file.write_text("client\n", encoding="utf-8")

        controller = self._make_controller()

        assert controller._resolve_vpn_config_path(True) == str(vpn_file.resolve())

    def test_vpn_without_file_uses_only_ovpn(self, tmp_path, monkeypatch):
        import nihil.cli.controller as controller_module

        monkeypatch.setattr(controller_module, "NIHIL_HOME", tmp_path)
        vpn_dir = tmp_path / "vpn"
        vpn_dir.mkdir()
        vpn_file = vpn_dir / "htb.ovpn"
        vpn_file.write_text("client\n", encoding="utf-8")

        controller = self._make_controller()

        assert controller._resolve_vpn_config_path(True) == str(vpn_file.resolve())


class TestVpnNetworkPolicy:
    """Tests pour éviter que le VPN modifie le réseau de l'hôte."""

    @staticmethod
    def _make_controller(formatter):
        from nihil.cli.controller import NihilController
        controller = NihilController.__new__(NihilController)
        controller.formatter = formatter
        return controller

    def test_vpn_switches_default_host_network_to_docker(self, mock_formatter):
        controller = self._make_controller(mock_formatter)
        args = SimpleNamespace(vpn=True, network="host")

        assert controller._apply_vpn_network_policy(args, explicit_network=False) is True
        assert args.network == "docker"
        mock_formatter.warning.assert_called_once()

    def test_vpn_rejects_explicit_host_network(self, mock_formatter):
        controller = self._make_controller(mock_formatter)
        args = SimpleNamespace(vpn=True, network="host")

        assert controller._apply_vpn_network_policy(args, explicit_network=True) is False
        assert args.network == "host"
        mock_formatter.error.assert_called_once()

    def test_without_vpn_keeps_host_network(self, mock_formatter):
        controller = self._make_controller(mock_formatter)
        args = SimpleNamespace(vpn=None, network="host")

        assert controller._apply_vpn_network_policy(args, explicit_network=True) is True
        assert args.network == "host"

    def test_detects_existing_host_network_container(self, mock_formatter):
        controller = self._make_controller(mock_formatter)
        container = SimpleNamespace(attrs={"HostConfig": {"NetworkMode": "host"}})

        assert controller._container_uses_host_network(container) is True

    def test_detects_existing_bridge_network_container(self, mock_formatter):
        controller = self._make_controller(mock_formatter)
        container = SimpleNamespace(attrs={"HostConfig": {"NetworkMode": "bridge"}})

        assert controller._container_uses_host_network(container) is False


class TestUninstallForce:
    """Tests pour `nihil uninstall <image> --force`."""

    def _make_controller(self, manager, formatter):
        from nihil.cli.controller import NihilController
        controller = NihilController.__new__(NihilController)
        controller.manager = manager
        controller.formatter = formatter
        return controller

    def test_force_removes_running_container_then_image(self, mock_formatter):
        """--force arrête/supprime le conteneur qui utilise l'image, sans prompt,
        et un conteneur parasite à image dangling ne casse pas la détection."""
        image_ref = "ghcr.io/thenullpigeons/ad:latest"

        manager = MagicMock()
        manager.AVAILABLE_IMAGES = {"ad": image_ref}
        manager.client.images.get.return_value = MagicMock(id="sha256:ADID")

        # Conteneur parasite placé EN PREMIER : son image est dangling, donc tout
        # accès à ses metadata lève. L'ancien code avortait alors toute la détection.
        parasite = MagicMock(name="parasite")
        parasite.attrs.get.side_effect = Exception("dangling image metadata")

        ad_container = MagicMock()
        ad_container.name = "pentest"
        ad_container.status = "running"
        ad_container.attrs = {"Image": "sha256:ADID", "Config": {"Image": image_ref}}

        manager.client.containers.list.return_value = [parasite, ad_container]
        manager.get_container.return_value = ad_container

        controller = self._make_controller(manager, mock_formatter)
        args = SimpleNamespace(names=["ad"], force=True)

        with patch("builtins.input") as mock_input:
            rc = controller._cmd_uninstall(args)

        assert rc == 0
        # Aucun prompt interactif avec --force.
        mock_input.assert_not_called()
        # Le conteneur en cours est arrêté puis supprimé.
        manager.stop_container.assert_called_once_with(ad_container)
        manager.remove_container.assert_called_once_with(ad_container, force=True)
        # L'image est ensuite supprimée avec force=True.
        manager.remove_image.assert_called_once_with(image_ref, force=True)


class TestBuildPlatform:
    """Tests pour la plateforme passée à `docker build`."""

    @staticmethod
    def _make_controller(source):
        from nihil.cli.controller import NihilController

        controller = NihilController.__new__(NihilController)
        controller.config = SimpleNamespace(images_path=str(source))
        controller.formatter = MagicMock()
        controller.formatter.info.side_effect = lambda message: message
        controller.formatter.success.side_effect = lambda message: message
        controller.formatter.error.side_effect = lambda message: message
        return controller

    @staticmethod
    def _run_build(controller, variant, tag=None, allow_tool_failures=False, output=b""):
        args = SimpleNamespace(
            variant=variant,
            source=None,
            tag=tag,
            no_cache=False,
            allow_tool_failures=allow_tool_failures,
            log=None,
        )
        process = MagicMock()
        process.stdout.read1.side_effect = [output, b""]
        process.returncode = 0

        with patch("subprocess.Popen", return_value=process) as popen:
            assert controller._cmd_build(args) == 0

        return popen.call_args.args[0]

    @pytest.mark.parametrize("initial", [False, True])
    @pytest.mark.parametrize("chosen", [False, True])
    def test_local_web_build_uses_submitted_tool_failure_setting(self, tmp_path, monkeypatch, initial, chosen):
        import threading
        from nihil.cli.parser import create_parser

        (tmp_path / "Dockerfile").touch()
        controller = self._make_controller(tmp_path)
        monkeypatch.setattr("select.select", lambda readers, *args: (readers, [], []))
        def browser(*args, **kwargs):
            assert kwargs["allow_tool_failures"] is initial
            assert not kwargs.get("start_immediately", False)
            kwargs["on_save"](set(), MagicMock(), threading.Event(), allow_tool_failures=chosen)
            return set()
        monkeypatch.setattr("nihil.features.tool_selector_web.select_tools_web", browser)
        command = ["build", "full", "--source", str(tmp_path), "--web"]
        if initial:
            command.append("--allow-tool-failures")
        process = MagicMock()
        process.stdout.read1.return_value = b""
        process.returncode = 0
        with patch("subprocess.Popen", return_value=process) as popen:
            assert controller._cmd_build(create_parser().parse_args(command)) == 0
        assert ("NIHIL_AUDIT=1" in popen.call_args.args[0]) is chosen

    def test_cancelling_web_settings_does_not_start_docker(self, tmp_path, monkeypatch):
        from nihil.cli.parser import create_parser

        monkeypatch.setattr("nihil.features.tool_selector_web.select_tools_web", lambda *args, **kwargs: None)
        controller = self._make_controller(tmp_path)
        with patch("subprocess.Popen") as popen:
            assert controller._cmd_build(create_parser().parse_args(["build", "--web"])) == 0
        popen.assert_not_called()

    def test_short_build_output_keeps_audit_warnings(self, tmp_path, capsys):
        (tmp_path / "Dockerfile").touch()
        controller = self._make_controller(tmp_path)
        controller.formatter._colorize.side_effect = lambda text, color: text
        self._run_build(controller, "full", allow_tool_failures=True,
                        output=b"#7 1.0 [NIHIL AUDIT] Installer failed: mod_misc/install_wes (exit 1)\n")
        assert "Installer failed: mod_misc/install_wes (exit 1)" in capsys.readouterr().out

    @pytest.mark.parametrize("allow", [False, True])
    def test_tool_failure_mode_is_opt_in(self, tmp_path, allow):
        (tmp_path / "Dockerfile").touch()
        cmd = self._run_build(self._make_controller(tmp_path), "full", allow_tool_failures=allow)
        assert ("NIHIL_AUDIT=1" in cmd) is allow

    @pytest.mark.parametrize(
        ("variant", "dockerfile"),
        [
            ("full", "Dockerfile"),
            ("defender", "Dockerfile.defender"),
            ("test", "Dockerfile.test"),
        ],
    )
    def test_arm64_build_sets_amd64_platform(self, tmp_path, variant, dockerfile):
        """Les variantes principales ciblent linux/amd64 sur ARM64."""
        (tmp_path / dockerfile).touch()
        controller = self._make_controller(tmp_path)

        with patch("nihil.utils.get_image_platform", return_value="linux/amd64"):
            command = self._run_build(controller, variant)

        assert command[:2] == ["docker", "build"]
        assert command[command.index("--file") + 1] == str(tmp_path / dockerfile)
        assert command[command.index("--tag") + 1] == f"nihil/{variant}:local"
        assert command[command.index("--platform") + 1] == "linux/amd64"
        assert command[-1] == str(tmp_path)

    def test_amd64_build_keeps_custom_tag_without_platform(self, tmp_path):
        """Un build amd64 conserve le tag demandé sans forcer de plateforme."""
        (tmp_path / "Dockerfile").touch()
        controller = self._make_controller(tmp_path)

        with patch("nihil.utils.get_image_platform", return_value=None):
            command = self._run_build(controller, "full", tag="example/nihil:dev")

        assert "--platform" not in command
        assert command[command.index("--tag") + 1] == "example/nihil:dev"
        assert command[-1] == str(tmp_path)


class TestUninstallUnused:
    def make_controller(self, mock_formatter):
        from nihil.cli.controller import NihilController
        c = NihilController.__new__(NihilController)
        c.formatter = mock_formatter
        c.manager = MagicMock()
        c.manager.list_images.return_value = [
            SimpleNamespace(id="sha256:used", short_id="used", tags=[], attrs={"Size": 1}),
            SimpleNamespace(id="sha256:unused", short_id="unused", tags=[], attrs={"Size": 1}),
        ]
        return c

    def test_only_unused_removed_without_force_or_pruning(self, mock_formatter):
        c = self.make_controller(mock_formatter)
        c.manager.get_image_usage.return_value = {"sha256:used": ["stopped-lab"]}
        assert c._cmd_uninstall(SimpleNamespace(names=[], unused=True, force=True)) == 0
        c.manager.remove_unused_image.assert_called_once_with("sha256:unused")
        c.manager.remove_container.assert_not_called()
        c.manager.stop_container.assert_not_called()

    @pytest.mark.parametrize("usage", [None, {"sha256:used": ["lab"], "sha256:unused": ["new-lab"]}])
    def test_usage_rechecked_before_removal(self, mock_formatter, usage):
        c = self.make_controller(mock_formatter)
        c.manager.get_image_usage.side_effect = [{"sha256:used": ["lab"]}, usage]
        c._cmd_uninstall(SimpleNamespace(names=[], unused=True, force=True))
        c.manager.remove_unused_image.assert_not_called()

    def test_unknown_usage_aborts(self, mock_formatter):
        c = self.make_controller(mock_formatter)
        c.manager.get_image_usage.return_value = None
        assert c._cmd_uninstall(SimpleNamespace(names=[], unused=True, force=True)) == 1
        c.manager.remove_unused_image.assert_not_called()

    def test_declined_confirmation_removes_nothing(self, mock_formatter):
        c = self.make_controller(mock_formatter)
        c.manager.get_image_usage.return_value = {}
        with patch("builtins.input", return_value="n"):
            assert c._cmd_uninstall(SimpleNamespace(names=[], unused=True, force=False)) == 0
        c.manager.remove_unused_image.assert_not_called()

    def test_names_rejected(self, mock_formatter):
        c = self.make_controller(mock_formatter)
        assert c._cmd_uninstall(SimpleNamespace(names=["full"], unused=True, force=True)) == 1
        c.manager.remove_unused_image.assert_not_called()

    def test_parser(self):
        from nihil.cli.parser import create_parser
        args = create_parser().parse_args(["uninstall", "--unused"])
        assert args.unused is True
        assert args.names == []


class TestResolveDisplayForwarding:
    """Browser UI must never share the host's real X11/Wayland display: it runs its
    own isolated desktop, and forwarding the host socket into the same container
    would let it affect the host's actual desktop (e.g. set its wallpaper)."""

    def test_no_browser_ui_leaves_forwarding_untouched(self):
        from nihil.cli.controller import NihilController
        x11, wayland, messages = NihilController._resolve_display_forwarding(True, True, False)
        assert (x11, wayland) == (True, True)
        assert messages == []

    def test_browser_ui_disables_x11(self):
        from nihil.cli.controller import NihilController
        x11, wayland, messages = NihilController._resolve_display_forwarding(True, False, True)
        assert (x11, wayland) == (False, False)
        assert len(messages) == 1
        assert "X11" in messages[0]

    def test_browser_ui_disables_wayland(self):
        from nihil.cli.controller import NihilController
        x11, wayland, messages = NihilController._resolve_display_forwarding(False, True, True)
        assert (x11, wayland) == (False, False)
        assert len(messages) == 1
        assert "Wayland" in messages[0]

    def test_browser_ui_disables_both_with_two_messages(self):
        from nihil.cli.controller import NihilController
        x11, wayland, messages = NihilController._resolve_display_forwarding(True, True, True)
        assert (x11, wayland) == (False, False)
        assert len(messages) == 2

    def test_browser_ui_with_nothing_to_disable_emits_no_message(self):
        from nihil.cli.controller import NihilController
        x11, wayland, messages = NihilController._resolve_display_forwarding(False, False, True)
        assert (x11, wayland) == (False, False)
        assert messages == []


class TestWipeWorkspaceGuard:
    """--wipe may only delete ~/.nihil/workspaces/<container>, never a user directory, even with --force."""

    @pytest.fixture
    def nihil_home(self, tmp_path, monkeypatch):
        home = tmp_path / ".nihil"
        (home / "workspaces").mkdir(parents=True)
        monkeypatch.setattr("nihil.cli.controller.NIHIL_HOME", home)
        return home

    def _controller(self):
        from nihil.cli.controller import NihilController
        from nihil.console import NihilFormatter
        controller = object.__new__(NihilController)
        controller.formatter = NihilFormatter(use_colors=False)
        return controller

    def test_wipes_nihil_workspace_with_force(self, nihil_home):
        target = nihil_home / "workspaces" / "box"
        target.mkdir()
        (target / "file.txt").write_text("x")
        self._controller()._wipe_workspace("box", str(target), skip_confirm=True)
        assert not target.exists()

    @pytest.mark.parametrize("make_target", [
        lambda tmp, home: tmp / "Downloads",                      # --workspace / --workspace-here
        lambda tmp, home: home / "workspaces",                    # the parent of every workspace
        lambda tmp, home: home / "workspaces" / "other",          # another container's workspace
        lambda tmp, home: home / "workspaces" / "box" / "sub",    # a subfolder
    ])
    def test_refuses_any_other_directory_even_with_force(self, tmp_path, nihil_home, make_target):
        target = make_target(tmp_path, nihil_home)
        target.mkdir(parents=True, exist_ok=True)
        (target / "keep.txt").write_text("x")
        self._controller()._wipe_workspace("box", str(target), skip_confirm=True)
        assert (target / "keep.txt").exists()

    def test_refuses_symlink_pointing_outside(self, tmp_path, nihil_home):
        user_dir = tmp_path / "Downloads"
        user_dir.mkdir()
        (user_dir / "keep.txt").write_text("x")
        link = nihil_home / "workspaces" / "box"
        link.symlink_to(user_dir)
        self._controller()._wipe_workspace("box", str(link), skip_confirm=True)
        assert (user_dir / "keep.txt").exists()

    @pytest.mark.parametrize("docker_works", [True, False])
    def test_root_owned_files_are_deleted_through_docker(self, nihil_home, capsys, docker_works):
        import shutil
        target = nihil_home / "workspaces" / "box"
        target.mkdir()
        (target / "root-owned.txt").write_text("x")
        controller = self._controller()
        controller.manager = MagicMock()
        if not docker_works:
            controller.manager.empty_directory_as_root.side_effect = RuntimeError("no local Nihil image")
        real_rmtree, denied = shutil.rmtree, [True]

        def rmtree(path):  # the host user is refused once, as with files written by the container's root
            if denied.pop() if denied else False:
                raise PermissionError("root-owned.txt")
            real_rmtree(path)

        with patch("shutil.rmtree", side_effect=rmtree):
            controller._wipe_workspace("box", str(target), skip_confirm=True)
        controller.manager.empty_directory_as_root.assert_called_once_with(str(target.resolve()))
        assert target.exists() is not docker_works
        assert ("sudo rm -rf" in capsys.readouterr().out) is not docker_works

    def test_respects_declined_confirmation(self, nihil_home, monkeypatch):
        import sys
        target = nihil_home / "workspaces" / "box"
        target.mkdir()
        fake_confirm = type("C", (), {"ask": staticmethod(lambda *a, **k: False)})
        monkeypatch.setitem(sys.modules, "rich.prompt", type("M", (), {"Confirm": fake_confirm}))
        self._controller()._wipe_workspace("box", str(target), skip_confirm=False)
        assert target.exists()


class TestRemoveOrphanWorkspaces:
    """nihil remove --workspaces only deletes workspaces that no container uses any more."""

    @pytest.fixture
    def controller(self, tmp_path, monkeypatch):
        from nihil.cli.controller import NihilController
        from nihil.console import NihilFormatter
        home = tmp_path / ".nihil"
        for name in ("named", "mounted", "orphan", "orphan2"):
            (home / "workspaces" / name).mkdir(parents=True)
            (home / "workspaces" / name / "loot.txt").write_text("x")
        (tmp_path / "Downloads").mkdir()
        (home / "workspaces" / "link").symlink_to(tmp_path / "Downloads")
        monkeypatch.setattr("nihil.cli.controller.NIHIL_HOME", home)
        controller = object.__new__(NihilController)
        controller.formatter = NihilFormatter(use_colors=False)
        controller.manager = MagicMock()
        # "named" has a container of that name; "mounted" is the /workspace of a container named otherwise.
        controller.manager.get_workspace_refs.return_value = ({"named", "box"}, {str(home / "workspaces" / "mounted")})
        controller.workspaces = home / "workspaces"
        return controller

    def _left(self, controller):
        return sorted(p.name for p in controller.workspaces.iterdir())

    def test_only_unused_directories_are_orphans(self, controller):
        assert list(controller._orphan_workspaces()) == ["orphan", "orphan2"]

    def test_deletes_named_orphans_with_force(self, controller):
        assert controller._cmd_remove(SimpleNamespace(names=["orphan"], force=True, wipe=False, workspaces=True)) == 0
        assert self._left(controller) == ["link", "mounted", "named", "orphan2"]

    @pytest.mark.parametrize("name", ["named", "mounted", "link", "missing"])
    def test_refuses_a_workspace_that_is_not_orphaned(self, controller, name):
        args = SimpleNamespace(names=["orphan", name], force=True, wipe=False, workspaces=True)
        assert controller._cmd_remove(args) == 1
        assert self._left(controller) == ["link", "mounted", "named", "orphan", "orphan2"]

    def test_empty_deletes_only_empty_orphans(self, controller):
        (controller.workspaces / "void").mkdir()
        (controller.workspaces / "named" / "loot.txt").unlink()  # empty, but a container still uses it
        args = SimpleNamespace(names=[], force=True, wipe=False, workspaces=True, items=[0])
        assert controller._cmd_remove(args) == 0
        assert self._left(controller) == ["link", "mounted", "named", "orphan", "orphan2"]
        assert controller._cmd_remove(SimpleNamespace(names=["orphan"], force=True, wipe=False, workspaces=True, items=[0])) == 1
        assert controller._cmd_remove(SimpleNamespace(names=[], force=True, wipe=False, workspaces=False, items=[0])) == 1
        assert "orphan" in self._left(controller)

    def test_items_deletes_orphans_with_exactly_that_many_items(self, controller):
        (controller.workspaces / "orphan2" / "more.txt").write_text("x")  # orphan: 1 item, orphan2: 2
        args = SimpleNamespace(names=[], force=True, wipe=False, workspaces=True, items=[2])
        assert controller._cmd_remove(args) == 0
        assert self._left(controller) == ["link", "mounted", "named", "orphan"]
        assert controller._cmd_remove(args) == 0  # nothing matches any more

    def test_items_accepts_several_counts(self, controller):
        (controller.workspaces / "orphan2" / "more.txt").write_text("x")  # orphan: 1 item, orphan2: 2
        (controller.workspaces / "three").mkdir()
        for name in ("a", "b", "c"):
            (controller.workspaces / "three" / name).write_text("x")
        args = SimpleNamespace(names=[], force=True, wipe=False, workspaces=True, items=[1, 2])
        assert controller._cmd_remove(args) == 0
        assert self._left(controller) == ["link", "mounted", "named", "three"]

    def test_checkbox_selection_then_confirm(self, controller):
        args = SimpleNamespace(names=[], force=False, wipe=False, workspaces=True)
        with patch("nihil.features.container_selector.select_containers", return_value=["orphan2"]) as sel, \
                patch("rich.prompt.Confirm.ask", return_value=False):
            assert controller._cmd_remove(args) == 0
        assert [row[0] for row in sel.call_args.args[1]] == ["orphan", "orphan2"]
        assert sel.call_args.kwargs["count_column"] == 1  # ITEMS, for e / 3e
        assert "orphan2" in self._left(controller)  # declined: nothing deleted
        with patch("nihil.features.container_selector.select_containers", return_value=["orphan2"]), \
                patch("rich.prompt.Confirm.ask", return_value=True):
            assert controller._cmd_remove(args) == 0
        assert self._left(controller) == ["link", "mounted", "named", "orphan"]
        controller.manager.remove_container.assert_not_called()


class TestEditorCommand:
    """$EDITOR may carry flags (e.g. 'code --wait'); the argv must split them out."""

    def test_editor_with_flags_is_split(self, monkeypatch):
        from nihil.cli.controller import NihilController
        monkeypatch.setenv("EDITOR", "code --wait")
        assert NihilController._editor_command("/tmp/x.yml") == ["code", "--wait", "/tmp/x.yml"]

    def test_plain_editor(self, monkeypatch):
        from nihil.cli.controller import NihilController
        monkeypatch.setenv("EDITOR", "nano")
        assert NihilController._editor_command("/tmp/x.yml") == ["nano", "/tmp/x.yml"]


class TestStartPresetExtraction:
    """The preset resolution split out of _cmd_start must keep the same merge rules."""

    def _controller(self):
        from nihil.cli.controller import NihilController
        from nihil.console import NihilFormatter
        c = object.__new__(NihilController)
        c.formatter = NihilFormatter(use_colors=False)
        return c

    def test_apply_preset_options_respects_explicit_args(self):
        from types import SimpleNamespace
        from nihil.cli.controller import NihilController
        args = SimpleNamespace(env=["A=1"], workspace=None, workspace_here=None,
                               network="host", browser_ui_resolution_explicit=False,
                               browser_ui_resolution=None)
        NihilController._apply_preset_options(args, {
            "env": ["B=2"],            # preset env is prepended, explicit kept
            "network": "docker",       # explicit 'host' must win
            "workspace": "/w",         # filled because unset
            "browser_ui_resolution": "1920x1080",
            "scripts": "ignored",
        })
        assert args.env == ["B=2", "A=1"]
        assert args.network == "host"
        assert args.workspace == "/w"
        assert args.browser_ui_resolution == "1920x1080"

    def test_resolve_preset_passthrough_when_none(self):
        from types import SimpleNamespace
        c = self._controller()
        c.config = SimpleNamespace(name="cfg")
        args = SimpleNamespace(preset=None)
        result = c._resolve_start_preset(args, container_existed=False, verbose=False)
        assert result == (c.config, {}, None)

    def test_resolve_preset_rejects_existing_container(self):
        from types import SimpleNamespace
        c = self._controller()
        c.config = SimpleNamespace()
        args = SimpleNamespace(preset="x")
        assert c._resolve_start_preset(args, container_existed=True, verbose=False) == 1


def test_every_variant_is_buildable():
    # The build command must know a Dockerfile for every variant (mobile was missing).
    from nihil.cli.controller import NihilController
    from nihil.features.images import VARIANTS
    mapping = NihilController._VARIANT_DOCKERFILES
    for variant in VARIANTS:
        assert variant in mapping, f"{variant} has no Dockerfile mapping"
    assert mapping["full"] == "Dockerfile"
    assert mapping["mobile"] == "Dockerfile.mobile"
    assert mapping["test"] == "Dockerfile.test"


@pytest.mark.parametrize("pull", [False, True])
def test_upgrade_skips_current_containers_silently_and_pulls_shared_image_once(pull, capsys):
    from nihil.cli.controller import NihilController

    controller = NihilController.__new__(NihilController)
    controller.formatter = MagicMock()
    controller.formatter.info.side_effect = lambda message: message
    controller.config = SimpleNamespace(x11_by_default=False, wayland_by_default=False)
    manager = controller.manager = MagicMock()
    image = SimpleNamespace(id="same", short_id="same")
    manager.get_container.side_effect = [
        SimpleNamespace(name=name, image=image, status="exited") for name in ("one", "two")
    ]
    manager.snapshot_container_config.side_effect = [
        {"image": "nihil/full:snapshot", "environment": {}},
        {"image": "nihil/full:snapshot", "environment": {}},
    ]
    manager.refresh_display_forwarding.return_value = False
    manager._variant_for_image_tag.return_value = "full"
    manager.AVAILABLE_IMAGES = {"full": "ghcr.io/thenullpigeons/full:dev"}
    manager.client.images.get.return_value = image
    args = SimpleNamespace(names=["one", "two"], pull=pull)
    assert controller._cmd_upgrade(args) == 0
    controller.formatter.section_header.assert_not_called()
    manager.recreate_container.assert_not_called()
    assert manager._pull_with_progress.call_count == int(pull)
    output = capsys.readouterr().out
    assert "already" not in output
    if not pull:
        assert output == ""
    assert "Container image:" not in output


class _SelectorFixtures:

    def _controller(self, mock_formatter, containers):
        from nihil.cli.controller import NihilController
        controller = NihilController.__new__(NihilController)
        controller.manager = MagicMock()
        controller.manager.list_containers.return_value = containers
        controller.manager.get_container.side_effect = {c.name: c for c in containers}.get
        controller.manager.is_container_image_current.return_value = False
        controller.manager.get_version_label.return_value = "1.2.0"
        controller.manager.get_container_source.return_value = "upstream"
        controller.manager.get_container_workspace_path.return_value = None
        controller.formatter = mock_formatter
        return controller

    def _container(self, name):
        c = MagicMock(status="exited", attrs={"Config": {"Image": "ghcr.io/thenullpigeons/full:latest"},
                                              "HostConfig": {"Privileged": False}})
        c.name = name
        c.image.tags = []
        return c



class TestInteractiveRemove(_SelectorFixtures):
    """nihil remove sans nom : sélection multiple par cases à cocher."""

    def test_removes_every_checked_container_after_confirm(self, mock_formatter):
        a, b, c = (self._container(n) for n in ("a", "b", "c"))
        controller = self._controller(mock_formatter, [a, b, c])
        with (
            patch("nihil.features.container_selector.select_containers", return_value=["a", "c"]),
            patch("rich.prompt.Confirm.ask", return_value=True),
            patch("nihil.cli.controller.browser_ui_clear_password"),
        ):
            rc = controller._cmd_remove(SimpleNamespace(names=[], force=False, wipe=False))
        assert rc == 0
        assert [call.args[0] for call in controller.manager.remove_container.call_args_list] == [a, c]

    def test_selector_shows_update_and_source_columns(self, mock_formatter):
        from nihil.console.formatter import NihilFormatter
        controller = self._controller(mock_formatter, [self._container("a")])
        controller.formatter = NihilFormatter()
        with patch("nihil.features.container_selector.select_containers", return_value=None) as sel:
            controller._cmd_remove(SimpleNamespace(names=[], force=False, wipe=False))
        headers, rows, _ = sel.call_args.args
        assert headers == ["NAME", "STATUS", "IMAGE", "UPDATE", "CONFIG", "SOURCE"]
        assert [str(cell) for cell in rows[0]] == ["a", "Stopped", "full:latest (1.2.0)", "Outdated", "Standard", "upstream"]

    def test_declined_confirm_or_cancel_removes_nothing(self, mock_formatter):
        controller = self._controller(mock_formatter, [self._container("a")])
        args = SimpleNamespace(names=[], force=False, wipe=False)
        with patch("nihil.features.container_selector.select_containers", return_value=["a"]), \
                patch("rich.prompt.Confirm.ask", return_value=False):
            assert controller._cmd_remove(args) == 0
        with patch("nihil.features.container_selector.select_containers", return_value=None):
            assert controller._cmd_remove(args) == 0
        controller.manager.remove_container.assert_not_called()


def test_container_selector_space_toggles_and_enter_returns_names():
    import asyncio
    from nihil.features.container_selector import ContainerSelector

    async def run(keys):
        app = ContainerSelector(["NAME"], [["a"], ["b"], ["c"]], "t")
        async with app.run_test() as pilot:
            await pilot.press(*keys)
        return app.return_value

    assert asyncio.run(run(["space", "down", "down", "space", "enter"])) == ["a", "c"]
    assert asyncio.run(run(["down", "enter"])) == ["b"]  # rien coché : ligne courante
    assert asyncio.run(run(["a", "enter"])) == ["a", "b", "c"]
    assert asyncio.run(run(["space", "q"])) is None
    assert asyncio.run(run(["G", "enter"])) == ["c"]
    assert asyncio.run(run(["G", "g", "enter"])) == ["a"]
    assert asyncio.run(run(["v", "j", "j", "space", "enter"])) == ["a", "b", "c"]  # plage visuelle
    assert asyncio.run(run(["space", "v", "j", "space", "enter"])) == ["a", "b"]  # complète la plage
    assert asyncio.run(run(["a", "v", "j", "space", "enter"])) == ["c"]  # plage entièrement cochée : décoche
    assert asyncio.run(run(["v", "escape", "j", "space", "enter"])) == ["b"]

    async def search(keys):
        app = ContainerSelector(["NAME", "IMAGE"], [["alpha", "full"], ["beta", "ad"], ["gamma", "ad"]], "t")
        async with app.run_test() as pilot:
            await pilot.press(*keys)
        return app.return_value

    # "/ad" filtre sur toutes les colonnes ; j, g, a tapés dans la recherche ne déclenchent pas d'action.
    assert asyncio.run(search(["/", "a", "d", "enter", "a", "enter"])) == ["beta", "gamma"]
    assert asyncio.run(search(["/", "g", "a", "m", "enter", "enter"])) == ["gamma"]
    # La sélection survit au filtre ; Escape vide la recherche.
    assert asyncio.run(search(["space", "/", "b", "e", "t", "enter", "space", "escape", "enter"])) == ["alpha", "beta"]
    assert asyncio.run(search(["/", "z", "z", "escape", "G", "enter"])) == ["gamma"]


class TestRemoveDropsEmptyWorkspace(_SelectorFixtures):
    """nihil remove without --wipe keeps the workspace, except an empty one nihil created itself."""

    @pytest.mark.parametrize("location, filled, kept", [
        ("nihil", False, False),  # ~/.nihil/workspaces/<name>, empty: removed
        ("nihil", True, True),    # holds files: kept
        ("user", False, True),    # --workspace / --workspace-here: never touched, even empty
    ])
    def test_only_an_empty_nihil_workspace_is_removed(self, mock_formatter, tmp_path, monkeypatch, location, filled, kept):
        monkeypatch.setattr("nihil.cli.controller.NIHIL_HOME", tmp_path / ".nihil")
        workspace = tmp_path / ".nihil" / "workspaces" / "box" if location == "nihil" else tmp_path / "Downloads"
        workspace.mkdir(parents=True)
        if filled:
            (workspace / "loot.txt").write_text("x")
        controller = self._controller(mock_formatter, [self._container("box")])
        controller.manager.get_container_workspace_path.return_value = str(workspace)
        with patch("nihil.cli.controller.browser_ui_clear_password"):
            assert controller._cmd_remove(SimpleNamespace(names=["box"], force=False, wipe=False)) == 0
        assert workspace.exists() is kept


def test_container_selector_e_checks_the_empty_rows():
    import asyncio
    from nihil.features.container_selector import ContainerSelector

    async def run(keys, count_column=1):
        app = ContainerSelector(["WORKSPACE", "ITEMS"], [["a", "0"], ["b", "3"], ["c", "0"], ["d", "12"]], "t", count_column)
        async with app.run_test() as pilot:
            await pilot.press(*keys)
        return app.return_value

    assert asyncio.run(run(["e", "enter"])) == ["a", "c"]
    assert asyncio.run(run(["down", "space", "e", "enter"])) == ["a", "b", "c"]  # keeps what was checked
    assert asyncio.run(run(["e", "e", "down", "enter"])) == ["b"]  # second press unchecks them
    assert asyncio.run(run(["/", "c", "enter", "e", "escape", "enter"])) == ["c"]  # only among the rows shown
    assert asyncio.run(run(["3", "e", "enter"])) == ["b"]  # a count typed first: exactly 3 items
    assert asyncio.run(run(["1", "2", "e", "enter"])) == ["d"]
    assert asyncio.run(run(["3", "e", "e", "enter"])) == ["a", "b", "c"]  # the count is used once
    assert asyncio.run(run(["3", "escape", "e", "enter"])) == ["a", "c"]  # Escape drops the count
    assert asyncio.run(run(["7", "e", "down", "enter"])) == ["b"]  # no row with 7 items
    assert asyncio.run(run(["/", "3", "enter", "enter"])) == ["b"]  # digits in the search box stay text
    assert asyncio.run(run(["3", "e", "down", "enter"], None)) == ["b"]  # no count column: e does nothing


class TestInteractiveUpgrade(_SelectorFixtures):
    """nihil upgrade sans nom : même sélecteur à cases à cocher que remove."""

    def _args(self, **kw):
        return SimpleNamespace(**{"names": [], "all": False, "stopped": False, "start": False, **kw})

    def test_cancel_upgrades_nothing(self, mock_formatter):
        controller = self._controller(mock_formatter, [self._container("a")])
        with patch("nihil.features.container_selector.select_containers", return_value=None) as sel:
            assert controller._cmd_upgrade(self._args()) == 0
        assert sel.call_args.args[0] == ["NAME", "STATUS", "IMAGE", "UPDATE", "CONFIG", "SOURCE"]
        controller.manager.remove_container.assert_not_called()

    def test_checked_containers_become_the_targets(self, mock_formatter):
        controller = self._controller(mock_formatter, [self._container("a"), self._container("b")])
        # --start refuse plusieurs containers : prouve que les deux noms cochés sont bien repris.
        with patch("nihil.features.container_selector.select_containers", return_value=["a", "b"]):
            assert controller._cmd_upgrade(self._args(start=True)) == 1
        controller.manager.remove_container.assert_not_called()


def test_container_selector_fuzzy_search_matches_like_nihil_history():
    from nihil.features.container_selector import _fuzzy_match
    assert _fuzzy_match("ful out", "pentest", "full:latest (1.2.0)", "Outdated")  # un mot par colonne
    assert _fuzzy_match("pnt", "pentest")  # lettres dans l'ordre, pas forcément collées
    assert not _fuzzy_match("tnp", "pentest")  # ordre inversé
    assert not _fuzzy_match("pentout", "pentest", "Outdated")  # un mot ne s'étale pas sur deux colonnes
    assert _fuzzy_match("", "anything")


class TestResourcesUpdate:
    """`nihil resources update` rafraîchit les outils sans bloquer les pulls suivants."""

    UPDATE_STUB = (
        "import pathlib, sys\n"
        "if sys.argv[-1] == 'url':\n"
        "    root = pathlib.Path(__file__).resolve().parents[1]\n"
        "    (root / 'tool.bin').write_text('latest-from-tool-author')\n"
        "    print('fetch   tool: wrote tool.bin')\n"
    )
    CATALOG = '[[resource]]\nid = "tool"\nkind = "url"\ntarget = "tool.bin"\nurl = "x"\n'

    @staticmethod
    def _git(cwd, *args):
        import subprocess
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        return subprocess.run(
            ["git", *identity, *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    def _setup(self, tmp_path):
        """Un dépôt amont, son clone, et un controller pointé sur le clone."""
        import shutil
        from contextlib import nullcontext
        from nihil.cli.controller import NihilController

        if not shutil.which("git"):
            pytest.skip("git is required")

        upstream, clone = tmp_path / "upstream", tmp_path / "clone"
        (upstream / "catalog").mkdir(parents=True)
        (upstream / "scripts").mkdir()
        (upstream / "catalog" / "resources.toml").write_text(self.CATALOG)
        (upstream / "scripts" / "update.py").write_text(self.UPDATE_STUB)
        (upstream / "tool.bin").write_text("v1")
        (upstream / "notes.txt").write_text("upstream")
        self._git(upstream, "init", "--quiet", "-b", "main")
        self._git(upstream, "add", "-A")
        self._git(upstream, "commit", "--quiet", "-m", "v1")
        self._git(tmp_path, "clone", "--quiet", str(upstream), str(clone))

        controller = object.__new__(NihilController)
        controller.formatter = MagicMock()
        controller._loading = lambda message: nullcontext()
        controller.config = SimpleNamespace(nihil_resources_path=clone, image_channel="main")
        return upstream, clone, controller

    def test_clone_follows_the_image_channel(self, tmp_path):
        upstream, clone, controller = self._setup(tmp_path)
        self._git(upstream, "switch", "--quiet", "-c", "dev")
        (upstream / "dev-only.txt").write_text("dev")
        self._git(upstream, "add", "-A")
        self._git(upstream, "commit", "--quiet", "-m", "dev work")
        self._git(upstream, "switch", "--quiet", "main")

        controller.config.image_channel = "dev"
        assert controller._resources_update(pinned=True) == 0
        assert self._git(clone, "branch", "--show-current") == "dev"
        assert (clone / "dev-only.txt").exists()

        controller.config.image_channel = "main"
        assert controller._resources_update(pinned=True) == 0
        assert self._git(clone, "branch", "--show-current") == "main"
        assert not (clone / "dev-only.txt").exists()

        # Une branche de travail n'est jamais quittée.
        self._git(clone, "switch", "--quiet", "-c", "my-work")
        controller.config.image_channel = "dev"
        assert controller._resources_follow_channel(clone) == 0
        assert self._git(clone, "branch", "--show-current") == "my-work"

    def test_rewritten_upstream_history_resets_the_clone(self, tmp_path):
        upstream, clone, controller = self._setup(tmp_path)
        old_head = self._git(clone, "rev-parse", "HEAD")

        # Historique réécrit en amont : plus aucun commit en commun avec le clone.
        self._git(upstream, "commit", "--quiet", "--amend", "-m", "rewritten")

        assert controller._resources_update(pinned=True) == 0
        assert self._git(clone, "rev-parse", "HEAD") == self._git(upstream, "rev-parse", "HEAD")
        backups = self._git(clone, "branch", "--list", "nihil-backup-*", "--format=%(objectname)")
        assert backups == old_head

    def test_reset_never_discards_uncommitted_work(self, tmp_path):
        upstream, clone, controller = self._setup(tmp_path)
        old_head = self._git(clone, "rev-parse", "HEAD")
        (clone / "notes.txt").write_text("my local work")
        self._git(upstream, "commit", "--quiet", "--amend", "-m", "rewritten")

        assert controller._resources_update(pinned=True) != 0
        assert (clone / "notes.txt").read_text() == "my local work"
        assert self._git(clone, "rev-parse", "HEAD") == old_head

    def test_refreshed_tools_do_not_block_the_next_pull(self, tmp_path):
        upstream, clone, controller = self._setup(tmp_path)

        # Premier update : le fichier suivi par git est réécrit avec la dernière version.
        assert controller._resources_update() == 0
        assert (clone / "tool.bin").read_text() == "latest-from-tool-author"

        # nihil-resources publie ensuite une nouvelle version du même fichier.
        (upstream / "tool.bin").write_text("v2")
        self._git(upstream, "commit", "--quiet", "-am", "v2")

        assert controller._resources_update() == 0
        assert self._git(clone, "rev-parse", "HEAD") == self._git(upstream, "rev-parse", "HEAD")
        assert (clone / "tool.bin").read_text() == "latest-from-tool-author"

        # --pinned : retour au contenu exact du dépôt, sans rien re-télécharger.
        assert controller._resources_update(pinned=True) == 0
        assert (clone / "tool.bin").read_text() == "v2"

    @pytest.mark.parametrize("pinned", [False, True])
    def test_pinned_keeps_submodules_on_recorded_commits(self, tmp_path, pinned):
        from contextlib import nullcontext
        from nihil.cli.controller import NihilController

        controller = object.__new__(NihilController)
        controller.formatter = MagicMock()
        controller._loading = lambda message: nullcontext()

        with patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stderr="")) as run:
            assert controller._nihil_resources_pull(tmp_path, quiet=True, pinned=pinned) == 0

        submodules = run.call_args_list[1].args[0]
        assert submodules[3:7] == ["submodule", "update", "--init", "--recursive"]
        assert ("--remote" in submodules) is not pinned


def test_resources_pull_explains_diverged_history(tmp_path, capsys):
    """Upstream history rewritten and local edits block the automatic reset: the hint explains the resync."""
    import subprocess
    from nihil.cli.controller import NihilController

    def git(*args, cwd=tmp_path):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       cwd=cwd, check=True, capture_output=True)

    upstream, clone = tmp_path / "upstream", tmp_path / "clone"
    git("init", "-q", "-b", "main", str(upstream))
    (upstream / "a").write_text("1")
    git("add", "a", cwd=upstream)
    git("commit", "-qm", "one", cwd=upstream)
    git("clone", "-q", str(upstream), str(clone))
    git("commit", "-q", "--amend", "-m", "one (rewritten)", cwd=upstream)
    (clone / "a").write_text("local edit")  # _resources_reset_to_remote refuses to discard it

    controller = object.__new__(NihilController)
    controller.formatter = MagicMock(error=str, warning=str, info=str)
    controller._loading = MagicMock()

    assert controller._nihil_resources_pull(clone) != 0
    hint = capsys.readouterr().err.splitlines()[-1]
    assert "diverged" in hint
    git("fetch", "-q", "origin", cwd=clone)
    git("reset", "-q", "--hard", "@{upstream}", cwd=clone)
    log = subprocess.run(["git", "log", "--format=%s"], cwd=clone, capture_output=True, text=True).stdout
    assert log.strip() == "one (rewritten)"

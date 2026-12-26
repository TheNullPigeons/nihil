#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests pour nihil.cli.parser (create_parser, sous-commandes, arguments)."""

import pytest

from nihil.cli.parser import create_parser


class TestCreateParser:
    """Parser CLI créé correctement."""

    def test_parser_prog(self):
        parser = create_parser()
        assert parser.prog == "nihil"

    def test_version_action(self):
        parser = create_parser()
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["--version"])
        assert exc.value.code == 0

    def test_subparsers_required_commands(self):
        parser = create_parser()
        # Sans argument de sous-commande, command est None
        args = parser.parse_args([])
        assert args.command is None

    def test_parse_info(self):
        parser = create_parser()
        args = parser.parse_args(["info"])
        assert args.command == "info"

    def test_legacy_info_short_container_argument(self):
        args = create_parser().parse_args(["info", "-c", "demo"])
        assert args.container == "demo"
        assert args.containers is False

    @pytest.mark.parametrize("option", ["-c", "--containers"])
    def test_parse_info_containers_only(self, option):
        args = create_parser().parse_args(["info", option])
        assert args.containers is True

    def test_parse_start_minimal(self):
        parser = create_parser()
        args = parser.parse_args(["start", "myname"])
        assert args.command == "start"
        assert args.name == "myname"
        assert args.privileged is None
        assert args.network is None  # None = use config default (fallback: host)

    def test_parse_start_with_options(self):
        parser = create_parser()
        args = parser.parse_args([
            "start", "box", "--privileged", "--network", "docker",
            "--image", "web", "--browser-ui", "--no-shell",
        ])
        assert args.command == "start"
        assert args.name == "box"
        assert args.privileged is True
        assert args.network == "docker"
        assert args.image == "web"
        assert args.browser_ui is True
        assert args.browser_ui_resolution == "1280x720"
        assert args.no_shell is True

    def test_parse_start_browser_ui_resolution(self):
        args = create_parser().parse_args(["start", "box", "--browser-ui", "--browser-ui-resolution", "1920x1080"])
        assert args.browser_ui_resolution == "1920x1080"

    def test_parse_start_tmux(self):
        parser = create_parser()
        args = parser.parse_args(["start", "box", "--tmux"])
        assert args.command == "start"
        assert args.name == "box"
        assert args.tmux is True

    def test_parse_start_zellij(self):
        args = create_parser().parse_args(["start", "box", "--zellij"])
        assert args.zellij is True
        assert args.tmux is None

    def test_tmux_and_zellij_are_exclusive(self):
        with pytest.raises(SystemExit):
            create_parser().parse_args(["start", "box", "--tmux", "--zellij"])

    def test_parse_start_disable_display(self):
        parser = create_parser()
        args = parser.parse_args(["start", "box", "--disable-x11", "--disable-wayland"])
        assert args.command == "start"
        assert args.name == "box"
        assert args.disable_x11 is True
        assert args.disable_wayland is True

    def test_parse_start_vpn_without_file(self):
        parser = create_parser()
        args = parser.parse_args(["start", "box", "--vpn"])
        assert args.command == "start"
        assert args.name == "box"
        assert args.vpn is True

    def test_parse_start_vpn_with_file(self):
        parser = create_parser()
        args = parser.parse_args(["start", "box", "--vpn", "~/vpn/client.ovpn"])
        assert args.command == "start"
        assert args.name == "box"
        assert args.vpn == "~/vpn/client.ovpn"

    def test_examples_are_out_of_help(self, capsys):
        parser = create_parser()
        assert "nihil start pentest" not in parser.format_help()
        with pytest.raises(SystemExit) as exit_info:
            parser.parse_args(["--examples"])
        assert exit_info.value.code == 0
        assert "nihil start pentest --privileged" in capsys.readouterr().out

    def test_examples_parse_and_stay_aligned(self):
        from nihil.cli.parser import EXAMPLES
        parser = create_parser()
        for line in EXAMPLES.splitlines()[1:]:
            if not line.startswith("  nihil ") or "  " not in line[2:]:
                continue  # long command, description on the next line
            assert line[38] == " " and line[39] != " ", line
            command = line[2:39].split()
            if command[1] == "start":
                parser.parse_args(command[1:])

    def test_parse_stop(self):
        parser = create_parser()
        args = parser.parse_args(["stop", "c1"])
        assert args.command == "stop"
        assert args.names == ["c1"]

    def test_parse_stop_multiple(self):
        parser = create_parser()
        args = parser.parse_args(["stop", "a", "b", "c"])
        assert args.command == "stop"
        assert args.names == ["a", "b", "c"]

    def test_parse_remove(self):
        parser = create_parser()
        args = parser.parse_args(["remove", "a", "b", "--force"])
        assert args.command == "remove"
        assert args.names == ["a", "b"]
        assert args.force is True
        assert args.workspaces is False
        assert args.items is None
        assert parser.parse_args(["remove", "--workspaces"]).workspaces is True
        assert parser.parse_args(["remove", "--workspaces", "--empty"]).items == [0]
        assert parser.parse_args(["remove", "--workspaces", "--items", "3"]).items == [3]
        assert parser.parse_args(["remove", "--workspaces", "--items", "3,1, 2,1"]).items == [1, 2, 3]
        for bad in ("1,x", "", "1,,2", "-1"):
            with pytest.raises(SystemExit):
                parser.parse_args(["remove", "--workspaces", "--items", bad])

    def test_parse_exec(self):
        parser = create_parser()
        args = parser.parse_args(["exec", "c1", "bash"])
        assert args.name == "c1"
        # exec_command (nargs="*") contient la commande à exécuter
        assert args.exec_command == ["bash"]
        assert args.command == "exec"

    def test_parse_exec_with_env(self):
        parser = create_parser()
        args = parser.parse_args(["exec", "c1", "-e", "A=1", "--env", "B", "--", "env"])
        assert args.env == ["A=1", "B"]
        assert args.exec_command == ["env"]

    def test_parse_install(self):
        parser = create_parser()
        args = parser.parse_args(["install", "full"])
        assert args.command == "install"
        assert args.images == ["full"]

    def test_parse_install_ctf(self):
        parser = create_parser()
        args = parser.parse_args(["install", "defender"])
        assert args.command == "install"
        assert args.images == ["defender"]

    def test_parse_start_image_ctf(self):
        parser = create_parser()
        args = parser.parse_args(["start", "lab", "--image", "defender"])
        assert args.command == "start"
        assert args.name == "lab"
        assert args.image == "defender"

    def test_parse_update_ctf(self):
        parser = create_parser()
        args = parser.parse_args(["update", "defender"])
        assert args.command == "update"
        assert args.image == "defender"

    def test_parse_upgrade_default_no_pull(self):
        parser = create_parser()
        args = parser.parse_args(["upgrade", "pentest"])
        assert args.command == "upgrade"
        assert args.names == ["pentest"]
        assert args.pull is False
        assert args.force is False

    def test_parse_upgrade_with_pull(self):
        parser = create_parser()
        args = parser.parse_args(["upgrade", "pentest", "--pull"])
        assert args.pull is True

    def test_parse_upgrade_all(self):
        parser = create_parser()
        args = parser.parse_args(["upgrade", "--all"])
        assert args.all is True
        assert args.names == []

    def test_parse_upgrade_start(self):
        parser = create_parser()
        args = parser.parse_args(["upgrade", "pentest", "--start"])
        assert args.start is True
        assert args.names == ["pentest"]

    def test_parse_upgrade_with_config_options(self):
        parser = create_parser()
        args = parser.parse_args([
            "upgrade", "pentest", "--privileged", "--network", "docker", "-w", "/tmp/workspace"
        ])
        assert args.command == "upgrade"
        assert args.names == ["pentest"]
        assert args.privileged is True
        assert args.standard is False
        assert args.network == "docker"
        assert args.workspace == "/tmp/workspace"

    def test_parse_upgrade_with_standard_and_workspace_here_short_option(self):
        parser = create_parser()
        args = parser.parse_args(["upgrade", "pentest", "--standard", "-W"])
        assert args.standard is True
        assert args.privileged is False
        assert args.workspace_here is True

    def test_parse_upgrade_with_env(self):
        parser = create_parser()
        args = parser.parse_args(["upgrade", "pentest", "-e", "TOKEN=abc", "--env", "HOME_VAR"])
        assert args.env == ["TOKEN=abc", "HOME_VAR"]

    @pytest.mark.parametrize("command", ["start", "upgrade"])
    def test_parse_hostname(self, command):
        parser = create_parser()
        assert parser.parse_args([command, "pentest"]).hostname is None
        assert parser.parse_args([command, "pentest", "--hostname", "DESKTOP-K4T2Q9"]).hostname == "DESKTOP-K4T2Q9"
        assert parser.parse_args([command, "pentest", "--hostname", "a" * 64]).hostname == "a" * 64
        for invalid in ("a" * 65, "-ws01", "ws01.", "ws 01", "ws;id", ""):
            with pytest.raises(SystemExit):
                parser.parse_args([command, "pentest", "--hostname", invalid])

    def test_parse_tools_ctf(self):
        parser = create_parser()
        args = parser.parse_args(["tools", "defender"])
        assert args.command == "tools"
        assert args.image == "defender"

    def test_parse_doctor(self):
        parser = create_parser()
        args = parser.parse_args(["doctor"])
        assert args.command == "doctor"

    def test_parse_images(self):
        parser = create_parser()
        args = parser.parse_args(["images"])
        assert args.command == "images"

    def test_parse_image_list(self):
        parser = create_parser()
        args = parser.parse_args(["image", "list"])
        assert args.command == "image"
        assert args.image_action == "list"

    def test_parse_completion(self):
        parser = create_parser()
        args = parser.parse_args(["completion", "zsh"])
        assert args.command == "completion"
        assert args.shell == "zsh"


@pytest.mark.parametrize("command", [["build", "full"], ["image", "build", "all"]])
def test_allow_tool_failures_is_opt_in(command):
    parser = create_parser()
    assert parser.parse_args(command).allow_tool_failures is False
    assert parser.parse_args([*command, "--allow-tool-failures"]).allow_tool_failures is True


def test_tui_command_opens_nht(monkeypatch):
    from nihil.cli.controller import NihilController
    import nihil.tui.app as tui
    monkeypatch.setattr(tui, "main", lambda: 7)
    controller = NihilController.__new__(NihilController)
    controller.parser = create_parser()
    assert controller.run(["tui"]) == 7

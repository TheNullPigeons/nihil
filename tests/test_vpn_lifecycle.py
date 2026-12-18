from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from nihil.cli.controller import NihilController
from nihil.cli.parser import create_parser
from nihil.manager.manager import NihilManager
from nihil.utils.platform_info import DockerEngine


@pytest.mark.parametrize("ready", [True, False])
def test_legacy_start_waits_without_launching_openvpn(ready):
    manager = object.__new__(NihilManager)
    manager.wait_for_vpn = MagicMock(return_value=ready)
    container = MagicMock()
    container.attrs = {"Config": {"Env": ["NIHIL_VPN=1"]}}

    assert manager.start_vpn(container) is ready
    manager.wait_for_vpn.assert_called_once_with(container)
    container.exec_run.assert_not_called()


def test_managed_start_launches_openvpn():
    manager = object.__new__(NihilManager)
    manager.wait_for_vpn = MagicMock(return_value=True)
    container = MagicMock()
    container.attrs = {"Config": {"Env": ["NIHIL_VPN=managed"]}}

    assert manager.start_vpn(container) is True
    container.exec_run.assert_any_call(
        ["openvpn", "--log-append", "/var/log/nihil/vpn.log",
         "--config", "/opt/nihil/vpn/client.ovpn"], detach=True,
    )


def test_managed_start_passes_credentials_in_file():
    import io, tarfile
    manager = object.__new__(NihilManager)
    manager.wait_for_vpn = MagicMock(return_value=True)
    container = MagicMock()
    container.attrs = {"Config": {"Env": ["NIHIL_VPN=managed"]}}

    assert manager.start_vpn(container, auth=("alice", "s3cret")) is True
    path, archive = container.put_archive.call_args.args
    member = tarfile.open(fileobj=io.BytesIO(archive)).getmembers()[0]
    assert (path, member.name, member.mode) == ("/tmp", "nihil_vpn_auth", 0o600)
    container.exec_run.assert_any_call(
        ["openvpn", "--log-append", "/var/log/nihil/vpn.log",
         "--config", "/opt/nihil/vpn/client.ovpn",
         "--auth-user-pass", "/tmp/nihil_vpn_auth"], detach=True,
    )
    cleanup = container.exec_run.call_args.args[0]
    assert "auth-nocache" in cleanup[2] and "rm -f /tmp/nihil_vpn_auth" in cleanup[2]
    assert cleanup[-1] == "/opt/nihil/vpn/client.ovpn"


def test_credentials_file_kept_while_openvpn_may_still_need_it():
    manager = object.__new__(NihilManager)
    manager.wait_for_vpn = MagicMock(return_value=False)
    container = MagicMock()
    container.attrs = {"Config": {"Env": ["NIHIL_VPN=managed"]}}

    assert manager.start_vpn(container, auth=("alice", "s3cret")) is False
    assert not any("rm -f" in " ".join(c.args[0]) for c in container.exec_run.call_args_list)


@pytest.mark.parametrize("argv, expected", [
    ([], None),
    (["--vpn-user", "alice", "--vpn-pass", "pw"], ("alice", "pw")),
])
def test_vpn_auth_from_args(argv, expected):
    args = create_parser().parse_args(["start", "box"] + argv)
    assert NihilController._vpn_auth(None, args) == expected


def test_vpn_auth_prompts_for_missing_password(monkeypatch):
    monkeypatch.setattr("getpass.getpass", lambda prompt: "typed")
    args = create_parser().parse_args(["start", "box", "--vpn-user", "alice"])
    assert NihilController._vpn_auth(None, args) == ("alice", "typed")


def test_vpn_pass_without_user_is_rejected():
    args = create_parser().parse_args(["start", "box", "--vpn-pass", "pw"])
    with pytest.raises(ValueError):
        NihilController._vpn_auth(None, args)


def test_logged_shell_sets_recording_prompt_flag(controller):
    args = create_parser().parse_args(["start", "box", "--log"])

    assert controller._cmd_start(args) == 0

    command = controller.manager.exec_in_container.call_args.args[1]
    assert "asciinema rec" in command
    assert "--command 'NIHIL_SESSION_RECORDING=1 zsh'" in command


def test_start_shows_loading_status_while_browser_ui_starts(controller, monkeypatch):
    controller.config.default_privileged = False
    container = controller.manager.get_container.return_value
    container.name = "box"
    container.attrs["Config"]["Env"] = ["NIHIL_BROWSER_UI=1", "NIHIL_BROWSER_UI_PORT=6979"]
    container.exec_run.return_value = (0, b"Starting Browser UI")
    monkeypatch.setattr("nihil.cli.controller.browser_ui_is_page_ready", lambda port: port == 6979)
    args = create_parser().parse_args(["start", "box"])

    status = MagicMock()
    loading = MagicMock(return_value=status)
    monkeypatch.setattr(controller, "_loading", loading)
    monkeypatch.setattr(controller, "_print_container_info", MagicMock())
    assert controller._cmd_start(args) == 0

    loading.assert_called_once_with("Starting Browser UI...")
    status.update.assert_called_once_with("[cyan]Starting Browser UI...[/]")


def test_browser_ui_timeout_reports_last_step(controller, monkeypatch):
    controller.config.default_privileged = False
    container = controller.manager.get_container.return_value
    container.name = "box"
    container.attrs["Config"]["Env"] = ["NIHIL_BROWSER_UI=1", "NIHIL_BROWSER_UI_PORT=6979"]
    container.exec_run.return_value = (0, b"Installing desktop packages")
    monkeypatch.setattr("nihil.cli.controller.browser_ui_is_page_ready", lambda port: False)
    clock = iter(range(0, 1000, 100))
    monkeypatch.setattr("nihil.cli.controller.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("nihil.cli.controller.time.sleep", lambda _: None)
    monkeypatch.setattr(controller, "_loading", MagicMock())
    monkeypatch.setattr(controller, "_print_container_info", MagicMock())

    assert controller._cmd_start(create_parser().parse_args(["start", "box"])) == 0

    message = controller.formatter.warning.call_args.args[0]
    assert "Installing desktop packages" in message
    assert "docker exec box cat /tmp/nihil_browser_ui_status" in message


@pytest.fixture
def controller(monkeypatch):
    ctrl = object.__new__(NihilController)
    ctrl.config = SimpleNamespace(
        default_network="docker", x11_by_default=False, wayland_by_default=False,
        my_resources_enabled=False, nihil_resources_enabled=False,
        logging_always_enable=False, default_workspace=None,
        default_shell="zsh", auto_check_updates=False,
    )
    ctrl.formatter = MagicMock()
    ctrl.manager = MagicMock()
    container = ctrl.manager.get_container.return_value
    container.status = "exited"
    container.attrs = {"Config": {"Env": ["NIHIL_VPN=managed"]},
                       "HostConfig": {"NetworkMode": "bridge"}}
    ctrl.manager.wait_for_vpn.return_value = False
    ctrl._start_vpn_with_feedback = MagicMock()
    monkeypatch.setattr("nihil.utils.platform_info.get_docker_engine", lambda _: DockerEngine.NATIVE)
    return ctrl


@pytest.mark.parametrize("no_shell", [False, True])
def test_session_vpn_starts_once_with_or_without_shell(controller, tmp_path, no_shell):
    vpn = tmp_path / "client.ovpn"
    vpn.write_text("client\n")
    args = create_parser().parse_args(
        ["start", "box", "--vpn", str(vpn)] + (["--no-shell"] if no_shell else [])
    )
    assert controller._cmd_start(args) == 0
    container = controller.manager.get_container.return_value
    controller._start_vpn_with_feedback.assert_called_once_with(
        container, config_path="/tmp/nihil_vpn.ovpn", auth=None,
    )
    assert controller.manager.exec_in_container.called is not no_shell
    if not no_shell:
        assert "killall openvpn" in controller.manager.exec_in_container.call_args.args[1]


@pytest.mark.parametrize("ready", [False, True])
def test_legacy_session_waits_for_entrypoint_before_replacement(controller, tmp_path, ready):
    vpn = tmp_path / "client.ovpn"
    vpn.write_text("client\n")
    container = controller.manager.get_container.return_value
    container.attrs["Config"]["Env"] = ["NIHIL_VPN=1"]
    controller.manager.wait_for_vpn.return_value = ready
    args = create_parser().parse_args(["start", "box", "--vpn", str(vpn), "--no-shell"])

    assert controller._cmd_start(args) == (0 if ready else 1)
    controller.manager.wait_for_vpn.assert_called_once_with(container)
    if ready:
        controller.manager.stop_vpn.assert_called_once_with(container)
        controller._start_vpn_with_feedback.assert_called_once()
    else:
        container.exec_run.assert_not_called()
        controller.manager.copy_file_into_container.assert_not_called()
        controller._start_vpn_with_feedback.assert_not_called()


@pytest.mark.parametrize("vpn_flag", ["managed", "1"])
@pytest.mark.parametrize("status", ["running", "exited"])
@pytest.mark.parametrize("start", [False, True])
def test_upgrade_checks_vpn_before_opening_shell(controller, vpn_flag, status, start):
    container = controller.manager.get_container.return_value
    container.status = status
    controller.manager.snapshot_container_config.return_value = {
        "name": "box", "image": "nihil/full:latest", "privileged": False,
        "volumes": {}, "network_mode": "bridge",
        "environment": {"NIHIL_VPN": vpn_flag},
    }
    controller.manager.refresh_display_forwarding.return_value = False
    controller.manager.extract_container_data.return_value = {}
    controller.manager._variant_for_image_tag.return_value = None
    controller._resolve_display_forwarding = MagicMock(return_value=(False, False, []))
    upgraded = controller.manager.recreate_container.return_value
    upgraded.status = "running"
    upgraded.attrs = {"Config": {"Env": [f"NIHIL_VPN={vpn_flag}"]}}
    args = create_parser().parse_args(["upgrade", "box", "--force"] + (["--start"] if start else []))

    assert controller._cmd_upgrade(args) == 0
    if status == "running" or start:
        controller.manager.start_container.assert_called_once_with(upgraded)
        controller.manager.wait_for_vpn.assert_called_once_with(upgraded, timeout=2)
        controller._start_vpn_with_feedback.assert_called_once_with(upgraded, auth=None)
    else:
        controller.manager.start_container.assert_not_called()
        controller.manager.wait_for_vpn.assert_not_called()
        controller._start_vpn_with_feedback.assert_not_called()
    if start:
        controller.manager.exec_in_container.assert_called_once_with(upgraded, "zsh")
    else:
        controller.manager.exec_in_container.assert_not_called()


def _vpn_container(cid, name, digest, running_config="/opt/nihil/vpn/client.ovpn", tun=True, wg_iface=None):
    container = MagicMock()
    container.id, container.name = cid, name
    container.attrs = {"HostConfig": {"Devices": [{"PathOnHost": "/dev/net/tun"}] if tun else None}}

    def exec_run(cmd, **_):
        if cmd[0] == "pgrep":
            if running_config is None:
                return 1, b""
            return 0, f"42 openvpn --log-append /var/log/nihil/vpn.log --config {running_config}\n".encode()
        if cmd[0] == "sha256sum":
            return (0, f"{digest}  {cmd[1]}\n".encode()) if digest else (1, b"")
        if cmd[0] == "ip":
            return (0, b"") if cmd[-1] == wg_iface else (1, b"")
        return 0, b""

    container.exec_run.side_effect = exec_run
    return container


def test_find_vpn_conflicts_reports_other_containers_with_same_config():
    manager = object.__new__(NihilManager)
    target = _vpn_container("t", "target", "abc", running_config=None)
    others = [
        target,
        _vpn_container("a", "same", "abc", running_config="/tmp/nihil_vpn.ovpn"),
        _vpn_container("b", "different", "def"),
        _vpn_container("c", "vpn-down", "abc", running_config=None),
        _vpn_container("d", "no-tun", "abc", tun=False),
    ]
    manager.list_containers = MagicMock(return_value=others)

    assert manager.find_vpn_conflicts(target, "/opt/nihil/vpn/client.ovpn") == ["same"]
    manager.list_containers.assert_called_once_with(all=False)


def test_find_vpn_conflicts_skips_scan_when_config_unreadable():
    manager = object.__new__(NihilManager)
    manager.list_containers = MagicMock()
    target = _vpn_container("t", "target", None)

    assert manager.find_vpn_conflicts(target, "/opt/nihil/vpn/client.ovpn") == []
    manager.list_containers.assert_not_called()


@pytest.mark.parametrize("conflicts", [[], ["other"]])
def test_start_vpn_warns_on_conflicting_config(conflicts):
    ctrl = object.__new__(NihilController)
    ctrl.formatter = MagicMock()
    ctrl.manager = MagicMock()
    ctrl.manager.find_vpn_conflicts.return_value = conflicts
    ctrl.manager.start_vpn.return_value = True
    ctrl.manager.managed_vpn_config.return_value = "/opt/nihil/vpn/client.ovpn"
    ctrl._loading = MagicMock()
    container = MagicMock()

    ctrl._start_vpn_with_feedback(container)

    ctrl.manager.find_vpn_conflicts.assert_called_once_with(container, "/opt/nihil/vpn/client.ovpn")
    assert ctrl.formatter.warning.called == bool(conflicts)
    if conflicts:
        assert "other" in ctrl.formatter.warning.call_args.args[0]
    ctrl.manager.start_vpn.assert_called_once()


def _wg_container():
    container = MagicMock()
    container.attrs = {"Config": {"Env": ["NIHIL_VPN=managed", "NIHIL_VPN_TYPE=wireguard"]}}
    container.exec_run.return_value = (0, b"")
    return container


def test_start_vpn_wireguard_runs_wg_quick_and_waits_for_its_interface():
    manager = object.__new__(NihilManager)
    container = _wg_container()
    manager.wait_for_vpn = MagicMock(return_value=True)

    assert manager.start_vpn(container, config_path="/tmp/nihil_vpn.conf") is True

    commands = [c.args[0] for c in container.exec_run.call_args_list]
    up = [cmd for cmd in commands if cmd[:2] == ["sh", "-c"] and "wg-quick up" in cmd[2]]
    assert len(up) == 1 and up[0][3:] == ["sh", "/tmp/nihil_vpn.conf"]
    assert not any(cmd[0] == "openvpn" for cmd in commands)
    manager.wait_for_vpn.assert_called_once_with(container, interface="nihil_vpn")


def test_wait_for_vpn_defaults_to_managed_wireguard_interface():
    manager = object.__new__(NihilManager)
    container = _wg_container()

    assert manager.wait_for_vpn(container, timeout=1) is True
    assert container.exec_run.call_args.args[0][-1] == "wg0"


def test_start_vpn_with_feedback_ignores_auth_for_wireguard():
    ctrl = object.__new__(NihilController)
    ctrl.formatter = MagicMock()
    ctrl.manager = MagicMock()
    ctrl.manager.find_vpn_conflicts.return_value = []
    ctrl.manager.managed_vpn_config.return_value = "/opt/nihil/vpn/wg0.conf"
    ctrl._loading = MagicMock()
    container = MagicMock()

    ctrl._start_vpn_with_feedback(container, auth=("alice", "secret"))

    ctrl.manager.start_vpn.assert_called_once_with(container, config_path="/opt/nihil/vpn/wg0.conf", auth=None)
    assert "WireGuard" in ctrl.formatter.warning.call_args_list[0].args[0]


def test_session_wireguard_copies_conf_and_tears_down_with_wg_quick(controller, tmp_path):
    vpn = tmp_path / "htb.conf"
    vpn.write_text("[Interface]\n")
    container = controller.manager.get_container.return_value
    container.attrs["Config"]["Env"] = []
    controller.manager.container_has_tun.return_value = True
    controller.manager.copy_file_into_container.return_value = True
    args = create_parser().parse_args(["start", "box", "--vpn", str(vpn)])

    assert controller._cmd_start(args) == 0
    controller.manager.copy_file_into_container.assert_called_once_with(container, str(vpn.resolve()), "/tmp/nihil_vpn.conf")
    controller.manager.stop_vpn.assert_called_once_with(container)
    controller._start_vpn_with_feedback.assert_called_once()
    shell = controller.manager.exec_in_container.call_args.args[1]
    assert "wg-quick down" in shell and "sh /tmp/nihil_vpn.conf >/dev/null" in shell


@pytest.mark.parametrize("env,expected", [
    (["NIHIL_VPN=managed", "NIHIL_VPN_TYPE=wireguard"], "Enabled (WireGuard)"),
    (["NIHIL_VPN=managed"], "Enabled (OpenVPN)"),
])
def test_container_recap_shows_vpn_type(env, expected, capsys):
    ctrl = object.__new__(NihilController)
    ctrl.manager = MagicMock()
    ctrl.manager.short_image_name.return_value = "full:dev"
    ctrl.manager.get_version_label.return_value = None
    ctrl.config = MagicMock()
    ctrl.formatter = MagicMock()
    container = MagicMock()
    container.name, container.short_id = "box", "abc"
    container.image.tags = ["full:dev"]
    container.attrs = {"HostConfig": {"NetworkMode": "bridge"}, "Mounts": [], "Config": {"Env": env}}

    ctrl._print_container_info(container, SimpleNamespace(vpn=None))

    out = capsys.readouterr().out
    assert expected in out
    assert "NIHIL_VPN_TYPE" not in out


def test_wait_for_vpn_stops_as_soon_as_openvpn_dies(monkeypatch):
    manager = object.__new__(NihilManager)
    container = MagicMock()
    container.attrs = {"Config": {"Env": ["NIHIL_VPN=managed"]}}
    container.exec_run.return_value = (1, b"")  # no tun0, no openvpn process
    monkeypatch.setattr("nihil.manager.manager.time.sleep", MagicMock(side_effect=AssertionError("waited")))

    assert manager.wait_for_vpn(container, timeout=30, process="openvpn") is False
    assert container.exec_run.call_args.args[0] == ["pgrep", "-x", "openvpn"]


def test_start_vpn_wireguard_failure_returns_without_waiting():
    manager = object.__new__(NihilManager)
    container = _wg_container()
    container.exec_run.return_value = (1, b"")
    manager.wait_for_vpn = MagicMock()

    assert manager.start_vpn(container, config_path="/opt/nihil/vpn/wg0.conf") is False
    manager.wait_for_vpn.assert_not_called()


def test_failed_vpn_prints_log_tail(capsys):
    ctrl = object.__new__(NihilController)
    ctrl.formatter = MagicMock()
    ctrl.manager = MagicMock()
    ctrl.manager.find_vpn_conflicts.return_value = []
    ctrl.manager.managed_vpn_config.return_value = "/opt/nihil/vpn/client.ovpn"
    ctrl.manager.start_vpn.return_value = False
    ctrl.manager.vpn_log_tail.return_value = "AUTH_FAILED"
    ctrl._loading = MagicMock()

    ctrl._start_vpn_with_feedback(MagicMock())

    assert "tun0" in ctrl.formatter.warning.call_args.args[0]
    assert "AUTH_FAILED" in capsys.readouterr().out


def test_running_vpn_sessions_include_wireguard_tunnels():
    manager = object.__new__(NihilManager)
    containers = [
        _vpn_container("a", "wg-box", "k1", running_config=None, wg_iface="wg0"),
        _vpn_container("b", "session-box", "k2", running_config=None, wg_iface="nihil_vpn"),
        _vpn_container("c", "idle", "k3", running_config=None),
    ]
    manager.list_containers = MagicMock(return_value=containers)

    assert manager.running_vpn_sessions() == [("wg-box", "k1"), ("session-box", "k2")]
    sha_calls = [c.args[0] for c in containers[0].exec_run.call_args_list if c.args[0][0] == "sha256sum"]
    assert sha_calls == [["sha256sum", "/opt/nihil/vpn/wg0.conf"]]


def test_container_recap_masks_secret_env_values(capsys):
    ctrl = object.__new__(NihilController)
    ctrl.manager = MagicMock()
    ctrl.manager.short_image_name.return_value = "full:dev"
    ctrl.manager.get_version_label.return_value = None
    ctrl.config = MagicMock()
    ctrl.formatter = MagicMock()
    container = MagicMock()
    container.name, container.short_id = "box", "abc"
    container.image.tags = ["full:dev"]
    env = ["TARGET=10.0.0.5", "API_TOKEN=tok123", "DB_PASSWORD=hunter2", "aws_secret_access_key=xyz"]
    container.attrs = {"HostConfig": {"NetworkMode": "bridge"}, "Mounts": [], "Config": {"Env": env}}

    ctrl._print_container_info(container, SimpleNamespace(vpn=None))

    out = capsys.readouterr().out
    assert "TARGET=10.0.0.5" in out
    assert "API_TOKEN=***" in out and "DB_PASSWORD=***" in out and "aws_secret_access_key=***" in out
    assert not any(secret in out for secret in ("tok123", "hunter2", "xyz"))


def test_wireguard_up_splits_dns_servers_and_search_domains(tmp_path):
    """Runs the real WIREGUARD_UP DNS logic with stub wg-quick/cp and a fake resolv.conf."""
    import subprocess
    from nihil.manager.manager import WIREGUARD_UP
    conf = tmp_path / "wg0.conf"
    conf.write_text("[Interface]\nDNS = 10.0.0.1, fd00::53, cafe.be, corp.local\n")
    script = (WIREGUARD_UP.replace("/etc/resolv.conf", str(tmp_path / "resolv.conf"))
              .replace("/tmp/nihil-wg", str(tmp_path / "wg"))
              .replace("wg-quick up", "true"))
    (tmp_path / "resolv.conf").write_text("nameserver 127.0.0.11\n")

    subprocess.run(["sh", "-c", script, "sh", str(conf)], check=True)

    assert (tmp_path / "resolv.conf").read_text().splitlines() == [
        "nameserver 10.0.0.1", "nameserver fd00::53", "search cafe.be corp.local",
    ]
    assert "DNS" not in (tmp_path / "wg" / "wg0.conf").read_text()
    assert (tmp_path / "resolv.conf.nihil-vpn").read_text() == "nameserver 127.0.0.11\n"


def test_wireguard_down_restores_resolv_conf_once(tmp_path):
    import subprocess
    from nihil.manager.manager import WIREGUARD_DOWN
    resolv, backup = tmp_path / "resolv.conf", tmp_path / "resolv.conf.nihil-vpn"
    resolv.write_text("nameserver 10.0.0.1\n")
    backup.write_text("nameserver 127.0.0.11\n")
    script = WIREGUARD_DOWN.replace("/etc/resolv.conf", str(resolv)).replace("ip link show", "false")

    for _ in range(2):  # a second teardown must be a harmless no-op
        subprocess.run(["sh", "-c", script, "sh", "/opt/nihil/vpn/wg0.conf"], check=True)

    assert resolv.read_text() == "nameserver 127.0.0.11\n"
    assert not backup.exists()

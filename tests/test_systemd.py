from types import SimpleNamespace
from unittest.mock import MagicMock
import io
import subprocess
import tarfile

import docker.errors
import pytest

from nihil.cli.controller import NihilController
from nihil.cli.parser import create_parser
from nihil.exceptions import ContainerCreateFailed, ContainerStartFailed
from nihil.manager.manager import NihilManager
from nihil.manager.systemd import BOOTSTRAP, BOOTSTRAP_PATH, POSTGRESQL_DROPIN


@pytest.fixture
def manager():
    manager = object.__new__(NihilManager)
    manager.client = MagicMock()
    manager.client.version.return_value = {"Os": "linux", "Version": "28.0.0"}
    manager.client.info.return_value = {"CgroupVersion": "2"}
    manager.client.images.get.return_value.attrs = {"Config": {"Labels": {"org.nihil.systemd": "1"}}}
    manager.client.containers.create.return_value.get_archive.return_value = ([], {})
    return manager


@pytest.mark.parametrize("command", ["start", "upgrade"])
def test_parser_systemd(command):
    assert create_parser().parse_args([command, "lab", "--systemd"]).systemd
    assert not create_parser().parse_args([command, "lab"]).systemd


@pytest.mark.parametrize("incompatible", ["engine", "os", "cgroups", "image"])
def test_systemd_rejects_unsupported_configuration(manager, incompatible):
    if incompatible == "engine":
        manager.client.version.return_value["Version"] = "27.5.0"
    elif incompatible == "os":
        manager.client.version.return_value["Os"] = "windows"
    elif incompatible == "cgroups":
        manager.client.info.return_value["CgroupVersion"] = "1"
    else:
        manager.client.images.get.return_value.attrs = {}
        manager.client.containers.run.side_effect = docker.errors.ContainerError(
            None, 1, "test", "nihil/full:test", b"missing systemd")
    with pytest.raises(ContainerCreateFailed):
        manager.create_container("lab", image="nihil/full:test", systemd=True)
    manager.client.containers.create.assert_not_called()


def test_legacy_image_is_prepared_and_recreation_reinstalls_bootstrap(manager):
    manager.client.images.get.return_value.attrs = {}
    manager.create_container("lab", image="nihil/full:old", systemd=True,
                             disable_my_resources=True, disable_nihil_resources=True)
    config = manager.client.containers.create.call_args.kwargs
    assert config["entrypoint"] == ["/bin/bash", BOOTSTRAP_PATH]
    manager.client.containers.run.assert_called_once()
    container = manager.client.containers.create.return_value
    target, archive = container.put_archive.call_args.args
    assert target == "/"
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        assert tar.extractfile("opt/nihil-systemd.sh").read() == BOOTSTRAP.encode()
        assert tar.extractfile("etc/systemd/system/postgresql.service.d/20-nihil-container.conf").read() == POSTGRESQL_DROPIN.encode()
    subprocess.run(["bash", "-n"], input=BOOTSTRAP, text=True, check=True)

    snapshot = {"name": "lab", "image": "nihil/full:old", "systemd": True,
                "privileged": False, "network_mode": "bridge", "volumes": {},
                "environment": {}, "ports": {}, "cap_add": [], "devices": []}
    container.put_archive.reset_mock()
    manager.recreate_container(snapshot)
    container.put_archive.assert_called_once()


def test_failed_bootstrap_upload_removes_only_the_new_container(manager):
    manager.client.images.get.return_value.attrs = {}
    container = manager.client.containers.create.return_value
    container.put_archive.return_value = False
    with pytest.raises(ContainerCreateFailed, match="Could not prepare systemd"):
        manager.create_container("lab", image="nihil/full:old", systemd=True,
                                 disable_my_resources=True, disable_nihil_resources=True)
    container.remove.assert_called_once_with(force=True)


@pytest.mark.parametrize("mode", ["standard", "privileged", "sys-admin", "no-postgres"])
def test_postgresql_adaptation_is_limited_to_standard_systemd_containers(manager, mode):
    container = manager.client.containers.create.return_value
    config = {"name": "lab", "command": ["systemd"], "privileged": mode == "privileged"}
    if mode == "sys-admin":
        config["cap_add"] = ["SYS_ADMIN"]
    if mode == "no-postgres":
        container.get_archive.side_effect = docker.errors.NotFound("No PostgreSQL unit")
    manager._prepare_systemd_container(container, config)
    assert container.put_archive.called is (mode == "standard")
    if mode == "standard":
        assert "--reuid=postgres --regid=postgres --init-groups" in POSTGRESQL_DROPIN
        assert "ProtectSystem=" not in POSTGRESQL_DROPIN
        assert "NoNewPrivileges=" not in POSTGRESQL_DROPIN


def test_create_and_recreate_preserve_systemd(manager):
    manager.create_container("lab", image="nihil/full:test", systemd=True,
                             disable_my_resources=True, disable_nihil_resources=True,
                             environment={"TARGET": "test"})
    created = manager.client.containers.create.call_args.kwargs
    assert created["command"] == ["systemd"]
    assert created["security_opt"] == ["writable-cgroups=true"]
    assert created["cgroupns"] == "private"
    assert set(created["tmpfs"]) == {"/run", "/run/lock"}
    assert created["stop_signal"] == "SIGRTMIN+3"
    assert created["environment"] == {"TARGET": "test", "container": "docker"}
    assert not created["privileged"]

    container = SimpleNamespace(name="lab", image=SimpleNamespace(tags=["nihil/full:test"]), attrs={
        "Config": {"Cmd": created["command"], "Env": ["TARGET=test", "container=docker"],
                   "StopSignal": created["stop_signal"], "Entrypoint": ["/opt/nihil/runtime/entrypoint.sh"]},
        "HostConfig": {"SecurityOpt": created["security_opt"], "Tmpfs": created["tmpfs"],
                       "CgroupnsMode": created["cgroupns"]},
    })
    snapshot = manager.snapshot_container_config(container)
    assert snapshot["systemd"] is True
    manager.recreate_container(snapshot)
    recreated = manager.client.containers.create.call_args.kwargs
    for key in ("command", "security_opt", "cgroupns", "tmpfs", "stop_signal", "environment"):
        assert recreated[key] == created[key]


def test_existing_container_requires_upgrade_for_systemd(manager):
    controller = object.__new__(NihilController)
    controller.manager = manager
    controller.formatter = MagicMock()
    manager.client.containers.get.return_value = SimpleNamespace(attrs={"Config": {"Cmd": []}})
    assert controller._cmd_start(create_parser().parse_args(["start", "lab", "--systemd"])) == 1
    manager.client.containers.create.assert_not_called()


@pytest.mark.parametrize("success", [True, False])
def test_start_waits_for_setup_and_reports_failure(manager, monkeypatch, success):
    container = MagicMock()
    container.attrs = {"Config": {"Cmd": ["systemd"]}}
    container.exec_run.side_effect = [(1, b"Failed to connect to bus"),
                                      (0, b"") if success else (1, b"Job for nihil-boot.service failed")]
    monkeypatch.setattr("nihil.manager.manager.time.sleep", lambda _: None)
    manager._restore_hosts_backup = MagicMock()
    if success:
        assert manager.start_container(container) is True
        manager._restore_hosts_backup.assert_called_once_with(container)
    else:
        with pytest.raises(ContainerStartFailed, match="nihil-boot.service failed"):
            manager.start_container(container)
        manager._restore_hosts_backup.assert_not_called()
    assert container.exec_run.call_count == 2


@pytest.mark.parametrize("compatible", [True, False])
def test_upgrade_enables_systemd_before_removing_container(compatible):
    controller = object.__new__(NihilController)
    controller.formatter = MagicMock()
    controller.config = SimpleNamespace(x11_by_default=False, wayland_by_default=False)
    manager = controller.manager = MagicMock()
    manager.get_container.return_value = SimpleNamespace(
        name="lab", status="exited", image=SimpleNamespace(id="same", short_id="same"))
    manager.snapshot_container_config.return_value = {"image": "nihil/full:test", "environment": {}}
    manager.refresh_display_forwarding.return_value = False
    manager._variant_for_image_tag.return_value = None
    manager.client.images.get.return_value = SimpleNamespace(id="same", short_id="same")
    manager.extract_container_data.return_value = {}
    if not compatible:
        manager.validate_systemd_support.side_effect = ContainerCreateFailed(name="lab", message="Old image")
    assert controller._cmd_upgrade(create_parser().parse_args(["upgrade", "lab", "--systemd"])) == (0 if compatible else 1)
    assert manager.remove_container.called is compatible
    if compatible:
        assert manager.recreate_container.call_args.args[0]["systemd"] is True


def test_parser_no_systemd_overrides_config_default():
    parse = create_parser().parse_args
    assert parse(["start", "lab"]).systemd is None
    assert parse(["start", "lab", "--no-systemd"]).systemd is False
    with pytest.raises(SystemExit):
        parse(["start", "lab", "--systemd", "--no-systemd"])


def test_config_default_systemd(tmp_path, monkeypatch):
    from nihil.config.user_config import NihilConfig
    cfg = tmp_path / "config.yml"
    monkeypatch.setattr("nihil.config.user_config.CONFIG_FILE", cfg)
    cfg.write_text("container_defaults:\n  privileged: false\n")
    assert NihilConfig().default_systemd is False
    cfg.write_text("container_defaults:\n  systemd: true\n")
    assert NihilConfig().default_systemd is True


@pytest.fixture
def start_controller(monkeypatch):
    from nihil.utils.platform_info import DockerEngine
    ctrl = object.__new__(NihilController)
    ctrl.config = SimpleNamespace(
        default_network="host", x11_by_default=False, wayland_by_default=False,
        my_resources_enabled=False, nihil_resources_enabled=False,
        logging_always_enable=False, default_workspace=None, default_shell="zsh",
        auto_check_updates=False, default_privileged=False, default_systemd=True,
        nihil_history_sync_credentials=False, nihil_history_sync_hosts=False,
        my_resources_path=None, nihil_resources_path=None, nihil_resources_auto_update=False,
    )
    ctrl.formatter = MagicMock()
    ctrl.manager = MagicMock()
    monkeypatch.setattr("nihil.utils.platform_info.get_docker_engine", lambda _: DockerEngine.NATIVE)
    return ctrl


@pytest.mark.parametrize("argv, expected", [([], True), (["--no-systemd"], False)])
def test_config_default_systemd_applies_to_new_containers(start_controller, argv, expected):
    start_controller.manager.get_container.return_value = None
    start_controller._cmd_start(create_parser().parse_args(["start", "lab", "--image", "full", "--no-shell"] + argv))
    assert start_controller.manager.create_container.call_args.kwargs["systemd"] is expected


def test_config_default_systemd_ignores_existing_containers(start_controller):
    container = start_controller.manager.get_container.return_value
    container.status = "exited"
    container.attrs = {"Config": {"Cmd": ["zsh"], "Env": []}, "HostConfig": {"NetworkMode": "host"}}
    args = create_parser().parse_args(["start", "lab", "--no-shell"])
    start_controller._cmd_start(args)
    assert args.systemd is False
    start_controller.manager.create_container.assert_not_called()


def test_preset_create_accepts_systemd():
    parse = create_parser().parse_args
    assert parse(["config", "preset", "create", "lab", "--systemd"]).systemd is True
    assert parse(["config", "preset", "create", "lab", "--no-systemd"]).systemd is False


def test_preset_stores_and_validates_systemd(tmp_path, monkeypatch):
    from nihil.features import config_presets
    monkeypatch.setattr(config_presets, "PRESET_DIR", tmp_path / "presets")
    monkeypatch.setattr(config_presets, "_LEGACY_DIRS", ())
    config = tmp_path / "config.yml"
    config.write_text("network:\n  default_network: host\n")
    monkeypatch.setattr(config_presets, "CONFIG_FILE", config)
    config_presets.create_preset("lab", options={"systemd": True})
    assert config_presets.load_preset_options("lab")["systemd"] is True
    with pytest.raises(ValueError):
        config_presets.create_preset("bad", options={"systemd": "yes"})


@pytest.mark.parametrize("argv, expected", [([], True), (["--no-systemd"], False)])
def test_preset_systemd_yields_to_explicit_flag(argv, expected):
    args = create_parser().parse_args(["start", "lab"] + argv)
    NihilController._apply_preset_options(args, {"systemd": True})
    assert args.systemd is expected


def test_config_default_image(tmp_path, monkeypatch):
    from nihil.config.user_config import NihilConfig
    cfg = tmp_path / "config.yml"
    monkeypatch.setattr("nihil.config.user_config.CONFIG_FILE", cfg)
    cfg.write_text("container_defaults:\n  privileged: false\n")
    assert NihilConfig().default_image is None
    cfg.write_text("container_defaults:\n  image: ad\n")
    assert NihilConfig().default_image == "ad"


@pytest.mark.parametrize("argv, expected", [([], "ad"), (["--image", "web"], "web")])
def test_config_default_image_skips_prompt(start_controller, monkeypatch, argv, expected):
    start_controller.config.default_image = "ad"
    start_controller.manager.get_container.return_value = None
    start_controller.manager.resolve_image_tag.side_effect = lambda v: f"img/{v}"
    monkeypatch.setattr("rich.prompt.IntPrompt.ask", MagicMock(side_effect=AssertionError("prompted")))
    start_controller._cmd_start(create_parser().parse_args(["start", "lab", "--no-shell"] + argv))
    assert start_controller.manager.create_container.call_args.kwargs["image"] == f"img/{expected}"


def test_config_default_browser_ui(tmp_path, monkeypatch):
    from nihil.config.user_config import NihilConfig
    cfg = tmp_path / "config.yml"
    monkeypatch.setattr("nihil.config.user_config.CONFIG_FILE", cfg)
    cfg.write_text("container_defaults:\n  privileged: false\n")
    assert (NihilConfig().default_browser_ui, NihilConfig().default_browser_ui_resolution) == (False, "1280x720")
    cfg.write_text("container_defaults:\n  browser_ui: true\n  browser_ui_resolution: 1920x1080\n")
    assert (NihilConfig().default_browser_ui, NihilConfig().default_browser_ui_resolution) == (True, "1920x1080")
    cfg.write_text("container_defaults:\n  browser_ui_resolution: 800x600\n")
    assert NihilConfig().default_browser_ui_resolution == "1280x720"


@pytest.mark.parametrize("argv, enabled, resolution", [
    ([], True, "1920x1080"),
    (["--no-browser-ui"], False, None),
    (["--browser-ui-resolution", "2560x1440"], True, "2560x1440"),
])
def test_config_default_browser_ui_applies_to_new_containers(start_controller, argv, enabled, resolution):
    start_controller.config.default_browser_ui = True
    start_controller.config.default_browser_ui_resolution = "1920x1080"
    start_controller.manager.get_container.return_value = None
    start_controller._cmd_start(create_parser().parse_args(["start", "lab", "--image", "full", "--no-shell"] + argv))
    kwargs = start_controller.manager.create_container.call_args.kwargs
    assert (kwargs["browser_ui"], kwargs["browser_ui_resolution"]) == (enabled, resolution)


def test_preset_browser_ui_resolution_beats_config(start_controller):
    preset = {"browser_ui_resolution": "2560x1440"}
    start_controller.config.default_browser_ui_resolution = "1920x1080"
    start_controller.manager.get_container.return_value = None

    def resolve(args, *_):
        NihilController._apply_preset_options(args, preset)
        return start_controller.config, preset, None
    start_controller._resolve_start_preset = resolve
    start_controller._cmd_start(create_parser().parse_args(["start", "lab", "--image", "full", "--no-shell", "--browser-ui"]))
    assert start_controller.manager.create_container.call_args.kwargs["browser_ui_resolution"] == "2560x1440"


def test_config_default_env(tmp_path, monkeypatch):
    from nihil.config.user_config import NihilConfig
    cfg = tmp_path / "config.yml"
    monkeypatch.setattr("nihil.config.user_config.CONFIG_FILE", cfg)
    cfg.write_text("container_defaults:\n  privileged: false\n")
    assert NihilConfig().default_env == []
    cfg.write_text("container_defaults:\n  env: [TZ=UTC, HTTP_PROXY]\n")
    assert NihilConfig().default_env == ["TZ=UTC", "HTTP_PROXY"]
    cfg.write_text("container_defaults:\n  env: TZ=UTC\n")
    assert NihilConfig().default_env == []


def test_config_default_env_is_overridden_by_preset_and_flag(start_controller):
    start_controller.config.default_env = ["A=config", "B=config", "C=config"]
    start_controller.manager.get_container.return_value = None
    preset = {"env": ["B=preset", "C=preset"]}

    def resolve(args, *_):
        NihilController._apply_preset_options(args, preset)
        return start_controller.config, preset, None
    start_controller._resolve_start_preset = resolve
    start_controller._cmd_start(create_parser().parse_args(["start", "lab", "--image", "full", "--no-shell", "-e", "C=flag"]))
    env = start_controller.manager.create_container.call_args.kwargs["environment"]
    assert (env["A"], env["B"], env["C"]) == ("config", "preset", "flag")


def test_config_default_env_ignores_existing_containers(start_controller):
    start_controller.config.default_env = ["A=config"]
    container = start_controller.manager.get_container.return_value
    container.status = "exited"
    container.attrs = {"Config": {"Cmd": ["zsh"], "Env": []}, "HostConfig": {"NetworkMode": "host"}}
    args = create_parser().parse_args(["start", "lab", "--no-shell"])
    start_controller._cmd_start(args)
    assert not args.env
    assert not any("--env is ignored" in str(c) for c in start_controller.formatter.warning.call_args_list)


def test_snapshot_drops_the_old_image_env(manager):
    image = SimpleNamespace(tags=["nihil/full:old"], attrs={"Config": {"Env": [
        "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "NIHIL_AUDIT=0"]}})
    container = SimpleNamespace(name="lab", image=image, attrs={
        "Config": {"Cmd": ["zsh"], "Env": [
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "NIHIL_AUDIT=0", "NIHIL_AUDIT_EXTRA=1", "TARGET=test"]},
        "HostConfig": {},
    })
    assert manager.snapshot_container_config(container)["environment"] == {"NIHIL_AUDIT_EXTRA": "1", "TARGET": "test"}


def test_snapshot_drops_a_stale_path_left_by_an_earlier_upgrade(manager):
    image = SimpleNamespace(tags=["nihil/full:new"], attrs={"Config": {"Env": ["PATH=/opt/tools/bin:/usr/bin"]}})
    container = SimpleNamespace(name="lab", image=image, attrs={
        "Config": {"Cmd": ["zsh"], "Env": ["PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "TARGET=test"]},
        "HostConfig": {},
    })
    assert manager.snapshot_container_config(container)["environment"] == {"TARGET": "test"}

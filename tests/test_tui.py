"""Tests for nht (nihil/tui/app.py), run headless with a fake Docker manager."""

import asyncio
import functools
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from nihil.manager.manager import NihilManager
from nihil.tui import app as tui
from nihil.tui.app import NihilTUI, container_details, container_row

def aio(test):
    """Run an async test without adding pytest-asyncio."""
    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))
    return wrapper


IMAGES = {v: f"ghcr.io/thenullpigeons/{v}:dev" for v in ("full", "ad", "web", "defender", "mobile")}


def _container(name, status="running", env=(), network="bridge"):
    container = MagicMock()
    container.name, container.status, container.short_id = name, status, f"{name}-id"
    container.attrs = {
        "Config": {"Image": IMAGES["full"], "Env": list(env), "Cmd": None},
        "HostConfig": {"NetworkMode": network},
        "Mounts": [{"Destination": "/workspace", "Source": f"/home/u/.nihil/workspaces/{name}"}],
    }
    container.logs.return_value = b"[NIHIL] ready\n"
    return container


def _manager(containers):
    manager = MagicMock()
    manager.short_image_name = NihilManager.short_image_name
    manager.AVAILABLE_IMAGES = IMAGES
    manager.list_containers.return_value = containers
    full = SimpleNamespace(id="sha256:full", short_id="sha256:full", tags=[IMAGES["full"]], attrs={"Size": 2 * 1024 ** 3})
    manager.list_images.return_value = [full]
    manager.get_image_usage.return_value = {"sha256:full": [c.name for c in containers]}
    return manager


def test_rows_and_details_show_vpn_browser_ui_and_mask_secrets(monkeypatch):
    monkeypatch.setattr(tui, "load_password", lambda name: "pw123")
    box = _container("box", env=["NIHIL_VPN=managed", "NIHIL_VPN_TYPE=wireguard", "NIHIL_BROWSER_UI=1",
                                 "NIHIL_BROWSER_UI_PORT=6950", "API_TOKEN=tok", "TARGET=10.0.0.5"])

    row = container_row(_manager([box]), box)
    details = container_details(_manager([box]), box)

    assert row[0] == "box" and row[2] == "full:dev" and row[4] == "WireGuard" and row[5] == "6950"
    assert "http://127.0.0.1:6950" in details and "root:pw123" in details
    assert "TARGET=10.0.0.5" in details and "API_TOKEN=***" in details and "tok" not in details.replace("TOKEN", "")
    assert "NIHIL_VPN" not in details


async def _started(containers):
    app = NihilTUI(manager=_manager(containers))
    app.run_cli = MagicMock()
    return app


async def _settle(pilot):
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.parametrize("status,key,expected,pause", [
    ("running", "s", ["stop", "box"], True),
    ("exited", "s", ["start", "box", "--no-shell"], True),
    ("running", "enter", ["exec", "box"], False),
    ("exited", "enter", ["start", "box"], False),
    ("running", "r", ["restart", "box", "--no-shell"], True),
    ("running", "u", ["upgrade", "box"], True),
    ("running", "U", ["upgrade", "box", "--pull"], True),
    ("running", "w", ["remove", "box", "--wipe"], True),
    ("running", "i", ["info", "--containers", "box"], True),
])
@aio
async def test_container_keys_run_the_matching_nihil_command(status, key, expected, pause):
    app = await _started([_container("box", status)])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press(key)
        await pilot.pause()
    app.run_cli.assert_called_once_with(expected, **({} if pause else {"pause": False}))


@aio
async def test_remove_asks_first_and_dialog_keys_do_not_leak():
    app = await _started([_container("box"), _container("other")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("d")
        await pilot.pause()
        await pilot.press("s")  # must not stop the container behind the dialog
        await pilot.pause()
        app.run_cli.assert_not_called()
        await pilot.press("y")
        await pilot.pause()
    app.run_cli.assert_called_once_with(["remove", "box", "--force"])


@aio
async def test_remove_cancelled():
    app = await _started([_container("box")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("d", "escape")
        await pilot.pause()
    app.run_cli.assert_not_called()


@aio
async def test_new_container_validates_options_then_starts():
    app = await _started([])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("n")
        await pilot.pause()
        await pilot.press(*"lab")
        await pilot.press("tab", *"--bogus")
        await pilot.press("enter")
        await pilot.pause()
        app.run_cli.assert_not_called()  # invalid option: the dialog stays open
        options = app.screen.query_one("#options")
        options.value = "--image ad --zellij --no-shell"
        await pilot.press("enter")
        await pilot.pause()
    app.run_cli.assert_called_once_with(["start", "lab", "--image", "ad", "--zellij", "--no-shell"], pause=True)


@aio
async def test_images_tab_installs_missing_variants_and_uninstalls_installed_ones():
    app = await _started([_container("box")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        app.query_one("#tabs").active = "tab-images"
        await pilot.pause()
        table = app.query_one("#images")
        table.focus()
        assert [table.get_row_at(i)[2] for i in range(table.row_count)][:2] == ["[green]installed[/]", "[dim]not installed[/]"]
        await pilot.press("x")  # cursor on full (installed)
        await pilot.press("down", "i")  # ad (not installed)
        await pilot.pause()
    assert [c.args[0] for c in app.run_cli.call_args_list] == [["uninstall", IMAGES["full"]], ["install", "ad"]]


@aio
async def test_logs_and_browser_ui(monkeypatch):
    opened = []
    monkeypatch.setattr(tui.webbrowser, "open", opened.append)
    monkeypatch.setattr(tui, "load_password", lambda name: None)
    box = _container("box", env=["NIHIL_BROWSER_UI=1", "NIHIL_BROWSER_UI_PORT=6950"])
    app = await _started([box])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("b")
        await pilot.press("l")
        await pilot.pause()
        assert isinstance(app.screen, tui.LogsScreen)
        box.logs.assert_called_once_with(tail=500)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, tui.LogsScreen)
    assert opened == ["http://127.0.0.1:6950"]


@aio
async def test_cursor_stays_on_the_same_container_after_refresh():
    containers = [_container("a"), _container("b")]
    app = await _started(containers)
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("down")
        app.manager.list_containers.return_value = [_container("0-new")] + containers
        app.action_refresh()
        await _settle(pilot)
        await pilot.press("s")
        await pilot.pause()
    app.run_cli.assert_called_once_with(["stop", "b"])


def test_run_cli_suspends_runs_nihil_and_refreshes(monkeypatch):
    app = NihilTUI(manager=_manager([]))
    app.suspend = MagicMock()
    app.action_refresh = MagicMock()
    ran = []
    monkeypatch.setattr(tui.cli, "main", lambda argv: ran.append(argv) or 0)
    monkeypatch.setattr("builtins.input", lambda prompt: "")

    app.run_cli(["doctor"])

    assert ran == [["doctor"]]
    app.suspend.assert_called_once()
    app.action_refresh.assert_called_once()


@aio
async def test_help_lists_every_binding_and_closes():
    app = await _started([_container("box")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, tui.HelpScreen)
        for binding in app.BINDINGS:
            key = {"enter": "Enter", "question_mark": "?"}.get(binding.key, binding.key)
            assert f"  {key} " in tui.HELP or f" {key}  " in tui.HELP, binding.key
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, tui.HelpScreen)
    app.run_cli.assert_not_called()

"""Tests for nht (nihil/tui/app.py), run headless with a fake Docker manager."""

import asyncio
import functools
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rich.text import Text

from nihil.manager.manager import NihilManager
from nihil.tui import app as tui
from nihil.tui.app import NihilTUI, compute_stats, container_overview, container_row, env_rows, mount_rows


def aio(test):
    """Run an async test without adding pytest-asyncio."""
    @functools.wraps(test)
    def wrapper(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))
    return wrapper


def plain(cells):
    """What the user reads in table cells, without the styling markup."""
    return [Text.from_markup(cell).plain for cell in cells]


IMAGES = {v: f"ghcr.io/thenullpigeons/{v}:dev" for v in ("full", "ad", "web", "defender", "mobile")}


def _container(name, status="running", env=(), network="bridge"):
    container = MagicMock()
    container.name, container.status, container.short_id = name, status, f"{name}-id"
    container.attrs = {
        "Created": "2026-12-01T10:00:00.123Z",
        "State": {"StartedAt": "2026-12-01T10:00:01Z", "FinishedAt": "0001-01-01T00:00:00Z", "ExitCode": 0},
        "Config": {"Image": IMAGES["full"], "Env": list(env), "Cmd": None, "Hostname": name},
        "HostConfig": {"NetworkMode": network, "CapAdd": ["NET_ADMIN"], "Devices": [{"PathOnHost": "/dev/net/tun"}]},
        "NetworkSettings": {"Networks": {"bridge": {"IPAddress": "172.17.0.2"}},
                            "Ports": {"6950/tcp": [{"HostIp": "127.0.0.1", "HostPort": "6950"}]}},
        "Mounts": [{"Type": "bind", "Source": f"/home/u/.nihil/workspaces/{name}", "Destination": "/workspace", "RW": True},
                   {"Type": "bind", "Source": "/home/u/vpn/wg0.conf", "Destination": "/opt/nihil/vpn/wg0.conf", "RW": False}],
    }
    container.logs.return_value = b"[NIHIL] ready\n"
    container.stats.return_value = {}
    return container


@pytest.fixture(autouse=True)
def _own_theme_file(monkeypatch, tmp_path):
    """Never read or write the user's ~/.nihil/nht-theme."""
    monkeypatch.setattr(tui, "THEME_FILE", tmp_path / "nht-theme")


def _manager(containers):
    manager = MagicMock()
    manager.short_image_name = NihilManager.short_image_name
    manager.AVAILABLE_IMAGES = IMAGES
    manager.list_containers.return_value = containers
    full = SimpleNamespace(id="sha256:full", short_id="sha256:full", tags=[IMAGES["full"]], attrs={"Size": 2 * 1024 ** 3})
    manager.list_images.return_value = [full]
    manager.get_image_usage.return_value = {"sha256:full": [c.name for c in containers]}
    manager.client.version.return_value = {"Version": "29.1", "Os": "linux", "Arch": "amd64"}
    manager.check_image_update.return_value = False
    manager.is_container_image_current.return_value = True
    return manager


# ----- pure helpers ----------------------------------------------------------------

def test_overview_env_and_mounts(monkeypatch):
    monkeypatch.setattr(tui, "load_password", lambda name: "pw123")
    box = _container("box", env=["NIHIL_VPN=managed", "NIHIL_VPN_TYPE=wireguard", "NIHIL_BROWSER_UI=1",
                                 "NIHIL_BROWSER_UI_PORT=6950", "API_TOKEN=tok", "TARGET=10.0.0.5"])
    manager = _manager([box])

    assert plain(container_row(manager, box)) == ["box", "● running", "full:dev", "bridge", "WireGuard", ":6950"]
    overview = container_overview(manager, box)
    for expected in ("2026-12-01 10:00:01", "NET_ADMIN", "/dev/net/tun", "172.17.0.2", "127.0.0.1:6950 → 6950/tcp",
                     "WireGuard", "/home/u/.nihil/workspaces/box"):
        assert expected in overview
    assert "pw123" not in overview and "root:pw123" in container_overview(manager, box, reveal=True)
    assert env_rows(box) == [["API_TOKEN", "***", "user"], ["TARGET", "10.0.0.5", "user"]]
    assert ["NIHIL_VPN_TYPE", "wireguard", "nihil"] in env_rows(box, include_internal=True)
    assert mount_rows(box)[1] == ["bind", "/home/u/vpn/wg0.conf", "/opt/nihil/vpn/wg0.conf", "ro"]


def test_compute_stats_matches_docker_cli_maths():
    raw = {
        "cpu_stats": {"cpu_usage": {"total_usage": 2_000}, "system_cpu_usage": 20_000, "online_cpus": 4},
        "precpu_stats": {"cpu_usage": {"total_usage": 1_000}, "system_cpu_usage": 10_000},
        "memory_stats": {"usage": 600 * 1024 ** 2, "limit": 1024 ** 3, "stats": {"inactive_file": 88 * 1024 ** 2}},
        "networks": {"eth0": {"rx_bytes": 2048, "tx_bytes": 1024}},
        "pids_stats": {"current": 12},
    }
    stats = compute_stats(raw)
    assert stats["cpu"] == "40.0 %"
    assert stats["memory"] == "512.0 MB / 1.0 GB  (50.0 %)"
    assert stats["network"] == "↓ 2.0 KB   ↑ 1.0 KB"
    assert stats["pids"] == "12"
    assert compute_stats({})["cpu"] == "0.0 %"


# ----- app -------------------------------------------------------------------------

def _app(containers):
    app = NihilTUI(manager=_manager(containers))
    app.run_cli = MagicMock()
    app.run_background = MagicMock()
    return app


async def _settle(pilot):
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.parametrize("status,key,expected", [
    ("running", "s", ["stop", "box"]),
    ("exited", "s", ["start", "box", "--no-shell"]),
    ("running", "r", ["restart", "box", "--no-shell"]),
    ("running", "u", ["upgrade", "box"]),
    ("running", "U", ["upgrade", "box", "--pull"]),
])
@aio
async def test_list_keys_run_nihil_in_the_background(status, key, expected):
    app = _app([_container("box", status)])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press(key)
        await pilot.pause()
    app.run_background.assert_called_once_with(expected)
    app.run_cli.assert_not_called()


@pytest.mark.parametrize("status,expected", [("running", ["exec", "box"]), ("exited", ["start", "box"])])
@aio
async def test_shell_runs_in_the_terminal(status, expected):
    app = _app([_container("box", status)])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("e")
        await pilot.pause()
    app.run_cli.assert_called_once_with(expected, pause=False)


@pytest.mark.parametrize("key,expected", [("d", ["remove", "box", "--force"]), ("w", ["remove", "box", "--wipe", "--force"])])
@aio
async def test_remove_asks_first_and_dialog_keys_do_not_leak(key, expected):
    app = _app([_container("box"), _container("other")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press(key)
        await pilot.pause()
        await pilot.press("s")  # must not stop the container behind the dialog
        await pilot.pause()
        app.run_background.assert_not_called()
        await pilot.press("y")
        await pilot.pause()
    app.run_background.assert_called_once_with(expected)


@aio
async def test_remove_cancelled():
    app = _app([_container("box")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("d", "escape")
        await pilot.pause()
    app.run_background.assert_not_called()


@aio
async def test_enter_opens_the_container_page_with_scrollable_tabs_and_actions():
    box = _container("box", env=[f"VAR{i}=value{i}" for i in range(60)])
    app = _app([box, _container("other")])
    async with app.run_test(size=(120, 30)) as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        assert isinstance(app.screen, tui.ContainerScreen) and app.screen.container is box
        assert app.screen.query_one("#env").row_count == 60  # nothing cut off: the table scrolls
        box.logs.assert_called()
        await pilot.press("s")  # acts on the page's container
        await pilot.pause()
        app.run_background.assert_called_once_with(["stop", "box"])
        await pilot.click("#act-r")
        await pilot.pause()
        app.run_background.assert_called_with(["restart", "box", "--no-shell"])
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, tui.ContainerScreen)


@aio
async def test_container_page_closes_when_the_container_disappears():
    box = _container("box")
    app = _app([box])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        app.manager.list_containers.return_value = []
        app.action_refresh()
        await _settle(pilot)
        assert not isinstance(app.screen, tui.ContainerScreen)


@aio
async def test_stats_tab_shows_live_stats():
    box = _container("box")
    box.stats.return_value = {"pids_stats": {"current": 7}}
    app = _app([box])
    async with app.run_test(size=(120, 30)) as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        app.screen.query_one("#pages").active = "stats"  # opening the tab loads the stats
        await _settle(pilot)
        assert "Processes" in str(app.screen.query_one("#stats-text").render())
    box.stats.assert_called_with(stream=False)


@aio
async def test_new_container_form_builds_the_start_command():
    app = _app([])
    async with app.run_test(size=(120, 50)) as pilot:
        await _settle(pilot)
        await pilot.press("n")
        await pilot.pause()
        form = app.screen
        form.query_one("#name").value = "lab"
        form.query_one("#image").value = "ad"
        form.query_one("#vpn").value = "/tmp/wg0.conf"
        form.query_one("#mux").value = "zellij"
        form.query_one("#browser-ui").value = True
        form.query_one("#extra").value = "--bogus"
        form.query_one("#name").focus()
        await pilot.press("enter")
        await pilot.pause()
        assert "Invalid" in str(form.query_one("#error").render())
        form.query_one("#extra").value = "--env TARGET=10.0.0.5"
        await pilot.press("enter")
        await pilot.pause()
    app.run_cli.assert_called_once_with(
        ["start", "lab", "--image", "ad", "--vpn", "/tmp/wg0.conf", "--zellij", "--browser-ui", "--env", "TARGET=10.0.0.5"],
        pause=False)


@aio
async def test_new_container_without_shell_runs_in_the_background():
    app = _app([])
    async with app.run_test(size=(120, 50)) as pilot:
        await _settle(pilot)
        await pilot.press("n")
        await pilot.pause()
        app.screen.query_one("#name").value = "lab"
        app.screen.query_one("#shell").value = False
        app.screen.query_one("#name").focus()
        await pilot.press("enter")
        await pilot.pause()
    app.run_background.assert_called_once_with(["start", "lab", "--no-shell"])


@aio
async def test_images_view_installs_and_uninstalls():
    app = _app([_container("box")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("3")
        await pilot.pause()
        table = app.query_one("#images")
        assert plain(table.get_row_at(i)[3] for i in range(2)) == ["● installed", "○ not installed"]
        await pilot.press("d")  # full: installed
        await pilot.press("down", "i")  # ad: not installed
        await pilot.press("s")  # container keys do nothing outside the containers view
        await pilot.pause()
    app.run_cli.assert_called_once_with(["uninstall", IMAGES["full"]])
    app.run_background.assert_called_once_with(["install", "ad"])


@aio
async def test_an_image_goes_by_its_official_name():
    app = _app([])
    app.manager.list_images.return_value[0].tags = ["nihil/full:dev-old", IMAGES["full"]]
    async with app.run_test() as pilot:
        await _settle(pilot)
        assert app.image_rows[IMAGES["full"]] == (IMAGES["full"], "full")
        assert "up to date" in plain([app.query_one("#images").get_row_at(0)[6]])[0]


@aio
async def test_v_and_space_work_on_the_images_too():
    app = _app([_container("box"), _container("lab")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        table = app.query_one("#images")

        def markers():
            return "".join(plain([table.get_row_at(i)[0]])[0].strip() or "." for i in range(table.row_count))

        await pilot.press("space", "v", "3")  # the marks of the containers stay there, the range does not follow
        await pilot.pause()
        full, second, third = list(app.image_rows)[:3]
        assert app.marked == {"box"} and app.visual is None and set(markers()) == {"."}
        await pilot.press("v", "j", "j")
        await pilot.pause()
        assert markers().startswith("▶▶▶") and "3 selected" in str(app.query_one("#status").render())
        await pilot.press("k", "space")
        await pilot.pause()
        assert app.marked_images == {full, second} and markers().startswith("✔✔")
        assert "2 marked" in str(app.query_one("#status").render())
        await pilot.press("i")
        await pilot.pause()
        app.run_background.assert_called_once_with(["install", "full", second])
        assert app.marked_images == set() and app.marked == {"box"}
        await pilot.press("g", "v", "j", "d")  # only what is installed can go
        await pilot.pause()
        app.run_cli.assert_called_once_with(["uninstall", IMAGES["full"]])
        assert app.visual is None

        await pilot.press("g", "v", "j")
        app.manager.list_images.return_value = []  # full is gone: its row has another key
        app.action_refresh()
        await _settle(pilot)
        assert app.visual is None
        await pilot.press("v", "slash", "z")
        await pilot.pause()
        assert app.visual is None


@aio
async def test_dashboard_summarises_containers_images_and_engine():
    app = _app([_container("a"), _container("b", "exited", env=["NIHIL_VPN=managed"])])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("1")
        await pilot.pause()
        tiles = {t: Text.from_markup(str(app.query_one(f"#tile-{t}").render())).plain for t in ("running", "images", "updates")}
        listing = str(app.query_one("#dash-containers").render())
        system = str(app.query_one("#dash-system").render())
    assert tiles["running"].startswith("1 / 2") and tiles["images"].startswith("1\n2.0 GB")
    assert tiles["updates"].startswith("0")
    assert listing.index("a") < listing.index("b") and "OpenVPN" in listing and "29.1" in system


@aio
async def test_browser_ui_opens_the_url(monkeypatch):
    opened = []
    monkeypatch.setattr(tui.webbrowser, "open", opened.append)
    monkeypatch.setattr(tui, "load_password", lambda name: None)
    app = _app([_container("box", env=["NIHIL_BROWSER_UI=1", "NIHIL_BROWSER_UI_PORT=6950"])])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("b")
        await pilot.pause()
    assert opened == ["http://127.0.0.1:6950"]


@aio
async def test_browser_password_is_hidden_until_asked(monkeypatch):
    monkeypatch.setattr(tui, "load_password", lambda name: "s3cret")
    monkeypatch.setattr(tui.webbrowser, "open", lambda url: None)
    app = _app([_container("box", env=["NIHIL_BROWSER_UI=1", "NIHIL_BROWSER_UI_PORT=6950"])])
    copied, notes = [], []
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        monkeypatch.setattr(app, "copy_to_clipboard", copied.append)
        monkeypatch.setattr(app, "notify", lambda msg, **kw: notes.append(msg))
        await pilot.press("enter")
        await _settle(pilot)
        overview = app.screen.query_one("#card-access")
        assert "s3cret" not in str(overview.render())
        await pilot.press("p")
        await pilot.pause()
        assert "root:s3cret" in str(overview.render())
        await pilot.press("p", "b")
        await pilot.pause()
        assert "s3cret" not in str(overview.render())
    assert copied == ["s3cret"] and not any("s3cret" in note for note in notes)


@aio
async def test_cursor_stays_on_the_same_container_after_refresh():
    containers = [_container("a"), _container("b")]
    app = _app(containers)
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("down")
        app.manager.list_containers.return_value = [_container("0-new")] + containers
        app.action_refresh()
        await _settle(pilot)
        await pilot.press("s")
        await pilot.pause()
    app.run_background.assert_called_once_with(["stop", "b"])


@aio
async def test_vim_keys_move_in_the_lists_and_between_views():
    app = _app([_container("a"), _container("b"), _container("c")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        table = app.query_one("#containers")
        for key, row in (("j", 1), ("G", 2), ("k", 1), ("g", 0)):
            await pilot.press(key)
            assert table.cursor_row == row, key
        for key, view in (("l", "images"), ("l", "dashboard"), ("h", "images"), ("h", "containers")):
            await pilot.press(key)
            await pilot.pause()
            assert app._view() == view and app.focused.id == view
        await pilot.press("slash", *"jkgGhl")  # typed in the filter, not motions
        await pilot.pause()
        assert app.query_one("#filter").value == "jkgGhl" and app._view() == "containers"
        await pilot.press("escape")
        await pilot.press("1", "3", "2")  # late tab events must not switch back
        await pilot.pause()
        assert app._view() == "containers" and app.query_one("#views").active == "nav-containers"
        await pilot.click("#nav-images")
        await pilot.pause()
        assert app._view() == "images" and app.focused.id == "images"  # ready for the list keys


@aio
async def test_vim_keys_on_the_container_page_and_under_a_dialog():
    app = _app([_container("box", env=[f"VAR{i}=value{i}" for i in range(60)]), _container("other")])
    async with app.run_test(size=(120, 20)) as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        pages = app.screen.query_one("#pages")
        await pilot.press("l")
        await pilot.pause()
        assert pages.active == "environment"
        env = app.screen.query_one("#env")
        await pilot.press("j", "j", "k")  # the tab bar has the focus: the table of the tab moves
        assert env.cursor_row == 1
        await pilot.press("G")
        assert env.cursor_row == 59
        await pilot.press("l")  # from inside the table
        await pilot.pause()
        assert pages.active == "mounts"
        await pilot.press("h", "h", "h")
        await pilot.pause()
        assert pages.active == "vpn"  # wraps around
        await pilot.press("escape", "question_mark")
        await pilot.pause()
        dialog = app.screen.query_one(tui.HelpScroll)
        await pilot.press("G", "l")
        await pilot.pause(0.5)
        assert dialog.scroll_y == dialog.max_scroll_y > 0
        assert isinstance(app.screen, tui.HelpScreen) and app._view() == "containers"
        await pilot.press("g")
        await pilot.pause(0.5)
        assert dialog.scroll_y == 0


@aio
async def test_long_tables_scroll_instead_of_running_under_the_footer():
    box = _container("c00", env=[f"VAR{i}=x" for i in range(60)])
    box.exec_run.return_value = (0, "".join(f"10.0.0.{i} h{i}\n" for i in range(60)).encode())
    app = _app([box] + [_container(f"c{i:02}") for i in range(1, 30)])
    app.manager.get_tools_manifest.return_value = {"core_tools": [{"name": f"t{i}"} for i in range(60)]}
    async with app.run_test(size=(140, 32)) as pilot:
        def fits(selector):
            table = app.screen.query_one(selector)
            return table.max_scroll_y > 0 and table.region.bottom <= app.screen.query_one("Footer").region.y

        await _settle(pilot)
        assert fits("#containers")
        await pilot.press("3", "t")
        await _settle(pilot)
        assert fits("#tools-table")
        await pilot.press("escape", "2", "enter")
        await _settle(pilot)
        app.screen.query_one("#log").write("\n".join("x" * 60))
        for tab, selector in (("environment", "#env"), ("logs", "#log"), ("hosts", "#hosts-table")):
            app.screen.query_one("#pages").active = tab
            await _settle(pilot)
            assert fits(selector), tab


@aio
async def test_empty_message_stays_right_under_the_list_header():
    app = _app([])
    async with app.run_test(size=(140, 32)) as pilot:
        await _settle(pilot)
        assert app.query_one("#empty").region.y < 12


@aio
async def test_footer_offers_the_activity_panel_where_it_exists():
    app = _app([_container("box")])
    async with app.run_test() as pilot:
        await _settle(pilot)

        def footer():
            return [key.description for key in app.screen.query("FooterKey")]

        assert "Activity" in footer()
        await pilot.press("a")
        assert not app.query_one("#activity").has_class("hidden")
        await pilot.press("a")
        assert app.query_one("#activity").has_class("hidden")
        await pilot.press("enter")
        await _settle(pilot)
        assert "Shell" in footer() and "Activity" in footer()


@aio
async def test_footer_shows_what_d_removes_here():
    app = _app([_container("box")])
    async with app.run_test() as pilot:
        for key, expected in (("1", []), ("3", ["Uninstall"]), ("2", ["Remove"]), ("enter", ["Remove"])):
            await _settle(pilot)
            await pilot.press(key)
            await _settle(pilot)
            assert [k.description for k in app.screen.query("FooterKey") if k.key == "d"] == expected


@aio
async def test_command_output_shows_on_the_container_page(monkeypatch):
    app = NihilTUI(manager=_manager([_container("box")]))

    class FakeProc:
        def __init__(self, argv, **kwargs):
            tui.os.write(kwargs["stdout"], b"uid=0(root)\n")

        def wait(self):
            return 0

    monkeypatch.setattr(tui.subprocess, "Popen", FakeProc)

    async def shown():
        panel = app.screen.query_one("#activity")
        for _ in range(20):  # written once the panel has a size
            text = "\n".join(str(line.text) for line in panel.lines)
            if "uid=0(root)" in text:
                break
            await pilot.pause(0.05)
        assert "zsh" not in text  # how it runs is not shown
        assert text.count("uid=0(root)") == 1 and panel.region.height > 3
        assert panel.region.bottom <= app.screen.query_one("Footer").region.y
        return panel

    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        await pilot.press("colon", "i", "d", "enter")
        await _settle(pilot)
        page_panel = await shown()
        await pilot.press("escape")
        await _settle(pilot)
        assert await shown() is not page_panel  # same output on the main screen
        await pilot.press("enter")
        await _settle(pilot)
        panel = await shown()  # and on a page opened afterwards
        await pilot.press("a")
        assert panel.has_class("hidden")
        assert len(app.activity_panels) == 2  # closed pages are forgotten


@aio
async def test_refresh_never_draws_the_list_scrolled_elsewhere(monkeypatch):
    drawn, render_lines = set(), tui.DataTable.render_lines

    def spy(table, crop):
        if table.id == "containers":
            drawn.add(int(table.scroll_offset.y))
        return render_lines(table, crop)

    monkeypatch.setattr(tui.DataTable, "render_lines", spy)
    boxes = [_container(f"c{i:02}") for i in range(30)]
    app = _app(boxes)
    async with app.run_test(size=(140, 20)) as pilot:
        await _settle(pilot)
        table = app.query_one("#containers")
        await pilot.press("G", "k", "k")
        await _settle(pilot)
        bottom = table.max_scroll_y
        for change in ("nothing", "status", "removed"):
            if change == "status":
                boxes[25].status = "exited"
            if change == "removed":
                app.manager.list_containers.return_value = boxes[1:]
            drawn.clear()
            app.action_refresh()
            await _settle(pilot)
            await pilot.pause(0.1)
            assert drawn <= {bottom, bottom - 1} and app._selected("#containers") == "c27", change
            if change == "status":
                assert plain([table.get_row_at(25)[2]]) == ["○ exited"]


@aio
async def test_help_lists_every_binding():
    app = _app([_container("box")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, tui.HelpScreen)
        await pilot.press("escape")
        await pilot.pause()
    for binding in app.BINDINGS:
        key = {"question_mark": "?", "slash": "/", "space": "Space", "escape": "Esc", "colon": ":"}.get(binding.key, binding.key)
        assert f" {key} " in tui.HELP.replace("\n", " "), binding.key


@aio
async def test_run_background_streams_output_and_reports_the_exit_code(monkeypatch):
    app = NihilTUI(manager=_manager([]))
    calls = []

    class FakeProc:
        def __init__(self, argv, **kwargs):
            calls.append((argv, kwargs))
            self.stdout = iter(["\x1b[32mstopped\x1b[0m\n"])

        def wait(self):
            return 3

    monkeypatch.setattr(tui.subprocess, "Popen", FakeProc)
    notes = []
    async with app.run_test() as pilot:
        await _settle(pilot)
        monkeypatch.setattr(app, "notify", lambda msg, **kw: notes.append((msg, kw)))
        app.run_background(["stop", "box"])
        await _settle(pilot)
        # RichLog keeps writes made while it was hidden until its first layout: wait for them.
        for _ in range(20):
            log = "\n".join(str(line.text) for line in app.query_one("#activity").lines)
            if "stopped" in log:
                break
            await pilot.pause(0.05)
        assert not app.query_one("#activity").has_class("hidden")
    argv, kwargs = calls[0]
    assert argv[-2:] == ["stop", "box"] and kwargs["stdin"] is tui.subprocess.DEVNULL
    assert "$ nihil stop box" in log and "stopped" in log and "\x1b" not in log
    assert app.activity_lines[-1].spans[0].style.color.number == 2  # nihil's own messages keep their colours
    assert notes[-1][1].get("severity") == "error" and "exit 3" in notes[-1][0]


def test_run_cli_suspends_runs_nihil_and_refreshes(monkeypatch):
    app = NihilTUI(manager=_manager([]))
    app.suspend = MagicMock()
    app.action_refresh = MagicMock()
    ran = []
    monkeypatch.setattr(tui.cli, "main", lambda argv: ran.append(argv) or 0)
    monkeypatch.setattr("builtins.input", lambda prompt: "")

    app.run_cli(["uninstall", "full"])

    assert ran == [["uninstall", "full"]]
    app.suspend.assert_called_once()
    app.action_refresh.assert_called_once()


@aio
async def test_footer_only_offers_keys_that_apply_to_the_current_view():
    app = _app([_container("box")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        assert app.check_action("start_stop", ()) and not app.check_action("install", ())
        await pilot.press("3")
        await pilot.pause()
        assert not app.check_action("start_stop", ()) and app.check_action("install", ())
        await pilot.press("1")
        await pilot.pause()
        assert not app.check_action("remove", ()) and not app.check_action("uninstall", ())
        await pilot.press("2", "enter")
        await _settle(pilot)
        assert app.check_action("remove", ()) and not app.check_action("install", ())


def test_vpn_status_reads_the_tunnel_and_the_log():
    box = _container("box", env=["NIHIL_VPN=managed", "NIHIL_VPN_TYPE=wireguard"])
    box.exec_run.return_value = (0, b"wg0  UNKNOWN  10.8.0.2/32\n")
    manager = _manager([box])
    manager._running_vpn_config.return_value = "/opt/nihil/vpn/wg0.conf"
    manager.vpn_log_tail.return_value = "[#] ip link add wg0 type wireguard"
    text = tui.vpn_status(manager, box)
    assert "connected" in text and "WireGuard" in text and "10.8.0.2/32" in text and "ip link add wg0" in text
    box.exec_run.assert_called_with(["ip", "-br", "addr", "show", "wg0"])

    manager._running_vpn_config.return_value = None
    manager.vpn_log_tail.return_value = ""
    assert "not connected" in tui.vpn_status(manager, box)


@aio
async def test_vpn_tab_actions(tmp_path):
    profile = tmp_path / "lab.ovpn"
    profile.write_text("client\n")
    box = _container("box", env=["NIHIL_VPN=managed"])
    app = _app([box])
    app.manager._running_vpn_config.return_value = None
    app.manager.vpn_log_tail.return_value = ""
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        page = app.screen
        page.query_one("#pages").active = "vpn"
        await _settle(pilot)
        assert "not connected" in str(page.query_one("#vpn-text").render())

        page.vpn_action("managed")
        app.run_background.assert_called_with(["start", "box", "--no-shell"])
        page.vpn_action("down")
        await _settle(pilot)
        app.manager.stop_vpn.assert_called_once_with(box)

        page.vpn_action("profile")
        await pilot.pause()
        app.screen.query_one("#profile").value = str(tmp_path / "missing.ovpn")
        app.screen.query_one("#profile").focus()
        await pilot.press("enter")
        await pilot.pause()
        assert "existing" in str(app.screen.query_one("#error").render())
        app.screen.query_one("#profile").value = str(profile)
        await pilot.press("enter")
        await pilot.pause()
        app.run_background.assert_called_with(["start", "box", "--vpn", str(profile), "--no-shell"])

        page.vpn_action("profile")
        await pilot.pause()
        app.screen.query_one("#profile").value = str(profile)
        app.screen.query_one("#user").value = "alice"
        app.screen.query_one("#profile").focus()
        await pilot.press("enter")
        await pilot.pause()
    app.run_cli.assert_called_once_with(["start", "box", "--vpn", str(profile), "--no-shell", "--vpn-user", "alice"])


@aio
async def test_vpn_actions_need_a_running_container():
    box = _container("box", "exited", env=["NIHIL_VPN=managed"])
    app = _app([box])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        for action in ("managed", "down", "profile"):
            app.screen.vpn_action(action)
        await _settle(pilot)
    app.run_background.assert_not_called()
    app.manager.stop_vpn.assert_not_called()


@aio
async def test_filter_narrows_the_lists_and_esc_clears_it():
    app = _app([_container("alpha"), _container("beta"), _container("gamma")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("slash", "e", "t", "a")  # typed in the filter: must not run Shell (e)
        await pilot.pause()
        table = app.query_one("#containers")
        assert plain(table.get_row_at(i)[1] for i in range(table.row_count)) == ["beta"]
        await pilot.press("enter", "s")  # back on the list, s acts on the filtered row
        await pilot.pause()
        app.run_background.assert_called_once_with(["stop", "beta"])
        app.action_refresh()
        await _settle(pilot)
        assert table.row_count == 1  # the filter survives the periodic refresh
        await pilot.press("escape")
        await pilot.pause()
        assert table.row_count == 3 and app.query_one("#filter").has_class("hidden")
    app.run_cli.assert_not_called()


@aio
async def test_marked_containers_are_handled_together():
    app = _app([_container("a"), _container("b", "exited"), _container("c")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("space", "space")  # marks a and b, cursor moves down
        await pilot.pause()
        assert app.marked == {"a", "b"} and "2 marked" in str(app.query_one("#status").render())
        await pilot.press("s")
        await pilot.pause()
        assert [c.args[0] for c in app.run_background.call_args_list] == [["stop", "a"], ["start", "b", "--no-shell"]]
        assert app.marked == set()  # marks are cleared once the action is launched

        await pilot.press("up", "up", "space", "space", "d", "y")
        await pilot.pause()
        app.run_background.assert_called_with(["remove", "a", "b", "--force"])

        await pilot.press("up", "space", "escape")  # Esc clears the marks
        await pilot.pause()
        assert app.marked == set()
        await pilot.press("r")  # without marks: only the row under the cursor (moved to c by Space)
        await pilot.pause()
        app.run_background.assert_called_with(["restart", "c", "--no-shell"])


@aio
async def test_v_selects_a_range_that_space_marks():
    boxes = [_container(name) for name in "abcd"]
    app = _app(boxes)
    async with app.run_test() as pilot:
        await _settle(pilot)
        table = app.query_one("#containers")

        def names():
            return ["".join(plain(table.get_row_at(i)[:2])) for i in range(table.row_count)]

        await pilot.press("j", "v", "j", "j")
        await pilot.pause()
        assert app.marked == set() and names() == ["  a", "▶ b", "▶ c", "▶ d"] and table.cursor_row == 3
        await pilot.press("k", "k", "up")  # shrinks, then grows on the other side of the anchor
        await pilot.pause()
        assert names() == ["▶ a", "▶ b", "  c", "  d"]
        await pilot.press("space")
        await pilot.pause()
        assert app.marked == {"a", "b"} and app.visual is None and names() == [" ✔a", " ✔b", "  c", "  d"]

        await pilot.press("g", "j", "v", "j", "space")  # partly marked: marks the rest
        assert app.marked == {"a", "b", "c"}
        await pilot.press("k", "v", "j", "space")  # all marked: unmarks
        assert app.marked == {"a"}
        for key in ("escape", "v"):  # both drop the selection and leave the marks
            await pilot.press("v", "k", key)
            await pilot.pause()
            assert app.marked == {"a"} and app.visual is None and names() == [" ✔a", "  b", "  c", "  d"]

        await pilot.press("G", "v", "k", "s")  # an action takes the selection, not the marks
        await pilot.pause()
        app.run_background.assert_called_once_with(["stop", "c", "d"])
        assert app.marked == set() and app.visual is None

        await pilot.press("g", "j", "v", "j")
        await pilot.pause()
        app.manager.list_containers.return_value = [boxes[0], boxes[1], boxes[3]]  # c, under the cursor, is gone
        app.action_refresh()
        await _settle(pilot)
        assert app.visual is None  # the cursor reset must not select other rows

        await pilot.press("v", "slash", "d")  # the first row of the range is filtered out
        await pilot.pause()
        assert app.visual is None


def _stats(cpu_total, mem_used):
    return {"cpu_stats": {"cpu_usage": {"total_usage": cpu_total}, "system_cpu_usage": 20_000, "online_cpus": 1},
            "precpu_stats": {"cpu_usage": {"total_usage": 0}, "system_cpu_usage": 10_000},
            "memory_stats": {"usage": mem_used, "limit": 1024 ** 3}}


@aio
async def test_list_shows_usage_and_update_state():
    old, fresh, stopped = _container("old"), _container("fresh"), _container("stopped", "exited")
    old.stats.return_value = _stats(2_500, 300 * 1024 ** 2)
    fresh.stats.return_value = _stats(500, 50 * 1024 ** 2)
    app = _app([fresh, old, stopped])
    app.manager.is_container_image_current.side_effect = lambda c: c.name != "old"
    app.manager.check_image_update.return_value = True
    async with app.run_test(size=(160, 30)) as pilot:
        await _settle(pilot)
        app.poll_usage()
        await _settle(pilot)
        table = app.query_one("#containers")
        rows = {table.get_row_at(i)[1]: plain(table.get_row_at(i)[7:]) for i in range(table.row_count)}
        images = app.query_one("#images")
        image_update = plain([images.get_row_at(0)[6]])[0]
    assert rows["old"] == [" 25.0 %", "300.0 MB", "⬆ upgrade (u)"]
    assert rows["fresh"] == ["  5.0 %", "50.0 MB", "⬆ new image (U)"]
    assert rows["stopped"][:2] == ["-", "-"]
    assert image_update == "⬆ available (i)"
    stopped.stats.assert_not_called()


@aio
async def test_update_check_respects_auto_check_off():
    app = _app([_container("box")])
    app._config = SimpleNamespace(auto_check_updates=False, image_source_active="upstream", image_channel="dev")
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("R")
        await _settle(pilot)
    app.manager.check_image_update.assert_not_called()


@aio
async def test_stats_tab_draws_cpu_and_memory_graphs():
    box = _container("box")
    box.stats.side_effect = [_stats(1_000, 100 * 1024 ** 2), _stats(4_000, 200 * 1024 ** 2)]
    app = _app([box])
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        page = app.screen
        page.query_one("#pages").active = "stats"
        await _settle(pilot)
        page.load_stats()
        await _settle(pilot)
        assert list(page.history["cpu"]) == [10.0, 40.0]
        assert "peak CPU 40.0 %" in str(page.query_one("#stats-text").render())
        assert "▂▄" in str(page.query_one("#stat-cpu").render())  # absolute 0-100 scale


def test_bar_graph_uses_an_absolute_scale():
    assert tui.bar_graph([0.04, 0.04, 0.04]) == "▁▁▁"  # flat and low stays low (no auto-zoom)
    assert tui.bar_graph([0, 50, 100]) == "▁▅█"
    assert tui.bar_graph([100, 200]) == "▅█"  # several cores: the scale grows to the peak


HOSTS = b"127.0.0.1\tlocalhost\n# comment\n::1\tlocalhost ip6-localhost\n172.17.0.2\tbox\n\n10.10.11.42 dc01.corp.local corp.local # lab\n"


def test_hosts_parsing_and_validation():
    assert tui.parse_hosts(HOSTS.decode())[3] == ["10.10.11.42 dc01.corp.local corp.local # lab", "10.10.11.42",
                                                 "dc01.corp.local corp.local"]
    assert len(tui.parse_hosts(HOSTS.decode())) == 4
    assert tui.hosts_line(" 10.0.0.5 ", "dc01.corp.local  corp.local") == "10.0.0.5\tdc01.corp.local corp.local"
    assert tui.hosts_line("fe80::1", "a_b") == "fe80::1\ta_b"
    for address, names in (("10.0.0.300", "a"), ("10.0.0.5", ""), ("10.0.0.5", "a;reboot"), ("10.0.0.5", "$(id)"),
                            ("10.0.0.5 evil", "a"), ("10.0.0.5", "-rf")):
        with pytest.raises(ValueError):
            tui.hosts_line(address, names)


@aio
async def test_hosts_tab_lists_adds_and_removes_entries():
    box = _container("box")
    box.exec_run.return_value = (0, HOSTS)
    app = _app([box])
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        page = app.screen
        page.query_one("#pages").active = "hosts"
        await _settle(pilot)
        table = page.query_one("#hosts-table")
        assert table.row_count == 4

        page.hosts_action("add")
        await pilot.pause()
        app.screen.query_one("#address").value = "10.0.0.9"
        app.screen.query_one("#names").value = "web.corp.local; reboot"
        app.screen.query_one("#address").focus()
        await pilot.press("enter")
        await pilot.pause()
        assert "hostnames" in str(app.screen.query_one("#error").render())
        app.screen.query_one("#names").value = "web.corp.local"
        await pilot.press("enter")
        await _settle(pilot)
        add = [c.args[0] for c in box.exec_run.call_args_list if c.args[0][0] == "sh"][-1]
        assert add[-1] == "10.0.0.9\tweb.corp.local" and "$1" in add[2]

        table.move_cursor(row=3)
        page.hosts_action("del")
        await pilot.pause()
        await pilot.press("y")
        await _settle(pilot)
        remove = [c.args[0] for c in box.exec_run.call_args_list if c.args[0][0] == "sh"][-1]
        assert remove[-1] == "10.10.11.42 dc01.corp.local corp.local # lab" and "grep -vxF" in remove[2]
        assert "sed -i" not in remove[2]  # /etc/hosts is a bind mount


@aio
async def test_command_runs_in_the_background():
    app = _app([_container("box"), _container("off", "exited")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("colon")
        await pilot.pause()
        app.screen.query_one("#command").value = "nmap -sV '10.0.0.5'"
        await pilot.press("enter")
        await pilot.pause()
        app.run_background.assert_called_once_with(["exec", "box", "--", "zsh", "-ic", "nmap -sV '10.0.0.5'"])
        await pilot.press("down", "colon")  # stopped container: nothing to run in
        await pilot.pause()
        assert not isinstance(app.screen, tui.CommandScreen)
    assert app.run_background.call_count == 1


@aio
async def test_container_data_and_typed_commands_are_never_read_as_markup(monkeypatch):
    """A line like '1.2.3.4 [/]' written in /etc/hosts by a compromised container must not crash nht."""
    box = _container("box")
    box.exec_run.return_value = (0, b"10.0.0.1 [/]evil [b]x\n")
    app = _app([box])
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        page = app.screen
        page.query_one("#pages").active = "hosts"
        await _settle(pilot)
        page.hosts_action("del")
        await pilot.pause()
        assert "[/]evil" in str(app.screen.query("Label")[1].render())
        await pilot.press("escape")
        await pilot.pause()

    app = NihilTUI(manager=_manager([]))

    class FakeProc:
        def __init__(self, argv, **kwargs):
            tui.os.write(kwargs["stdout"], b"[/] [bold\n")

        def wait(self):
            return 0

    monkeypatch.setattr(tui.subprocess, "Popen", FakeProc)
    async with app.run_test() as pilot:
        await _settle(pilot)
        app.run_background(["exec", "box", "--", "nmap", "10.0.0.[1-5]", "[/]"])
        await _settle(pilot)
        await pilot.pause(0.2)
        assert app.is_running


@aio
async def test_status_line_summarises_the_state():
    app = _app([_container("a"), _container("b", "exited")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        top = str(app.query_one("#status").render())
        assert "1 running, 1 stopped, 1 image" in top and "s start/stop" in top
        await pilot.press("space")
        await pilot.pause()
        assert "1 marked" in str(app.query_one("#status").render())
        await pilot.press("3")
        await pilot.pause()
        assert "t tools" in str(app.query_one("#status").render())


def test_since_and_cards():
    now = datetime(2026, 12, 4, 13, 30, tzinfo=timezone.utc)
    assert tui._since("2026-12-01T10:00:01.123Z", now) == "3d 3h"
    assert tui._since("2026-12-04T11:00:00Z", now) == "2h 30m"
    assert tui._since("0001-01-01T00:00:00Z", now) == "" and tui._since("garbage", now) == ""
    assert Text.from_markup(tui.card([("A", "1"), ("Longer", "[b]2[/]")])).plain == "A       1\nLonger  2"


def test_gauge_colours_by_load():
    assert Text.from_markup(tui.gauge(50, width=10)).plain == "██████████  50.0 %"
    assert tui.C.ok in tui.gauge(10) and tui.C.warn in tui.gauge(60) and tui.C.err in tui.gauge(95)
    assert Text.from_markup(tui.gauge(250, width=4)).plain.startswith("████")  # several cores: capped bar


@aio
async def test_empty_lists_say_what_to_do():
    app = _app([])
    async with app.run_test() as pilot:
        await _settle(pilot)
        empty = app.query_one("#empty")
        assert not empty.has_class("hidden") and "press n" in str(empty.render()).lower().replace("[b #22d3ee]", "").replace("[/]", "")
        await pilot.press("3")
        await pilot.pause()
        assert empty.has_class("hidden")  # the images view always lists the variants
        await pilot.press("slash", "z", "z", "z")
        await pilot.pause()
        assert "Nothing matches" in str(empty.render())


@aio
async def test_status_line_shows_running_actions(monkeypatch):
    import threading
    release = threading.Event()

    class SlowProc:
        def __init__(self, argv, **kwargs):
            assert kwargs["env"]["PYTHONUNBUFFERED"] == "1"  # else the output only shows when it exits
            self.stdout = iter([])

        def wait(self):
            release.wait(5)
            return 0

    monkeypatch.setattr(tui.subprocess, "Popen", SlowProc)
    app = NihilTUI(manager=_manager([_container("box")]))
    async with app.run_test() as pilot:
        await _settle(pilot)
        app.run_background(["upgrade", "box", "--pull"])
        await pilot.pause(0.3)
        assert "⟳ upgrade box 0s" in str(app.query_one("#status").render())
        release.set()
        await _settle(pilot)
        assert "⟳" not in str(app.query_one("#status").render()) and app.tasks == {}


@aio
async def test_tools_screen_lists_and_filters_the_manifest():
    app = _app([_container("box")])
    app.manager.get_tools_manifest.return_value = {
        "core_tools": [{"name": "vim", "cmd": "vim", "description": "Text editor"}],
        "mod_ad": [{"name": "netexec", "cmd": "nxc", "description": "Swiss army knife for [AD]"},
                   {"name": "bloodhound.py", "description": "BloodHound ingestor"}],
    }
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        await pilot.press("3", "t")
        await _settle(pilot)
        assert isinstance(app.screen, tui.ToolsScreen)
        table = app.screen.query_one("#tools-table")
        assert table.row_count == 3 and plain([table.get_row_at(1)[3]]) == ["Swiss army knife for [AD]"]
        await pilot.press("slash", "n", "x", "c")
        await pilot.pause()
        assert table.row_count == 1 and plain(table.get_row_at(0)[:3]) == ["netexec", "nxc", "ad"]
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("escape")  # back to the images, then reopen: the manifest is cached
        await pilot.press("t")
        await _settle(pilot)
    app.manager.get_tools_manifest.assert_called_once_with(IMAGES["full"])


@aio
async def test_tools_need_an_installed_image():
    app = _app([_container("box")])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("3", "down", "t")
        await pilot.pause()
        assert not isinstance(app.screen, tui.ToolsScreen)
    app.manager.get_tools_manifest.assert_not_called()


@aio
async def test_list_keys_are_off_on_the_tools_page():
    app = _app([_container("box")])
    app.manager.get_tools_manifest.return_value = {"core_tools": [{"name": "vim"}]}
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("3", "t")
        await _settle(pilot)
        await pilot.press("i", "x", "s", "d", "2")
        await pilot.pause()
        assert isinstance(app.screen, tui.ToolsScreen)
    app.run_background.assert_not_called()
    app.run_cli.assert_not_called()


@aio
async def test_logs_can_be_filtered_while_they_follow():
    box = _container("box")
    box.logs.return_value = b"[NIHIL] ready\nnmap done\n[NIHIL] VPN up [x]\n"
    app = _app([box])
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        page = app.screen
        page.query_one("#pages").active = "logs"
        await pilot.pause()
        log = page.query_one("#log")
        assert len(log.lines) == 3
        page.query_one("#log-filter").value = "nihil"
        await pilot.pause()
        assert [line.text for line in log.lines] == ["[NIHIL] ready", "[NIHIL] VPN up [x]"]
        page._add_logs(["later line", "[nihil] new"])  # new logs keep the filter
        await pilot.pause()
        assert [line.text for line in log.lines][-1] == "[nihil] new" and len(log.lines) == 3
        page.query_one("#log-filter").value = ""
        await pilot.pause()
        assert len(log.lines) == 5


@aio
async def test_workspace_opens_in_the_file_manager(monkeypatch, tmp_path):
    workspace = tmp_path / "acme; rm -rf ~"
    workspace.mkdir()
    box = _container("box")
    box.attrs["Mounts"][0]["Source"] = str(workspace)
    gone = _container("gone")
    started = []
    monkeypatch.setattr(tui.shutil, "which", lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None)
    monkeypatch.setattr(tui.subprocess, "Popen", lambda argv, **kw: started.append((argv, kw)))
    app = _app([box, gone])
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("o", "down", "o")  # gone: its /home/u/... folder does not exist here
        await pilot.pause()
    assert started == [(["/usr/bin/xdg-open", str(workspace)], started[0][1])]
    assert "shell" not in started[0][1]


def test_elapsed():
    assert [tui._elapsed(s) for s in (0, 59.9, 60, 125)] == ["0s", "59s", "1m00s", "2m05s"]


@aio
async def test_new_container_from_a_preset(monkeypatch):
    monkeypatch.setattr(tui.config_presets, "list_presets", lambda: ["htb", "client"])
    monkeypatch.setattr(tui.config_presets, "load_preset_options",
                        lambda name: {"browser_ui": True, "network": "host", "vpn": None, "env": ["[x]=1"]})
    app = _app([])
    async with app.run_test(size=(120, 50)) as pilot:
        await _settle(pilot)
        await pilot.press("n")
        await pilot.pause()
        form = app.screen
        form.query_one("#preset").value = "htb"
        await pilot.pause()
        assert plain([str(form.query_one("#preset-summary").render())]) == ["browser_ui=on  network=host  env=['[x]=1']"]
        form.query_one("#name").value = "box"
        form.query_one("#shell").value = False
        form.query_one("#name").focus()
        await pilot.press("enter")
        await pilot.pause()
    app.run_background.assert_called_once_with(["start", "box", "--preset", "htb", "--no-shell"])


@aio
async def test_new_container_without_presets(monkeypatch):
    monkeypatch.setattr(tui.config_presets, "list_presets", lambda: [])
    app = _app([])
    async with app.run_test(size=(120, 50)) as pilot:
        await _settle(pilot)
        await pilot.press("n")
        await pilot.pause()
        assert app.screen.query_one("#preset").disabled


@aio
async def test_light_theme_switches_markup_colours_and_is_remembered(tmp_path):
    app = _app([_container("box")])
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            assert app.theme == "nihil" and tui.status_markup("running") == "[b #4ebf71]● running[/]"
            await pilot.press("T")
            await pilot.pause()
            assert app.theme == "nihil-light" and "#15803d" in tui.status_markup("running")
            cell = app.query_one("#containers").get_row_at(0)[2]
            assert "#15803d" in cell  # the table was redrawn with the light colours
        assert (tmp_path / "nht-theme").read_text().strip() == "nihil-light"
        assert tui.saved_theme() == "nihil-light"
        (tmp_path / "nht-theme").write_text("../../etc\n")
        assert tui.saved_theme() == "nihil"  # unknown names fall back to the default
    finally:
        tui.C.__dict__.update(tui.PALETTES["nihil"])


@aio
async def test_narrow_terminal_hides_secondary_columns():
    app = _app([_container("box")])
    async with app.run_test(size=(90, 30)) as pilot:
        await _settle(pilot)
        table = app.query_one("#containers")
        assert [str(c.label) for c in table.columns.values()] == [" ", "Name", "Status", "Image", "VPN", "CPU", "Update"]
        assert plain(table.get_row_at(0)[1:3]) == ["box", "● running"]
        await pilot.resize_terminal(150, 30)
        await pilot.pause()
        assert len(table.columns) == 10


@pytest.mark.parametrize("port, url", [("6980", "http://127.0.0.1:6980"), ("1@evil.example", None), ("0", None),
                                       ("70000", None), ("６９８０", None), ("", None)])
def test_browser_ui_url_only_trusts_a_real_port(port, url):
    box = _container("box", env=["NIHIL_BROWSER_UI=1", f"NIHIL_BROWSER_UI_PORT={port}"])
    assert tui.browser_ui_url(box) == url


def test_container_text_cannot_reach_the_terminal_as_escape_sequences():
    nasty = "a\x1b]52;c;cm0gLXJmIH4=\x07b\x1b]0;pwned\x07\x1b[31mc\x9b2Jd\x00\x7f\te\n"
    assert tui.clean(nasty) == "a]52;c;cm0gLXJmIH4=b]0;pwnedc2Jd\te\n"
    assert "\x1b" not in tui.escape(nasty) and "\\[" in tui.escape("[b]x")


@aio
async def test_logs_and_activity_drop_control_characters(monkeypatch):
    box = _container("box")
    box.logs.return_value = b"ok\x1b]52;c;aGk=\x07\r\nnext\n"
    app = _app([box])
    async with app.run_test(size=(120, 40)) as pilot:
        await _settle(pilot)
        await pilot.press("enter")
        await _settle(pilot)
        page = app.screen
        assert list(page.log_lines) == ["ok]52;c;aGk=", "next"]


def test_colour_codes_only_keeps_colours_and_nothing_else():
    keep = tui.colour_codes_only
    assert keep("\x1b[1;31mred\x1b[0m\r") == "\x1b[1;31mred\x1b[0m"
    assert keep(" 10%\r 50%\r100%\r") == "100%"
    assert keep("a\x1b[2J\x1b[H\x1b[?25l\x1b(Bb") == "ab"
    assert keep("a\x1b]52;c;aGk=\x07b\x1b]8;;http://x\x1b\\c") == "abc"
    assert "\x1b]" not in keep("\x1b\x1b]0;x\x07]52;c;aGk=\x07")  # no sequence rebuilt from the pieces


def test_default_colours_are_those_of_the_panel():
    text = tui.decode_colours(tui.AnsiDecoder(), "\x1b[1;31;44ma\x1b[39;49mb")
    first, second = (span.style for span in text.spans)
    assert first.bold and first.color.number == 1 and first.bgcolor.number == 4
    assert second.bold and second.color is None and second.bgcolor is None


@aio
async def test_typed_command_keeps_its_colours_and_cannot_wait_for_input(monkeypatch):
    """Runs a real command on the pseudo-terminal, without Docker."""
    app = NihilTUI(manager=_manager([]))
    monkeypatch.setattr(tui, "NIHIL_CMD", [])
    monkeypatch.setattr(tui, "exec_on_tty", lambda argv: ["sh", "-c", 'exec setsid -w "$@" </dev/null', "sh", *argv[3:]])
    script = ("test -t 1 && printf '\\033[31mred\\nstill\\033[0m [b]plain\\n'; read x || echo no input; "
              "(: </dev/tty) 2>/dev/null || echo no tty; echo \"$NOISE\"; printf last")
    monkeypatch.setenv("NOISE", tui.ZLE_NOISE)
    async with app.run_test() as pilot:
        await _settle(pilot)
        app.run_background(["exec", "box", "--", "sh", "-c", script])
        await _settle(pilot)
        lines = list(app.activity_lines)[1:]
    assert [line.plain for line in lines] == ["red", "still [b]plain", "no input", "no tty", "last"]
    assert lines[0].spans[0].style.color.number == 1 and lines[1].spans[0].style.color.number == 1

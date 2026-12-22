"""nht: a terminal UI to manage nihil containers and images.

The views read Docker directly; every action runs the matching `nihil` command with the
TUI suspended, so VPN, /etc/hosts, confirmations and recaps behave exactly like the CLI.
"""

import shlex
import webbrowser
from typing import List, Optional

from rich.markup import escape
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import (
    Button, DataTable, Footer, Header, Input, Label, RichLog, Static, TabbedContent, TabPane,
)

from nihil.cli import controller as cli
from nihil.features.browser_ui import load_password
from nihil.features.images import VARIANTS

REFRESH_SECONDS = 3


def _env(container) -> dict:
    env_list = container.attrs.get("Config", {}).get("Env") or []
    return dict(kv.split("=", 1) for kv in env_list if "=" in kv)


def vpn_label(container) -> str:
    env = _env(container)
    if env.get("NIHIL_VPN") not in ("1", "managed"):
        return "-"
    return "WireGuard" if env.get("NIHIL_VPN_TYPE") == "wireguard" else "OpenVPN"


def browser_ui_url(container) -> Optional[str]:
    env = _env(container)
    if env.get("NIHIL_BROWSER_UI") != "1" or not env.get("NIHIL_BROWSER_UI_PORT"):
        return None
    return f"http://127.0.0.1:{env['NIHIL_BROWSER_UI_PORT']}"


def container_row(manager, container) -> List[str]:
    image = container.attrs.get("Config", {}).get("Image", "?")
    network = (container.attrs.get("HostConfig") or {}).get("NetworkMode") or "host"
    color = "green" if container.status == "running" else "red" if container.status == "exited" else "yellow"
    url = browser_ui_url(container)
    return [
        escape(container.name),
        f"[{color}]{container.status}[/]",
        escape(manager.short_image_name(image)),
        "bridge" if network == "default" else network,
        vpn_label(container),
        url.rsplit(":", 1)[1] if url else "-",
    ]


def container_details(manager, container) -> str:
    attrs = container.attrs
    host = attrs.get("HostConfig") or {}
    env = _env(container)
    workspace = next((m.get("Source") for m in attrs.get("Mounts") or []
                      if m.get("Destination") == "/workspace"), None)
    lines = [
        f"[b]{escape(container.name)}[/]  [dim]{container.short_id}[/]",
        f"Image       {escape(manager.short_image_name(attrs.get('Config', {}).get('Image', '?')))}",
        f"Status      {container.status}",
        f"Network     {host.get('NetworkMode') or 'host'}",
        f"Privileged  {'[red]yes[/]' if host.get('Privileged') else 'no'}",
        f"Systemd     {'yes' if attrs.get('Config', {}).get('Cmd') == ['systemd'] else 'no'}",
        f"Workspace   {escape(workspace) if workspace else '-'}",
        f"VPN         {vpn_label(container)}",
    ]
    url = browser_ui_url(container)
    if url:
        password = load_password(container.name)
        lines.append(f"Browser UI  {url}" + (f"  (root:{escape(password)})" if password else ""))
    internal = ("NIHIL_", "DISPLAY", "XAUTHORITY", "XDG_", "WAYLAND_", "_JAVA_", "QT_", "PATH", "HOME",
                "LANG", "TERM", "HOSTNAME")
    custom = {k: v for k, v in env.items() if not k.startswith(internal)}
    for i, (key, value) in enumerate(sorted(custom.items())):
        shown = "***" if cli.SECRET_ENV_KEY.search(key) else value
        lines.append(f"{'Env' if i == 0 else '':<12}{escape(key)}={escape(shown)}")
    return "\n".join(lines)


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "dismiss(False)", "Cancel"), Binding("y", "dismiss(True)", "Yes")]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.question)
            with Horizontal(classes="buttons"):
                yield Button("Yes (y)", id="yes", variant="error")
                yield Button("No (Esc)", id="no")

    @on(Button.Pressed)
    def _answer(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class NewContainerScreen(ModalScreen[Optional[List[str]]]):
    """Name + any `nihil start` options, e.g. --image ad --vpn ~/vpn/htb.ovpn --browser-ui."""
    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label("New container")
            yield Input(placeholder="name", id="name")
            yield Input(placeholder="options, e.g. --image ad --vpn ~/vpn/htb.ovpn --browser-ui", id="options")
            yield Label("", id="error")
            with Horizontal(classes="buttons"):
                yield Button("Create (Enter)", id="create", variant="primary")
                yield Button("Cancel (Esc)", id="cancel")

    @on(Input.Submitted)
    @on(Button.Pressed, "#create")
    def _create(self) -> None:
        name = self.query_one("#name", Input).value.strip()
        try:
            options = shlex.split(self.query_one("#options", Input).value)
        except ValueError as exc:
            self.query_one("#error", Label).update(f"[red]{exc}[/]")
            return
        if not name or name.startswith("-"):
            self.query_one("#error", Label).update("[red]A container name is required.[/]")
            return
        try:
            cli.create_parser().parse_args(["start", name, *options])
        except SystemExit:
            self.query_one("#error", Label).update("[red]Invalid options (see nihil start --help).[/]")
            return
        self.dismiss(["start", name, *options])

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


HELP = """[b]Containers[/]
  Enter  open a shell (starts the container if needed)
  s      start / stop            r  restart
  u      upgrade                 U  upgrade, pulling the latest image first
  d      remove (asks first)     w  remove and wipe its nihil workspace
  b      open the browser UI     l  logs
  i      details (nihil info)    n  new container
[b]Images[/]
  i      install / update the variant      x  uninstall
[b]Everywhere[/]
  D  doctor     R  refresh     ?  this help     q  quit

Actions run the matching nihil command in your terminal, then come back here."""


class HelpScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape,q,question_mark", "dismiss", "Close")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Static(HELP)


class LogsScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape,q", "dismiss", "Close"), Binding("r", "reload", "Reload")]

    def __init__(self, container) -> None:
        super().__init__()
        self.container = container

    def compose(self) -> ComposeResult:
        with Vertical(classes="logs"):
            yield Label(f"Logs: {escape(self.container.name)} (last 500 lines)")
            yield RichLog(highlight=False, markup=False, wrap=True)
        yield Footer()

    def on_mount(self) -> None:
        self.action_reload()

    def action_reload(self) -> None:
        log = self.query_one(RichLog)
        log.clear()
        try:
            log.write(self.container.logs(tail=500).decode("utf-8", errors="replace") or "(no output)")
        except Exception as exc:
            log.write(f"Could not read logs: {exc}")


class NihilTUI(App):
    TITLE = "nht"
    SUB_TITLE = "nihil containers and images"
    CSS = """
    #containers-view { height: 1fr; }
    #containers { height: 1fr; }
    #details { height: auto; max-height: 50%; border-top: solid $accent; padding: 0 1; }
    #images { height: 1fr; }
    .dialog { width: 80; height: auto; border: round $accent; background: $surface; padding: 1 2; }
    .logs { width: 95%; height: 90%; border: round $accent; background: $surface; }
    .buttons { height: auto; margin-top: 1; }
    ConfirmScreen, NewContainerScreen, LogsScreen, HelpScreen { align: center middle; }
    """
    BINDINGS = [
        Binding("enter", "shell", "Shell"),
        Binding("s", "start_stop", "Start/Stop"),
        Binding("r", "restart", "Restart"),
        Binding("u", "upgrade", "Upgrade"),
        Binding("U", "upgrade_pull", "Upgrade+pull", show=False),
        Binding("d", "remove", "Remove"),
        Binding("w", "remove_wipe", "Remove+wipe", show=False),
        Binding("b", "browser", "Browser UI"),
        Binding("l", "logs", "Logs"),
        Binding("i", "info_or_install", "Info/Install"),
        Binding("x", "uninstall", "Uninstall", show=False),
        Binding("n", "new", "New"),
        Binding("D", "doctor", "Doctor"),
        Binding("R", "refresh", "Refresh", show=False),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, manager=None) -> None:
        super().__init__()
        if manager is None:
            controller = cli.NihilController()
            manager = controller._configured_manager()
            self._image_name = controller._image_display_name
        else:
            self._image_name = lambda image: manager.short_image_name(image.tags[0]) if image.tags else image.short_id
        self.manager = manager
        self.containers = {}
        self.image_rows = {}

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(id="tabs"):
            with TabPane("Containers", id="tab-containers"):
                with Vertical(id="containers-view"):
                    yield DataTable(id="containers", cursor_type="row")
                    yield Static("", id="details")
            with TabPane("Images", id="tab-images"):
                yield DataTable(id="images", cursor_type="row")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#containers", DataTable).add_columns("NAME", "STATUS", "IMAGE", "NETWORK", "VPN", "BROWSER UI")
        self.query_one("#images", DataTable).add_columns("IMAGE", "VARIANT", "STATUS", "SIZE", "USED BY")
        self.query_one("#containers", DataTable).focus()
        self.action_refresh()
        self.set_interval(REFRESH_SECONDS, self.action_refresh)

    # ----- data -------------------------------------------------------------

    @work(thread=True, exclusive=True, group="refresh")
    def action_refresh(self) -> None:
        containers = sorted(self.manager.list_containers(all=True), key=lambda c: c.name)
        images = self.manager.list_images()
        usage = self.manager.get_image_usage() or {}
        self.call_from_thread(self._show, containers, images, usage)

    def _show(self, containers, images, usage) -> None:
        self.containers = {c.name: c for c in containers}
        rows = [(c.name, container_row(self.manager, c)) for c in containers]
        self._fill(self.query_one("#containers", DataTable), rows)
        self._update_details()

        self.image_rows = {}
        rows = []
        installed_variants = set()
        for image in images:
            variant = next((v for v, tag in self.manager.AVAILABLE_IMAGES.items() if tag in (image.tags or [])), None)
            installed_variants.add(variant)
            ref = image.tags[0] if image.tags else image.id
            self.image_rows[ref] = (ref, variant)
            used = usage.get(image.id, [])
            rows.append((ref, [escape(self._image_name(image)), variant or "-", "[green]installed[/]",
                               f"{image.attrs.get('Size', 0) / 1024 ** 3:.2f} GB", escape(", ".join(used)) or "-"]))
        for variant in VARIANTS:
            if variant not in installed_variants:
                self.image_rows[variant] = (None, variant)
                rows.append((variant, [self.manager.short_image_name(self.manager.AVAILABLE_IMAGES[variant]),
                                       variant, "[dim]not installed[/]", "-", "-"]))
        self._fill(self.query_one("#images", DataTable), rows)

    @staticmethod
    def _fill(table: DataTable, rows) -> None:
        """Replace the rows but keep the cursor on the same key."""
        current = None
        if table.row_count:
            current = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        table.clear()
        for key, row in rows:
            table.add_row(*row, key=key)
        keys = [key for key, _ in rows]
        if current in keys:
            table.move_cursor(row=keys.index(current))

    def _selected(self, table_id: str) -> Optional[str]:
        table = self.query_one(table_id, DataTable)
        if not table.row_count:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    def _container(self):
        return self.containers.get(self._selected("#containers"))

    def _on_images_tab(self) -> bool:
        return self.query_one("#tabs", TabbedContent).active == "tab-images"

    def check_action(self, action: str, parameters) -> Optional[bool]:
        # App bindings stay live under a dialog: a "s" typed there must not stop the container below.
        if isinstance(self.screen, ModalScreen) and action in {b.action for b in self.BINDINGS}:
            return False
        return True

    @on(DataTable.RowSelected, "#containers")
    def _row_selected(self) -> None:
        self.action_shell()

    @on(DataTable.RowHighlighted, "#containers")
    def _update_details(self) -> None:
        container = self._container()
        self.query_one("#details", Static).update(
            container_details(self.manager, container) if container else "No nihil container yet: press n to create one."
        )

    # ----- running nihil commands ---------------------------------------------

    def run_cli(self, argv: List[str], pause: bool = True) -> None:
        """Run `nihil <argv>` in the real terminal, then come back to the TUI."""
        with self.suspend():
            print(f"$ nihil {shlex.join(argv)}")
            cli.main(argv)
            if pause:
                try:
                    input("\nPress Enter to return to nht...")
                except (EOFError, KeyboardInterrupt):
                    pass
        self.action_refresh()

    def _with_container(self, build) -> None:
        if self._on_images_tab():
            return
        container = self._container()
        if container is None:
            self.notify("No container selected.", severity="warning")
            return
        build(container)

    # ----- container actions --------------------------------------------------

    def action_shell(self) -> None:
        self._with_container(lambda c: self.run_cli(
            ["exec", c.name] if c.status == "running" else ["start", c.name], pause=False))

    def action_start_stop(self) -> None:
        self._with_container(lambda c: self.run_cli(
            ["stop", c.name] if c.status == "running" else ["start", c.name, "--no-shell"]))

    def action_restart(self) -> None:
        self._with_container(lambda c: self.run_cli(["restart", c.name, "--no-shell"]))

    def action_upgrade(self) -> None:
        self._with_container(lambda c: self.run_cli(["upgrade", c.name]))

    def action_upgrade_pull(self) -> None:
        self._with_container(lambda c: self.run_cli(["upgrade", c.name, "--pull"]))

    def action_remove(self) -> None:
        def ask(container):
            def done(confirmed: Optional[bool]) -> None:
                if confirmed:
                    self.run_cli(["remove", container.name, "--force"])
            self.push_screen(ConfirmScreen(f"Remove container '{container.name}'? Its workspace is kept."), done)
        self._with_container(ask)

    def action_remove_wipe(self) -> None:
        # `nihil remove --wipe` asks its own confirmation and only wipes ~/.nihil/workspaces/<name>.
        self._with_container(lambda c: self.run_cli(["remove", c.name, "--wipe"]))

    def action_browser(self) -> None:
        def open_ui(container):
            url = browser_ui_url(container)
            if not url:
                self.notify(f"{container.name} has no browser UI (create it with --browser-ui).", severity="warning")
                return
            webbrowser.open(url)
            password = load_password(container.name)
            self.notify(f"{url}" + (f"  root:{password}" if password else ""), timeout=10)
        self._with_container(open_ui)

    def action_logs(self) -> None:
        self._with_container(lambda c: self.push_screen(LogsScreen(c)))

    def action_new(self) -> None:
        def done(argv: Optional[List[str]]) -> None:
            if argv:
                self.run_cli(argv, pause="--no-shell" in argv)
        self.push_screen(NewContainerScreen(), done)

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_doctor(self) -> None:
        self.run_cli(["doctor"])

    # ----- image actions ------------------------------------------------------

    def action_info_or_install(self) -> None:
        if not self._on_images_tab():
            self._with_container(lambda c: self.run_cli(["info", "--containers", c.name]))
            return
        key = self._selected("#images")
        _ref, variant = self.image_rows.get(key, (None, None))
        if variant is None:
            self.notify("Only nihil variants can be installed or updated from here.", severity="warning")
            return
        self.run_cli(["install", variant])

    def action_uninstall(self) -> None:
        if not self._on_images_tab():
            return
        ref, _variant = self.image_rows.get(self._selected("#images"), (None, None))
        if ref is None:
            self.notify("This image is not installed.", severity="warning")
            return
        self.run_cli(["uninstall", ref])


def main() -> int:
    from nihil.exceptions import NihilError
    try:
        NihilTUI().run()
    except NihilError as exc:
        print(f"nht: {exc}")
        return 1
    return 0

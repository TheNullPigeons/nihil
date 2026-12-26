"""nht: a terminal UI to manage nihil containers and images, in the spirit of Portainer.

Views read Docker directly. Actions run the matching `nihil` command, so VPN, /etc/hosts,
confirmations and recaps behave exactly like the CLI: in the background (output in the
Activity panel) when the command needs no input, in the real terminal otherwise (shell,
new container that opens a shell, uninstall).
"""

import ipaddress
import os
import shutil
import time
import re
import shlex
import subprocess
import sys
import webbrowser
from types import SimpleNamespace
from codecs import getincrementaldecoder
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Union

from rich.ansi import AnsiDecoder
from rich.markup import escape as markup_escape
from rich.style import Style
from rich.text import Span, Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.coordinate import Coordinate
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.theme import BUILTIN_THEMES
from textual.widgets import (
    Button, Checkbox, ContentSwitcher, DataTable, Footer, Header, Input, Label,
    RichLog, Select, Static, Tab, TabbedContent, TabPane, Tabs,
)

from nihil import __version__
from nihil.config import NIHIL_HOME
from nihil.cli import controller as cli
from nihil.features import config_presets
from nihil.features.browser_ui import load_password
from nihil.features.images import VARIANTS
from nihil.manager.manager import is_wireguard_config

REFRESH_SECONDS = 3
STATS_SECONDS = 2
LIST_STATS_SECONDS = 5
HISTORY = 90  # stats samples kept for the graphs (3 min at STATS_SECONDS)
ACTIVITY_LINES = 2000
LOG_LINES = 5000
NIHIL_CMD = [sys.executable, "-c", "from nihil.cli.controller import main; raise SystemExit(main())"]
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Every other control character, ESC and C1 included: Textual writes text as is to the terminal, so a
# container's logs, hostname or command output could otherwise set the host clipboard (OSC 52) or title.
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
SGR = re.compile(r"(\x1b\[[0-9;]*m)")  # colours and text styles, the only sequences let through
# Titles, links, clipboard (OSC) and character sets: dropped whole, or their text would be left behind.
OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Z]")
# fzf key bindings loaded by a zsh without a keyboard (images built before their zshrc checked for one).
ZLE_NOISE = "(eval):1: can't change option: zle"
# $1 is the container, $2 the typed command, $3 TYPED_ZSH. An image without zsh has no aliases or prompt, but it runs.
TYPED_SCRIPT = r"""
if command -v zsh >/dev/null; then
    set -- zsh -ic "$3" zsh "$2"
else
    printf '%s > %s\n' "$1" "$2"
    set -- sh -c "$2"
fi
exec setsid -w "$@" </dev/null >/dev/tty 2>&1
"""
# Prints the prompt and the command $1, then runs it. zsh-syntax-highlighting normally colours what is being typed:
# here it gets the command in the variables of the line editor, and lists "start end style" in region_highlight.
TYPED_ZSH = r"""
print -nP -- "$PROMPT"
() {
    local BUFFER=$1 WIDGET= spec part style last
    local -a region_highlight styles
    local -i CURSOR=$#1 PENDING=0 KEYS_QUEUED_COUNT=0 i
    (( $+functions[_zsh_highlight] )) && _zsh_highlight 2>/dev/null
    emulate -L zsh
    for spec in $region_highlight; do
        for (( i = ${spec[(w)1]} + 1; i <= ${spec[(w)2]}; i++ )); do styles[i]+=,${spec[(w)3]}; done
    done
    for (( i = 1; i <= $#BUFFER; i++ )); do
        style=
        for part in ${(s:,:)styles[i]}; do
            case $part in
                fg=*) style+="%F{${part#fg=}}" ;;
                bg=*) style+="%K{${part#bg=}}" ;;
                bold) style+=%B ;;
                underline) style+=%U ;;
                standout) style+=%S ;;
            esac
        done
        [[ $style == $last ]] || print -nP -- "%b%u%s%f%k$style"
        last=$style
        print -rn -- "$BUFFER[i]"
    done
    print -P -- "%b%u%s%f%k"
} "$1"
eval "$1"
"""
PTY_SIZE = (40, 120)  # rows, columns


def clean(text: str) -> str:
    """Container-supplied text, safe to show: colours dropped, control characters removed."""
    return CONTROL.sub("", ANSI.sub("", str(text)))


def escape(text: str) -> str:
    """Markup-escape container data, without control characters (every caller shows untrusted text)."""
    return markup_escape(clean(text))


def colour_codes_only(line: str) -> str:
    """A line of terminal output without its control sequences, except colours and text styles."""
    line = line.rstrip("\r").rsplit("\r", 1)[-1]  # a progress bar redraws its line: keep the last state
    return "".join(part if SGR.fullmatch(part) else clean(part) for part in SGR.split(OSC.sub("", line)))


def decode_colours(decoder: AnsiDecoder, line: str) -> Text:
    """A line of terminal output as Text. "Default" colours mean those of the panel, not the terminal's black."""
    def own(color):
        return None if color is None or color.is_default else color

    text = decoder.decode_line(colour_codes_only(line))
    text.spans = [Span(start, end, style.without_color + Style(color=own(style.color), bgcolor=own(style.bgcolor)))
                  for start, end, style in text.spans]
    return text


def exec_on_tty(argv: List[str]) -> List[str]:
    """`exec NAME -- zsh -ic COMMAND` for a terminal nobody can type in.

    The command sees a terminal, so it uses colours, but its input is empty and it has no /dev/tty: one that
    asks for a password or a key fails at once instead of waiting forever.
    The container prints its own prompt first, as in its shell.
    Its outputs are write-only, since `less` reads keys from its error output when it has nothing else.
    """
    name, command = argv[1], argv[-1]
    return ["exec", name, "-e", "PAGER=cat", "-e", "GIT_PAGER=cat", "--", "sh", "-c", TYPED_SCRIPT, "sh", name, command,
            TYPED_ZSH]


def pty_lines(fd: int) -> Iterator[str]:
    """Lines written to a pseudo-terminal, until its last writer closes it."""
    decoder, rest = getincrementaldecoder("utf-8")("replace"), ""
    while True:
        try:
            data = os.read(fd, 65536)
        except OSError:  # how Linux reports the end
            data = b""
        if not data:
            break
        *lines, rest = (rest + decoder.decode(data)).split("\n")
        yield from lines
    if rest:
        yield rest


# ----- pure helpers (tested without Docker) ------------------------------------

def _env(container) -> Dict[str, str]:
    env_list = container.attrs.get("Config", {}).get("Env") or []
    return dict(kv.split("=", 1) for kv in env_list if "=" in kv)


def vpn_label(container) -> str:
    env = _env(container)
    if env.get("NIHIL_VPN") not in ("1", "managed"):
        return "-"
    return "WireGuard" if env.get("NIHIL_VPN_TYPE") == "wireguard" else "OpenVPN"


def browser_ui_url(container) -> Optional[str]:
    env = _env(container)
    port = env.get("NIHIL_BROWSER_UI_PORT", "")
    # An image can set these variables itself: "1@evil.example" would send `b` (and the copied password) elsewhere.
    if env.get("NIHIL_BROWSER_UI") != "1" or not port.isascii() or not port.isdigit() or not 0 < int(port) < 65536:
        return None
    return f"http://127.0.0.1:{int(port)}"


# Colours used in markup. Tables render Rich markup, which knows nothing of Textual's theme
# variables, so they live here and change with the theme.
PALETTES = {
    "nihil": dict(ok="#4ebf71", warn="#ffa62b", err="#e0607e", accent="#57a5e2", muted="#949494",
                  track="#3a3a3a", mem="#b48ead", fg="#e0e0e0", ink="#121212"),
    "nihil-light": dict(ok="#15803d", warn="#a04a00", err="#b91c1c", accent="#004578", muted="#5c5c5c",
                        track="#bdbdbd", mem="#7c3aed", fg="#1f1f1f", ink="#ffffff"),
}
C = SimpleNamespace(**PALETTES["nihil"])
# Same look as nihil-history: Textual's stock themes, under the names saved in THEME_FILE.
THEMES = [replace(BUILTIN_THEMES["textual-dark"], name="nihil"),
          replace(BUILTIN_THEMES["textual-light"], name="nihil-light")]
THEME_FILE = NIHIL_HOME / "nht-theme"
NONE = "[dim]-[/]"


def saved_theme() -> str:
    try:
        name = THEME_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "nihil"
    return name if name in PALETTES else "nihil"


def status_markup(status: str) -> str:
    if status == "running":
        return f"[b {C.ok}]● running[/]"
    if status in ("exited", "dead", "created"):
        return f"[{C.muted}]○ {status}[/]"
    return f"[{C.warn}]◐ {status}[/]"


def _network(container) -> str:
    mode = (container.attrs.get("HostConfig") or {}).get("NetworkMode") or "host"
    return "bridge" if mode == "default" else mode


def container_row(manager, container) -> List[str]:
    url = browser_ui_url(container)
    vpn = vpn_label(container)
    return [
        escape(container.name),
        status_markup(container.status),
        escape(manager.short_image_name(container.attrs.get("Config", {}).get("Image", "?"))),
        _network(container),
        f"[{C.accent}]{vpn}[/]" if vpn != "-" else NONE,
        f":{url.rsplit(':', 1)[1]}" if url else NONE,
    ]


INTERNAL_ENV = ("NIHIL_", "DISPLAY", "XAUTHORITY", "XDG_", "WAYLAND_", "_JAVA_", "QT_X11", "PATH", "HOME",
                "LANG", "TERM", "HOSTNAME", "container")


def env_rows(container, include_internal: bool = False) -> List[List[str]]:
    """KEY / VALUE rows, secret-looking values masked like the CLI recap."""
    rows = []
    for key, value in sorted(_env(container).items()):
        internal = key.startswith(INTERNAL_ENV)
        if internal and not include_internal:
            continue
        shown = "***" if cli.SECRET_ENV_KEY.search(key) else value
        rows.append([escape(key), escape(shown), "nihil" if internal else "user"])
    return rows


def workspace_path(container) -> Optional[str]:
    return next((m.get("Source") for m in container.attrs.get("Mounts") or [] if m.get("Destination") == "/workspace"), None)


def mount_rows(container) -> List[List[str]]:
    return [[m.get("Type", "?"), escape(m.get("Source") or m.get("Name") or "-"), escape(m.get("Destination", "?")),
             "rw" if m.get("RW", True) else "ro"]
            for m in container.attrs.get("Mounts") or []]


def _when(value: Optional[str]) -> str:
    if not value or value.startswith("0001-"):
        return "-"
    try:
        return datetime.fromisoformat(value[:19]).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return value


def _elapsed(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}m{seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def _since(value: Optional[str], now: Optional[datetime] = None) -> str:
    """'3d 4h' since a Docker timestamp (UTC), or '' when unknown."""
    if not value or value.startswith("0001-"):
        return ""
    try:
        start = datetime.fromisoformat(value[:19]).replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    seconds = int(((now or datetime.now(timezone.utc)) - start).total_seconds())
    if seconds < 0:
        return ""
    days, hours, minutes = seconds // 86400, seconds % 86400 // 3600, seconds % 3600 // 60
    return f"{days}d {hours}h" if days else f"{hours}h {minutes}m" if hours else f"{minutes}m"


def overview_sections(manager, container, reveal: bool = False) -> List[tuple]:
    """(title, [(label, value markup)]) cards of the container page."""
    attrs = container.attrs
    config, host, state = attrs.get("Config") or {}, attrs.get("HostConfig") or {}, attrs.get("State") or {}
    networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
    ports = (attrs.get("NetworkSettings") or {}).get("Ports") or {}
    workspace = workspace_path(container)
    box = [
        ("Image", f"[b]{escape(manager.short_image_name(config.get('Image', '?')))}[/]"),
        ("Hostname", escape(config.get("Hostname") or "-")),
        ("Created", _when(attrs.get("Created"))),
        ("Started", _when(state.get("StartedAt"))),
    ]
    if container.status != "running":
        box.append(("Stopped", f"{_when(state.get('FinishedAt'))}  [dim](exit {state.get('ExitCode', '?')})[/]"))
    box += [
        ("Systemd", "yes" if config.get("Cmd") == ["systemd"] else "no"),
        ("Privileged", f"[b {C.err}]yes[/]" if host.get("Privileged") else "no"),
        ("Capabilities", escape(", ".join(host.get("CapAdd") or [])) or NONE),
        ("Devices", escape(", ".join(d.get("PathOnHost", "?") for d in host.get("Devices") or [])) or NONE),
        ("Workspace", escape(workspace) if workspace else NONE),
    ]
    net = [("Mode", _network(container))]
    net += [(f"IP {escape(name)}", net_info["IPAddress"]) for name, net_info in networks.items() if net_info.get("IPAddress")]
    for port, bindings in ports.items():
        for binding in bindings or []:
            net.append(("Port", f"{binding.get('HostIp') or '0.0.0.0'}:{binding.get('HostPort')} → {port}"))
    if host.get("Sysctls"):
        net.append(("Sysctls", escape(", ".join(f"{k}={v}" for k, v in host["Sysctls"].items()))))
    vpn = vpn_label(container)
    access = [("VPN", f"[{C.accent}]{vpn}[/] [dim](VPN tab)[/]" if vpn != "-" else NONE)]
    url = browser_ui_url(container)
    if url:
        password = load_password(container.name)
        if not password:
            login = "root [dim](password in nihil info)[/]"
        elif reveal:
            login = f"root:{escape(password)}  [dim](p: hide)[/]"
        else:
            login = "root:••••••••  [dim](p: show, b: copy)[/]"  # screen shares and over-the-shoulder
        access += [("Browser UI", url), ("Login", login)]
    else:
        access.append(("Browser UI", NONE))
    return [("Container", box), ("Network", net), ("Access", access)]


def card(rows) -> str:
    width = max(len(Text.from_markup(label).plain) for label, _ in rows) + 2
    return "\n".join(f"[{C.muted}]{label.ljust(width)}[/]{value}" for label, value in rows)


def container_overview(manager, container, reveal: bool = False) -> str:
    """The cards as plain text (one block per card)."""
    return "\n\n".join(f"{title}\n{card(rows)}" for title, rows in overview_sections(manager, container, reveal))


def stats_numbers(raw: dict) -> Dict[str, float]:
    """CPU %, memory and network from one `docker stats` sample (same maths as the docker CLI)."""
    cpu, pre = raw.get("cpu_stats") or {}, raw.get("precpu_stats") or {}
    cpu_delta = (cpu.get("cpu_usage") or {}).get("total_usage", 0) - (pre.get("cpu_usage") or {}).get("total_usage", 0)
    system_delta = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
    cpus = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
    cpu_pct = cpu_delta / system_delta * cpus * 100 if cpu_delta > 0 and system_delta > 0 else 0.0
    mem = raw.get("memory_stats") or {}
    cache = (mem.get("stats") or {}).get("inactive_file", (mem.get("stats") or {}).get("cache", 0))
    used, limit = max(mem.get("usage", 0) - cache, 0), mem.get("limit", 0)
    rx = sum(n.get("rx_bytes", 0) for n in (raw.get("networks") or {}).values())
    tx = sum(n.get("tx_bytes", 0) for n in (raw.get("networks") or {}).values())
    return {"cpu": cpu_pct, "used": used, "limit": limit, "mem_pct": used / limit * 100 if limit else 0.0,
            "rx": rx, "tx": tx, "pids": (raw.get("pids_stats") or {}).get("current", "-")}


HOSTNAME = re.compile(r"^[A-Za-z0-9_]([A-Za-z0-9_.-]{0,251}[A-Za-z0-9_])?$")


def parse_hosts(text: str) -> List[List[str]]:
    """[line, address, names] for each entry of an /etc/hosts file (comments and blanks skipped)."""
    entries = []
    for line in text.splitlines():
        fields = line.split("#", 1)[0].split()
        if len(fields) >= 2:
            entries.append([line, fields[0], " ".join(fields[1:])])
    return entries


def hosts_line(address: str, names: str) -> str:
    """Validated `address<TAB>names` line; raises ValueError on anything that is not an IP and hostnames."""
    ipaddress.ip_address(address.strip())
    hostnames = names.split()
    if not hostnames or not all(HOSTNAME.match(name) for name in hostnames):
        raise ValueError("Give one or more hostnames (letters, digits, '.', '-', '_').")
    return f"{address.strip()}\t{' '.join(hostnames)}"


BARS = "▁▂▃▄▅▆▇█"  # 0 still draws a baseline, so an idle graph stays visible


def bar_graph(values, top: float = 100.0) -> str:
    """One character per sample, on a fixed 0..top scale (top grows if a value exceeds it)."""
    top = max([top, *values])
    return "".join(BARS[round(v / top * (len(BARS) - 1))] for v in values)


def gauge(pct: float, width: int = 30) -> str:
    """A coloured bar for a percentage (green, amber from 50 %, red from 80 %)."""
    filled = max(0, min(width, round(pct / 100 * width)))
    color = C.err if pct >= 80 else C.warn if pct >= 50 else C.ok
    return f"[{color}]{'█' * filled}[/][{C.track}]{'█' * (width - filled)}[/] [b]{pct:5.1f} %[/]"


def compute_stats(raw: dict) -> Dict[str, str]:
    n = stats_numbers(raw)
    return {
        "cpu": f"{n['cpu']:.1f} %",
        "memory": f"{_size(n['used'])} / {_size(n['limit'])}" + (f"  ({n['mem_pct']:.1f} %)" if n["limit"] else ""),
        "network": f"↓ {_size(n['rx'])}   ↑ {_size(n['tx'])}",
        "pids": str(n["pids"]),
    }


def vpn_state(manager, container) -> tuple:
    """(tunnel card rows, end of vpn.log) read inside a running container."""
    config = manager._running_vpn_config(container)
    if config:
        interface = Path(config).stem if is_wireguard_config(config) else "tun0"
        code, output = container.exec_run(["ip", "-br", "addr", "show", interface])
        link = output.decode("utf-8", errors="replace").strip() if code == 0 and output else "interface not up yet"
        rows = [("State", f"[b {C.ok}]● connected[/]  {'WireGuard' if is_wireguard_config(config) else 'OpenVPN'}"),
                ("Config", escape(config)), ("Interface", escape(" ".join(link.split())))]
    else:
        rows = [("State", f"[{C.muted}]○ not connected[/]")]
    configured = vpn_label(container)
    rows.append(("Configured", f"{configured} [dim](mounted at creation)[/]" if configured != "-" else NONE))
    return rows, manager.vpn_log_tail(container, lines=15)


def vpn_status(manager, container) -> str:
    rows, log = vpn_state(manager, container)
    return Text.from_markup(card(rows)).plain + "\n\n" + (log or "vpn.log is empty")


def _size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024:
            return f"{num:.1f} {unit}" if unit != "B" else f"{int(num)} B"
        num /= 1024
    return f"{num:.1f} TB"


# ----- dialogs -----------------------------------------------------------------

class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "dismiss(False)", "Cancel"), Binding("y", "dismiss(True)", "Yes")]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog confirm"):
            yield Label(f"[b {C.warn}]⚠  Confirm[/]", classes="dialog-title")
            yield Label(escape(self.question))  # may quote container data (an /etc/hosts line)
            with Horizontal(classes="buttons"):
                yield Button("Yes  y", id="yes", variant="error", compact=True)
                yield Button("No  Esc", id="no", compact=True)

    @on(Button.Pressed)
    def _answer(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class NewContainerScreen(ModalScreen[Optional[List[str]]]):
    """A form for `nihil start`; anything not covered goes in Extra options."""
    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dialog form"):
            yield Label("[b]New container[/]  [dim]empty fields use your nihil config, or the preset[/]",
                        classes="dialog-title")
            presets = config_presets.list_presets()
            yield Label("Preset [dim](saved with nihil config preset)[/]")
            yield Select([(name, name) for name in presets], prompt="none" if presets else "no preset saved",
                         id="preset", compact=True, disabled=not presets)
            yield Static("", id="preset-summary")
            with Grid(classes="fields"):
                with Vertical():
                    yield Label("Name")
                    yield Input(placeholder="e.g. acme-ext", id="name", compact=True)
                with Vertical():
                    yield Label("Image")
                    yield Select([(v, v) for v in VARIANTS], prompt="default", id="image", compact=True)
                with Vertical():
                    yield Label("Network")
                    yield Select([(n, n) for n in ("docker", "host", "nat", "disabled")], prompt="default",
                                 id="network", compact=True)
                with Vertical():
                    yield Label("Shell multiplexer")
                    yield Select([("tmux", "tmux"), ("zellij", "zellij")], prompt="default", id="mux", compact=True)
            yield Label("VPN profile [dim](.ovpn or WireGuard .conf, optional)[/]")
            yield Input(placeholder="~/vpn/lab.ovpn", id="vpn", compact=True)
            with Horizontal(classes="checks"):
                yield Checkbox("Browser UI", id="browser-ui", compact=True)
                yield Checkbox("Privileged", id="privileged", compact=True)
                yield Checkbox("Open a shell", value=True, id="shell", compact=True)
            yield Label("Other nihil start options [dim](optional)[/]")
            yield Input(placeholder="--workspace ~/engagements/acme --env TARGET=10.0.0.5", id="extra", compact=True)
            yield Label("", id="error")
            with Horizontal(classes="buttons"):
                yield Button("Create", id="create", variant="primary", compact=True)
                yield Button("Cancel  Esc", id="cancel", compact=True)

    def _argv(self) -> List[str]:
        name = self.query_one("#name", Input).value.strip()
        if not name or name.startswith("-"):
            raise ValueError("A container name is required.")
        argv = ["start", name]
        for select_id, flag in (("#preset", "--preset"), ("#image", "--image"), ("#network", "--network")):
            value = self.query_one(select_id, Select).value
            if isinstance(value, str):
                argv += [flag, value]
        vpn = self.query_one("#vpn", Input).value.strip()
        if vpn:
            argv += ["--vpn", os.path.expanduser(vpn)]
        mux = self.query_one("#mux", Select).value
        if isinstance(mux, str):
            argv.append(f"--{mux}")
        for check in ("browser-ui", "privileged"):
            if self.query_one(f"#{check}", Checkbox).value:
                argv.append(f"--{check}")
        if not self.query_one("#shell", Checkbox).value:
            argv.append("--no-shell")
        try:
            argv += shlex.split(self.query_one("#extra", Input).value)
            cli.create_parser().parse_args(argv)
        except (ValueError, SystemExit):
            raise ValueError("Invalid extra options (see nihil start --help).")
        return argv

    @on(Select.Changed, "#preset")
    def _show_preset(self, event: Select.Changed) -> None:
        summary = ""
        if isinstance(event.value, str):
            try:
                options = config_presets.load_preset_options(event.value)
                summary = "  ".join(f"{key}={'on' if value is True else value}" for key, value in options.items()
                                    if value not in (None, False, [], "")) or "the preset's config, no container option"
                summary = f"[dim]{escape(summary)}[/]"
            except (OSError, ValueError) as exc:
                summary = f"[{C.err}]{escape(str(exc))}[/]"
        self.query_one("#preset-summary", Static).update(summary)

    @on(Input.Submitted)
    @on(Button.Pressed, "#create")
    def _create(self) -> None:
        try:
            self.dismiss(self._argv())
        except ValueError as exc:
            self.query_one("#error", Label).update(f"[red]{escape(str(exc))}[/]")

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


class VpnProfileScreen(ModalScreen[Optional[tuple]]):
    """Pick a VPN profile for this session, like `nihil start <name> --vpn FILE`."""
    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog form"):
            yield Label("[b]Connect a VPN profile[/]  [dim]replaces the tunnel running in the container[/]",
                        classes="dialog-title")
            yield Label("Profile [dim](.ovpn or WireGuard .conf)[/]")
            yield Input(placeholder="~/vpn/lab.ovpn", id="profile", compact=True)
            yield Label("Username [dim](OpenVPN auth-user-pass only; the password is asked in the terminal)[/]")
            yield Input(placeholder="optional", id="user", compact=True)
            yield Label("", id="error")
            with Horizontal(classes="buttons"):
                yield Button("Connect", id="connect", variant="primary", compact=True)
                yield Button("Cancel  Esc", id="cancel", compact=True)

    @on(Input.Submitted)
    @on(Button.Pressed, "#connect")
    def _connect(self) -> None:
        path = os.path.expanduser(self.query_one("#profile", Input).value.strip())
        if not path.endswith((".ovpn", ".conf")) or not os.path.isfile(path):
            self.query_one("#error", Label).update("[red]Give an existing .ovpn or .conf file.[/]")
            return
        self.dismiss((path, self.query_one("#user", Input).value.strip()))

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


class HostsEntryScreen(ModalScreen[Optional[str]]):
    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog form"):
            yield Label("[b]Add an /etc/hosts entry[/]", classes="dialog-title")
            yield Label("IP address")
            yield Input(placeholder="10.10.11.42", id="address", compact=True)
            yield Label("Hostnames [dim](space separated)[/]")
            yield Input(placeholder="dc01.corp.local corp.local", id="names", compact=True)
            yield Label("", id="error")
            with Horizontal(classes="buttons"):
                yield Button("Add", id="add", variant="primary", compact=True)
                yield Button("Cancel  Esc", id="cancel", compact=True)

    @on(Input.Submitted)
    @on(Button.Pressed, "#add")
    def _add(self) -> None:
        try:
            self.dismiss(hosts_line(self.query_one("#address", Input).value, self.query_one("#names", Input).value))
        except ValueError as exc:
            self.query_one("#error", Label).update(f"[red]{escape(str(exc))}[/]")

    @on(Button.Pressed, "#cancel")
    def _cancel(self) -> None:
        self.dismiss(None)


class CommandScreen(ModalScreen[Optional[str]]):
    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self, name: str) -> None:
        super().__init__()
        self.container_name = name

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog form"):
            yield Label(f"[b]Run in {escape(self.container_name)}[/]  [dim]output in Activity · no input · Esc cancels[/]",
                        classes="dialog-title")
            yield Input(placeholder="nmap -sV 10.10.11.42", id="command", compact=True)

    @on(Input.Submitted)
    def _run(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)


HELP_SECTIONS = [  # (column, title, rows)
    (0, "Navigation", [("1 2 3", "dashboard / containers / images"), ("Enter", "open the container page"),
                       ("j k", "next / previous row, scroll"), ("g G", "top / bottom"),
                       ("h l", "previous / next view or tab"),
                       ("Esc", "back / clear filter, then marks"), ("Tab", "move focus"),
                       ("/", "filter the list"), ("Space", "mark / unmark the row or range"),
                       ("v", "select a range, then Space or act")]),
    (0, "Images", [("i", "install / update the variant"), ("d", "uninstall"), ("t", "tools in the image"),
                   ("Space", "marked: i d act on all")]),
    (0, "Everywhere", [("D", "doctor"), ("a", "show / hide activity"), ("R", "refresh, check image updates"),
                       ("T", "light / dark theme"),
                       ("?", "this help"), ("q", "quit")]),
    (1, "Containers", [("e", "shell (starts it if needed)"), ("s", "start / stop"), ("r", "restart"),
                       ("u", "upgrade from the local image"), ("U", "upgrade, pull the image first"),
                       ("d", "remove, keeps the workspace"), ("w", "remove and wipe the workspace"),
                       ("n", "new container"), (":", "run one command"),
                       ("b", "browser UI, copies the password"), ("p", "show the password (page)"),
                       ("o", "open the workspace folder")]),
    (1, "Good to know", [("Space", "marked: s r u U d w act on all"), ("u", "Update: local image is newer"),
                         ("U  i", "Update: registry has a newer one"), ("e n", "run in your terminal, then back")]),
]
HELP = "\n\n".join(f"[b]{title}[/]\n" + "\n".join(f"  {keys:<8} {text}" for keys, text in rows)
                    for _column, title, rows in HELP_SECTIONS)


class HelpScroll(VerticalScroll):
    BINDINGS = [  # the app's own keys are off under a dialog
        Binding("j", "scroll_down", show=False),
        Binding("k", "scroll_up", show=False),
        Binding("g", "scroll_home", show=False),
        Binding("G", "scroll_end", show=False),
    ]


class HelpScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape,q,question_mark", "dismiss", "Close")]

    def compose(self) -> ComposeResult:
        with HelpScroll(classes="dialog help"):
            yield Label("[b]Keys[/]  [dim]Esc to close[/]")
            with Horizontal(id="help-cards"):
                for column in (0, 1):
                    with Vertical():
                        for _column, title, rows in (section for section in HELP_SECTIONS if section[0] == column):
                            widget = Static("\n".join(f"[b {C.accent}]{escape(keys):<8}[/] {escape(text)}"
                                                      for keys, text in rows), classes="card")
                            widget.border_title = title
                            yield widget


class ActivityPanel(RichLog):
    """Output of the actions run from nht: the same on the main screen and on a container page."""

    def __init__(self) -> None:
        super().__init__(id="activity", highlight=False, markup=True, wrap=True, max_lines=ACTIVITY_LINES,
                         classes="hidden")
        self.border_title = "Activity"
        self.border_subtitle = "a to hide"

    def on_mount(self) -> None:
        self.set_class(not self.app.activity_shown, "hidden")
        for line in self.app.activity_lines:
            self.write(line)
        self.app.activity_panels.append(self)

    def on_unmount(self) -> None:
        if self in self.app.activity_panels:
            self.app.activity_panels.remove(self)


# ----- container page ----------------------------------------------------------

class ContainerScreen(Screen):
    BINDINGS = [Binding("escape", "app.pop_screen", "Back"),
                Binding("p", "toggle_password", "Password", show=False)]

    def __init__(self, container) -> None:
        super().__init__()
        self.container = container
        self._log_since: Optional[int] = None
        self._shown = None
        self.reveal = False
        self.log_lines: deque = deque(maxlen=LOG_LINES)
        self.history = {"cpu": deque(maxlen=HISTORY), "mem_pct": deque(maxlen=HISTORY)}

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(id="hero")
        with Horizontal(id="actions"):
            for key, label in (("e", "Shell"), ("s", "Start/Stop"), ("r", "Restart"), ("u", "Upgrade"),
                               ("b", "Browser UI"), ("o", "Workspace"), (":", "Command"), ("d", "Remove")):
                yield Button(f"{label} [dim]{key}[/]", id=f"act-{'colon' if key == ':' else key}", compact=True,
                             variant="error" if key == "d" else "primary" if key == "e" else "default")
        with TabbedContent(id="pages"):
            with TabPane("Overview", id="overview"):
                with VerticalScroll():
                    with Grid(id="cards"):
                        for title in ("Container", "Network", "Access"):
                            yield Static(id=f"card-{title.lower()}", classes="card")
            with TabPane("Environment", id="environment"):
                yield Checkbox("Show nihil internal variables", id="show-internal")
                yield DataTable(id="env", cursor_type="row")
            with TabPane("Mounts", id="mounts"):
                yield DataTable(id="mounts-table", cursor_type="row")
            with TabPane("Logs", id="logs"):
                yield Input(placeholder="filter the logs (case insensitive)", id="log-filter", compact=True)
                yield RichLog(id="log", highlight=False, markup=False, wrap=True, max_lines=LOG_LINES)
            with TabPane("Stats", id="stats"):
                with VerticalScroll():
                    yield Static("[dim]Stats are shown while the container runs.[/]", id="stats-text")
                    with Grid(id="stat-cards"):
                        for title in ("CPU", "Memory"):
                            yield Static(id=f"stat-{title.lower()}", classes="card")
            with TabPane("Hosts", id="hosts"):
                with Horizontal(classes="tab-actions"):
                    yield Button("+ Add entry", id="hosts-add", variant="primary", compact=True)
                    yield Button("Remove selected", id="hosts-del", variant="error", compact=True)
                    yield Label("[dim]/etc/hosts of the container, kept across nihil stop/start[/]")
                yield DataTable(id="hosts-table", cursor_type="row")
            with TabPane("VPN", id="vpn"):
                with Horizontal(classes="tab-actions"):
                    yield Button("Connect configured VPN", id="vpn-managed", compact=True)
                    yield Button("Connect a profile…", id="vpn-profile", variant="primary", compact=True)
                    yield Button("Disconnect", id="vpn-down", variant="error", compact=True)
                with VerticalScroll():
                    yield Static("[dim]VPN state is shown while the container runs.[/]", id="vpn-text", classes="card")
                    yield Static(id="vpn-log", classes="card")
        yield ActivityPanel()
        yield Footer()

    def on_mount(self) -> None:
        self.sub_title = clean(self.container.name)
        self.query_one("#env", DataTable).add_columns("KEY", "VALUE", "SET BY")
        self.query_one("#mounts-table", DataTable).add_columns("TYPE", "SOURCE", "DESTINATION", "MODE")
        self.query_one("#hosts-table", DataTable).add_columns("ADDRESS", "NAMES")
        self.show(self.container)
        self.query_one("#pages", TabbedContent).query_one("Tabs").focus()  # arrows switch tabs; not on a button
        self.load_logs()
        self.set_interval(STATS_SECONDS, self.poll)

    def show(self, container) -> None:
        self.container = container
        state = (container.attrs, container.status)
        if state == self._shown:
            return  # unchanged: keep scroll positions and cursors
        self._shown = state
        for title, rows in overview_sections(self.app.manager, container, self.reveal):
            widget = self.query_one(f"#card-{title.lower()}", Static)
            widget.border_title = title
            widget.update(card(rows))
        self.query_one("#hero", Static).update(self._hero(container))
        self._fill_env()
        mounts = self.query_one("#mounts-table", DataTable)
        mounts.clear()
        for row in mount_rows(container):
            mounts.add_row(*row)

    def _hero(self, container) -> str:
        image = escape(self.app.manager.short_image_name(container.attrs.get("Config", {}).get("Image", "?")))
        state = container.attrs.get("State") or {}
        since = _since(state.get("StartedAt") if container.status == "running" else state.get("FinishedAt"))
        when = f"  [dim]{'up' if container.status == 'running' else 'for'} {since}[/]" if since else ""
        facts = [image, _network(container)]
        if vpn_label(container) != "-":
            facts.append(f"[{C.accent}]{vpn_label(container)}[/]")
        if browser_ui_url(container):
            facts.append("browser UI")
        return (f"[b]{escape(container.name)}[/]   {status_markup(container.status)}{when}\n"
                f"[{C.muted}]{'  ·  '.join(facts)}[/]")

    def action_toggle_password(self) -> None:
        self.reveal = not self.reveal
        self._shown = None
        self.show(self.container)

    @on(Checkbox.Changed, "#show-internal")
    def _fill_env(self) -> None:
        table = self.query_one("#env", DataTable)
        table.clear()
        for row in env_rows(self.container, self.query_one("#show-internal", Checkbox).value):
            table.add_row(*row)

    @on(Button.Pressed)
    def _button(self, event: Button.Pressed) -> None:
        button = event.button.id or ""
        if button.startswith("act-"):
            self.app.run_container_action(self.app.CONTAINER_KEYS[":" if button == "act-colon" else button[4:]])
        elif button.startswith("vpn-"):
            self.vpn_action(button[4:])
        elif button.startswith("hosts-"):
            self.hosts_action(button[6:])

    def hosts_action(self, action: str) -> None:
        if self.container.status != "running":
            self.app.notify(f"Start {self.container.name} first.", severity="warning")
            return
        if action == "add":
            def added(line: Optional[str]) -> None:
                if line:
                    # The line goes in as an argument, never through the shell's parser.
                    self.edit_hosts(["sh", "-c", 'printf "%s\\n" "$1" >> /etc/hosts', "sh", line])
            self.app.push_screen(HostsEntryScreen(), added)
            return
        table = self.query_one("#hosts-table", DataTable)
        if not table.row_count:
            return
        line = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        def confirmed(yes: Optional[bool]) -> None:
            if yes:
                # /etc/hosts is bind-mounted by Docker: rewrite it in place, no rename (sed -i fails).
                self.edit_hosts(["sh", "-c", 'grep -vxF -- "$1" /etc/hosts > /tmp/.nihil_hosts; '
                                 'cat /tmp/.nihil_hosts > /etc/hosts; rm -f /tmp/.nihil_hosts', "sh", line])
        self.app.push_screen(ConfirmScreen(f"Remove '{line.strip()}' from /etc/hosts?"), confirmed)

    @work(thread=True, group="hosts-edit")
    def edit_hosts(self, command: List[str]) -> None:
        code, output = self.container.exec_run(command)
        if code != 0:
            self.app.call_from_thread(self.app.notify, f"/etc/hosts not changed: {escape(output.decode(errors='replace'))}",
                                      severity="error")
        self.load_hosts()

    @work(thread=True, exclusive=True, group="hosts")
    def load_hosts(self) -> None:
        code, output = self.container.exec_run(["cat", "/etc/hosts"])
        entries = parse_hosts(output.decode("utf-8", errors="replace")) if code == 0 and output else []
        self.app.call_from_thread(self._show_hosts, entries)

    def _show_hosts(self, entries) -> None:
        self.app._fill(self.query_one("#hosts-table", DataTable),
                       [(line, [escape(address), escape(names)]) for line, address, names in entries])

    def vpn_action(self, action: str) -> None:
        name = self.container.name
        if self.container.status != "running":
            self.app.notify(f"Start {name} first.", severity="warning")
        elif action == "managed":
            if vpn_label(self.container) == "-":
                self.app.notify(f"{name} was not created with --vpn: connect a profile instead.", severity="warning")
            else:
                self.app.run_background(["start", name, "--no-shell"])  # brings the tunnel back if it is down
        elif action == "down":
            self.vpn_down()
        else:
            def done(choice: Optional[tuple]) -> None:
                if not choice:
                    return
                path, user = choice
                argv = ["start", name, "--vpn", path, "--no-shell"]
                if user:
                    self.app.run_cli(argv + ["--vpn-user", user])  # nihil asks for the password
                else:
                    self.app.run_background(argv)
            self.app.push_screen(VpnProfileScreen(), done)

    @work(thread=True, group="vpn-down")
    def vpn_down(self) -> None:
        self.app.manager.stop_vpn(self.container)
        self.app.call_from_thread(self.app.notify, f"VPN stopped in {self.container.name}.")
        self.load_vpn()

    def poll(self) -> None:
        self.load_logs()
        if self.container.status != "running":
            return
        active = self.query_one("#pages", TabbedContent).active
        if active == "stats":
            self.load_stats()
        elif active == "vpn":
            self.load_vpn()

    @on(TabbedContent.TabActivated, "#pages")
    def _tab(self, event: TabbedContent.TabActivated) -> None:
        loaders = {"stats": self.load_stats, "vpn": self.load_vpn, "hosts": self.load_hosts}
        if self.container.status == "running" and event.pane.id in loaders:
            loaders[event.pane.id]()

    @work(thread=True, exclusive=True, group="vpn")
    def load_vpn(self) -> None:
        try:
            rows, log = vpn_state(self.app.manager, self.container)
            text, log = card(rows), escape(log) if log else "[dim]empty[/]"
        except Exception as exc:
            text, log = f"Could not read the VPN state: {escape(str(exc))}", ""
        self.app.call_from_thread(self._show_vpn, text, log)

    def _show_vpn(self, text: str, log: str) -> None:
        tunnel, log_card = self.query_one("#vpn-text", Static), self.query_one("#vpn-log", Static)
        tunnel.border_title, log_card.border_title = "Tunnel", "/var/log/nihil/vpn.log"
        tunnel.update(text)
        log_card.update(log)

    @work(thread=True, exclusive=True, group="logs")
    def load_logs(self) -> None:
        try:
            kwargs = {"since": self._log_since} if self._log_since else {"tail": 500}
            now = int(datetime.now().timestamp())
            text = self.container.logs(**kwargs).decode("utf-8", errors="replace")
            self._log_since = now
        except Exception as exc:
            text = f"Could not read logs: {exc}\n"
        if text:
            self.app.call_from_thread(self._add_logs, clean(text.rstrip("\n").replace("\r\n", "\n")).splitlines())

    def _log_line(self, line: str, needle: str) -> Optional[Text]:
        if needle and needle not in line.lower():
            return None
        shown = Text(line)
        if needle:
            shown.highlight_words([needle], style=f"b {C.ink} on {C.warn}", case_sensitive=False)
        return shown

    def _add_logs(self, lines: List[str]) -> None:
        self.log_lines.extend(lines)
        needle = self.query_one("#log-filter", Input).value.strip().lower()
        log = self.query_one("#log", RichLog)
        for line in lines:
            shown = self._log_line(line, needle)
            if shown is not None:
                log.write(shown)

    @on(Input.Changed, "#log-filter")
    def _filter_logs(self) -> None:
        needle = self.query_one("#log-filter", Input).value.strip().lower()
        log = self.query_one("#log", RichLog)
        log.clear()
        for line in self.log_lines:
            shown = self._log_line(line, needle)
            if shown is not None:
                log.write(shown)

    @work(thread=True, exclusive=True, group="stats")
    def load_stats(self) -> None:
        try:
            raw = self.container.stats(stream=False)
            numbers = stats_numbers(raw)
            for key, values in self.history.items():
                values.append(numbers[key])
            shown = compute_stats(raw)
            text = (f"[{C.muted}]Network[/] {shown['network']}    [{C.muted}]Processes[/] {shown['pids']}    "
                    f"[dim]last {len(self.history['cpu']) * STATS_SECONDS} s, peak CPU {max(self.history['cpu']):.1f} %[/]")
        except Exception as exc:
            numbers, text = None, f"Could not read stats: {escape(str(exc))}"
        self.app.call_from_thread(self._show_stats, text, numbers)

    def _show_stats(self, text: str, numbers: Optional[Dict[str, float]] = None) -> None:
        self.query_one("#stats-text", Static).update(text)
        if numbers is None:
            return
        cpu, mem = self.history["cpu"], self.history["mem_pct"]
        cpu_card, mem_card = self.query_one("#stat-cpu", Static), self.query_one("#stat-memory", Static)
        cpu_card.border_title, mem_card.border_title = "CPU", "Memory"
        cpu_card.update(f"{gauge(numbers['cpu'])}\n\n[{C.accent}]{bar_graph(cpu)}[/]\n[dim]0-{max([100.0, *cpu]):.0f} %[/]")
        mem_card.update(f"{gauge(numbers['mem_pct'])}\n[dim]{_size(numbers['used'])} of {_size(numbers['limit'])}[/]\n"
                        f"[{C.mem}]{bar_graph(mem)}[/]\n[dim]0-100 %[/]")


class ToolsScreen(Screen):
    """Tools shipped in an image (its tools.json manifest), filterable, like `nihil tools`."""
    BINDINGS = [Binding("escape", "back", "Back"), Binding("slash", "focus_filter", "Filter")]

    def __init__(self, ref: str) -> None:
        super().__init__()
        self.ref = ref
        self.rows: List[List[str]] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("[dim]Reading the tools manifest from the image…[/]", id="tools-title", classes="view-title")
        yield Input(placeholder="filter by name, command, category or description", id="tools-filter", compact=True)
        yield DataTable(id="tools-table", cursor_type="row")
        yield Footer()

    def on_mount(self) -> None:
        self.sub_title = f"{clean(self.app.manager.short_image_name(self.ref))} tools"
        self.query_one("#tools-table", DataTable).add_columns("Tool", "Command", "Category", "Description")
        self.query_one("#tools-table", DataTable).focus()
        self.load()

    @work(thread=True, exclusive=True, group="tools")
    def load(self) -> None:
        manifest = self.app.tools_cache.get(self.ref)
        if manifest is None:
            manifest = self.app.manager.get_tools_manifest(self.ref) or {}  # starts a throwaway container
            self.app.tools_cache[self.ref] = manifest
        self.rows = [[str(tool.get("name", "?")), str(tool.get("cmd") or "-"), category.removeprefix("mod_").replace("_", " "),
                      str(tool.get("description", ""))]
                     for category, tools in manifest.items() for tool in tools or []]
        self.app.call_from_thread(self.show)

    @on(Input.Changed, "#tools-filter")
    def show(self) -> None:
        needle = self.query_one("#tools-filter", Input).value.strip().lower()
        rows = [row for row in self.rows if not needle or needle in " ".join(row).lower()]
        table = self.query_one("#tools-table", DataTable)
        table.clear()
        for name, cmd, category, description in rows:
            table.add_row(f"[b]{escape(name)}[/]", escape(cmd), f"[{C.accent}]{escape(category)}[/]", escape(description))
        title = f"[b]Tools[/]  [dim]{len(rows)} of {len(self.rows)}[/]" if self.rows else f"[{C.err}]No tools manifest in this image.[/]"
        self.query_one("#tools-title", Static).update(title)

    @on(Input.Submitted, "#tools-filter")
    def _filter_done(self) -> None:
        self.query_one("#tools-table", DataTable).focus()

    def action_focus_filter(self) -> None:
        self.query_one("#tools-filter", Input).focus()

    def action_back(self) -> None:
        self.app.pop_screen()


# ----- main app ----------------------------------------------------------------

CONTAINER_COLUMNS = [" ", "Name", "Status", "Image", "Network", "VPN", "Browser UI", "CPU", "Memory", "Update"]
NARROW = 110  # below this many columns: fewer table columns, one card per row
NARROW_HIDDEN = {"Network", "Browser UI", "Memory"}


class NihilTUI(App):
    TITLE = "nihil"
    SUB_TITLE = "Containers, images, and tools"
    ENABLE_COMMAND_PALETTE = False
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (NARROW, "-wide")]
    CSS = """
    #status { height: 1; margin-left: 1; color: $text-muted; }
    #main { width: 1fr; }
    /* Bounded heights: a table taller than the screen would hide its last rows instead of scrolling. */
    #main, #pages, #pages ContentSwitcher, #pages TabPane, DataTable { height: 1fr; }
    #main.empty, #main.empty > DataTable { height: auto; }
    .view-title { height: 1; padding: 0 1; color: $text-muted; }
    #filter { border: solid $accent; }
    #filter.hidden { display: none; }
    #dashboard { padding: 0 1; }
    #tiles { grid-size: 3; grid-gutter: 1 2; height: auto; padding: 0 1; }
    .tile { height: 4; border: round $panel-lighten-2; border-title-color: $text-muted; padding: 0 1; }
    #dash-cards { grid-size: 2; grid-columns: 2fr 1fr; grid-gutter: 1 2; height: auto; padding: 1 1; }
    #activity { height: 12; border: round $panel-lighten-2; border-title-color: $accent; margin: 0 1; }
    #empty { padding: 2 4; color: $text-muted; height: auto; }
    #empty.hidden { display: none; }
    #activity.hidden { display: none; }
    ContainerScreen #activity { max-height: 40%; }
    #hero { height: auto; padding: 1 2 0 2; }
    #actions { height: auto; padding: 1 2; }
    #actions Button { margin-right: 2; }
    #cards, #stat-cards { grid-size: 2; grid-gutter: 1 2; height: auto; padding: 1 1; }
    .-narrow #actions { display: none; }
    .-narrow #cards, .-narrow #stat-cards, .-narrow #dash-cards { grid-size: 1; }
    .-narrow #help-cards { layout: vertical; }
    .dialog { max-width: 96%; }
    #stats-text { padding: 1 2 0 2; }
    #tools-filter { margin: 0 1 1 1; background: $panel; }
    #log-filter { margin: 1 1; background: $panel; }
    .tab-actions { height: auto; padding: 1 1 0 1; }
    .tab-actions Button { margin-right: 2; }
    .tab-actions Label { padding-left: 1; }
    #vpn-text, #vpn-log { margin: 1 1 0 1; }
    .card { height: auto; border: round $panel-lighten-2; border-title-color: $accent; border-title-style: bold;
            padding: 0 1; }
    #graphs { margin-top: 1; }
    .dialog { width: 90; height: auto; max-height: 90%; border: round $accent; background: $panel; padding: 1 2; }
    .dialog.help { width: 104; }
    .dialog.confirm { width: 70; border: round $warning; }
    .dialog-title { margin-bottom: 1; }
    .form Label { color: $text-muted; margin-top: 1; }
    .form .dialog-title { color: $text; margin-top: 0; }
    .form Input, .form Select { background: $surface; }
    .fields { grid-size: 2; grid-gutter: 0 2; height: auto; }
    .fields > Vertical { height: auto; }
    .checks { height: auto; margin-top: 1; }
    .checks Checkbox { margin-right: 3; background: $panel; }
    .buttons { height: auto; margin-top: 1; }
    .buttons Button { margin-right: 2; }
    #help-cards { height: auto; }
    #help-cards > Vertical { height: auto; width: 1fr; margin-right: 1; }
    #help-cards .card { margin-bottom: 1; }
    ConfirmScreen, NewContainerScreen, VpnProfileScreen, HostsEntryScreen, CommandScreen, HelpScreen {
        align: center middle;
    }
    """
    # Keys usable on the container list and on a container page.
    CONTAINER_KEYS = {"e": "shell", "s": "start_stop", "r": "restart", "u": "upgrade", "U": "upgrade_pull",
                      "d": "remove", "w": "remove_wipe", "b": "browser", ":": "command", "o": "workspace"}
    BINDINGS = [
        Binding("1", "view('dashboard')", "Dashboard", show=False),
        Binding("2", "view('containers')", "Containers", show=False),
        Binding("3", "view('images')", "Images", show=False),
        Binding("j", "vi_down", "Down", show=False),
        Binding("k", "vi_up", "Up", show=False),
        Binding("g", "vi_top", "Top", show=False),
        Binding("G", "vi_bottom", "Bottom", show=False),
        Binding("h", "tab_prev", "Previous view", show=False),
        Binding("l", "tab_next", "Next view", show=False),
        Binding("e", "shell", "Shell"),
        Binding("s", "start_stop", "Start/Stop"),
        Binding("r", "restart", "Restart", show=False),
        Binding("u", "upgrade", "Upgrade", show=False),
        Binding("U", "upgrade_pull", "Upgrade+pull", show=False),
        Binding("d", "remove", "Remove"),
        Binding("w", "remove_wipe", "Remove+wipe", show=False),
        Binding("b", "browser", "Browser UI", show=False),
        Binding("colon", "command", "Command", show=False),
        Binding("o", "workspace", "Workspace", show=False),
        Binding("n", "new", "New"),
        Binding("slash", "filter", "Filter"),
        Binding("space", "mark", "Mark", show=False),
        Binding("v", "visual", "Visual", show=False),
        Binding("escape", "clear", "Clear", show=False),
        Binding("i", "install", "Install/Update"),
        Binding("d", "uninstall", "Uninstall"),
        Binding("t", "tools", "Tools"),
        Binding("D", "doctor", "Doctor", show=False),
        Binding("a", "toggle_activity", "Activity"),
        Binding("R", "refresh_all", "Refresh", show=False),
        Binding("T", "toggle_theme", "Theme", show=False),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, manager=None) -> None:
        super().__init__()
        if manager is None:
            controller = cli.NihilController()
            manager = controller._configured_manager()
            self._image_name = controller._image_display_name
            self._config = controller.config
        else:
            self._image_name = lambda image: manager.short_image_name(image.tags[0]) if image.tags else image.short_id
            self._config = None
        self.manager = manager
        self.containers: Dict[str, object] = {}
        self.image_rows: Dict[str, tuple] = {}
        self.marked: set = set()
        self.marked_images: set = set()  # keys of image_rows
        self.visual: Optional[str] = None  # range selection in the list on screen: the row it starts from
        self._painted: set = set()  # the range as last drawn
        self._data = ([], [], {}, None, {})
        self.updates: Dict[str, Optional[bool]] = {}  # image tag -> update on the registry
        self.usage_stats: Dict[str, Dict[str, float]] = {}  # container name -> last stats sample
        self.tasks: Dict[str, float] = {}  # background nihil commands still running -> start time
        self.activity_lines: deque = deque(["[dim]Output of the actions run from nht.[/]"], maxlen=ACTIVITY_LINES)
        self.activity_panels: List[ActivityPanel] = []  # one on the main screen, one on an open container page
        self.activity_shown = False
        self.tools_cache: Dict[str, dict] = {}  # image ref -> tools.json
        self.narrow: Optional[bool] = None  # set from the terminal width once the table exists

    VIEWS = {  # view -> keys listed in the status line
        "dashboard": "h/l tabs, 1/2/3 switch, D doctor, a activity, ? help, q quit",
        "containers": "h/l tabs, Enter open, e shell, s start/stop, n new, v select, Space mark, / filter, ? help, q quit",
        "images": "h/l tabs, t tools, i install/update, d uninstall, v select, Space mark, / filter, ? help, q quit",
    }

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Loading...", id="status")
        yield Input(placeholder="filter by name or image (Enter: back to the list, Esc: clear)",
                    id="filter", classes="hidden")
        yield Tabs(*(Tab(view.capitalize(), id=f"nav-{view}") for view in self.VIEWS), active="nav-containers", id="views")
        with ContentSwitcher(initial="containers", id="main"):
            with VerticalScroll(id="dashboard"):
                with Grid(id="tiles"):
                    for tile in ("running", "images", "updates"):
                        yield Static(id=f"tile-{tile}", classes="tile")
                with Grid(id="dash-cards"):
                    yield Static(id="dash-containers", classes="card")
                    yield Static(id="dash-system", classes="card")
            yield DataTable(id="containers", cursor_type="row")
            yield DataTable(id="images", cursor_type="row")
        yield Static(id="empty", classes="hidden")
        yield ActivityPanel()
        yield Footer()

    def on_mount(self) -> None:
        self._set_columns()
        self.query_one("#images", DataTable).add_columns("  ", "Image", "Variant", "Status", "Size", "Used by", "Update")
        for theme in THEMES:
            self.register_theme(theme)
        self.theme = saved_theme()
        self._chrome()
        self.query_one("#containers", DataTable).focus()
        self.action_refresh()
        self.check_updates()
        self.set_interval(REFRESH_SECONDS, self.action_refresh)
        self.set_interval(LIST_STATS_SECONDS, self.poll_usage)
        self.set_interval(1, lambda: self.tasks and self._chrome())  # elapsed time of running actions

    # ----- navigation ------------------------------------------------------------

    def action_view(self, view: str) -> None:
        if isinstance(self.screen, ContainerScreen):
            return
        if view != self._view():
            self.visual = None
        self.query_one("#views", Tabs).active = f"nav-{view}"
        self.query_one("#main", ContentSwitcher).current = view
        self.query_one(f"#{view}").focus()
        self.refresh_bindings()
        self._render()

    def _vi_target(self):
        """What j/k/g/G move: the focused list or scroll area, else the main one of the page."""
        if isinstance(self.focused, (DataTable, RichLog, VerticalScroll)):
            return self.focused
        if isinstance(self.screen, ContainerScreen):
            pane = self.screen.query_one("#pages", TabbedContent).active_pane
            return pane.query("DataTable, RichLog, VerticalScroll").first()
        if isinstance(self.screen, ToolsScreen):
            return self.screen.query_one("#tools-table")
        return self.query_one(f"#{self._view()}")

    def action_vi_down(self) -> None:
        target = self._vi_target()
        target.focus()
        target.action_cursor_down() if isinstance(target, DataTable) else target.action_scroll_down()

    def action_vi_up(self) -> None:
        target = self._vi_target()
        target.focus()
        target.action_cursor_up() if isinstance(target, DataTable) else target.action_scroll_up()

    def action_vi_top(self) -> None:
        self._vi_edge(bottom=False)

    def action_vi_bottom(self) -> None:
        self._vi_edge(bottom=True)

    def _vi_edge(self, bottom: bool) -> None:
        target = self._vi_target()
        target.focus()
        if isinstance(target, DataTable):  # its scroll_home / scroll_end move sideways
            target.action_scroll_bottom() if bottom else target.action_scroll_top()
        else:
            target.action_scroll_end() if bottom else target.action_scroll_home()

    def action_tab_prev(self) -> None:
        self._cycle(-1)

    def action_tab_next(self) -> None:
        self._cycle(1)

    def _cycle(self, step: int) -> None:
        if isinstance(self.screen, ContainerScreen):
            tabs = self.screen.query_one("#pages", TabbedContent).query_one("Tabs")
            tabs.focus()  # the focused widget may be in the tab being left
            tabs.action_next_tab() if step > 0 else tabs.action_previous_tab()
            return
        views = list(self.VIEWS)
        self.action_view(views[(views.index(self._view()) + step) % len(views)])

    @on(Tabs.TabActivated, "#views")
    def _nav(self) -> None:
        view = self.query_one("#views", Tabs).active.removeprefix("nav-")  # the event may be older than the last switch
        if view != self._view():
            self.action_view(view)

    def _view(self) -> str:
        return self.query_one("#main", ContentSwitcher).current or "containers"

    @on(DataTable.RowSelected, "#containers")
    def _open_container(self) -> None:
        container = self._selected_container()
        if container is not None:
            self.push_screen(ContainerScreen(container))

    def check_action(self, action: str, parameters) -> Optional[bool]:
        # App bindings stay live under a dialog: a "s" typed there must not stop a container.
        if isinstance(self.screen, ModalScreen) and action in {b.action for b in self.BINDINGS}:
            return False
        # Only show (and run) the keys that mean something where the user is: list keys act on the
        # hidden list too, so they must stay off on the tools page and the container page.
        on_page = isinstance(self.screen, ContainerScreen)
        on_main = len(self.screen_stack) == 1
        view = self._view()
        if action in self.CONTAINER_KEYS.values():
            return on_page or (on_main and view == "containers")
        if action in ("install", "uninstall", "tools"):
            return on_main and view == "images"
        if action in ("mark", "visual"):
            return on_main and view != "dashboard"
        if action == "toggle_activity":
            return on_main or on_page  # the screens with the panel
        if action in ("tab_prev", "tab_next"):
            return on_page or on_main
        if action in ("filter", "view"):
            return on_main and (action == "view" or view != "dashboard")
        return True

    # ----- data ------------------------------------------------------------------

    @work(thread=True, exclusive=True, group="refresh")
    def action_refresh(self) -> None:
        containers = sorted(self.manager.list_containers(all=True), key=lambda c: c.name)
        images = self.manager.list_images()
        usage = self.manager.get_image_usage() or {}
        try:
            engine = self.manager.client.version()
        except Exception:
            engine = None
        current = {c.name: self.manager.is_container_image_current(c) for c in containers}
        self.call_from_thread(self._show, containers, images, usage, engine, current)

    def _show(self, containers, images, usage, engine=None, current=None) -> None:
        same_images = [i.id for i in images] == [i.id for i in self._data[1]]
        self._data = (containers, images, usage, engine, current or {})
        if [c.name for c in containers] != list(self.containers) or not same_images:
            self.visual = None  # rows moved under the range: drop it
        self.containers = {c.name: c for c in containers}
        self.marked &= set(self.containers)
        self._render()

        if isinstance(self.screen, ContainerScreen):
            current = self.containers.get(self.screen.container.name)
            if current is None:
                self.pop_screen()
                self.notify("The container no longer exists.")
            else:
                self.screen.show(current)

    def _render(self) -> None:
        """Fill the tables from the last Docker read, applying the filter and the marks."""
        containers, images, usage, _engine, current = self._data
        needle = self.query_one("#filter", Input).value.strip().lower()
        view, selected = self._view(), self._selection()
        self._painted = selected
        rows = []
        for container in containers:
            row = container_row(self.manager, container)
            stats = self.usage_stats.get(container.name) if container.status == "running" else None
            row += [self._cpu_cell(stats["cpu"]) if stats else NONE, _size(stats["used"]) if stats else NONE,
                    self._update_cell(container, current.get(container.name))]
            if needle and needle not in f"{container.name} {row[2]}".lower():
                continue
            row.insert(0, self._marker(container.name, selected if view == "containers" else (), self.marked))
            rows.append((container.name, row))
        keep = [i for i, column in enumerate(CONTAINER_COLUMNS) if not (self.narrow and column in NARROW_HIDDEN)]
        self._fill(self.query_one("#containers", DataTable), [(key, [row[i] for i in keep]) for key, row in rows])

        self.image_rows, rows, installed = {}, [], set()
        for image in images:
            variant = next((v for v, tag in self.manager.AVAILABLE_IMAGES.items() if tag in (image.tags or [])), None)
            installed.add(variant)
            # the official name first: the image may also have the one of a kept old version
            ref = self.manager.AVAILABLE_IMAGES[variant] if variant else image.tags[0] if image.tags else image.id
            self.image_rows[ref] = (ref, variant)
            update = self.updates.get(ref, "unchecked") if variant else "untracked"
            rows.append((ref, [escape(self._image_name(image)), variant or NONE, f"[{C.ok}]● installed[/]",
                               _size(image.attrs.get("Size", 0)), escape(", ".join(usage.get(image.id, []))) or NONE,
                               {True: f"[{C.warn}]⬆ available (i)[/]", False: f"[{C.ok}]✓ up to date[/]", None: "[dim]?[/]",
                                "untracked": NONE}.get(update, "[dim]checking…[/]")]))
        for variant in VARIANTS:
            if variant not in installed:
                self.image_rows[variant] = (None, variant)
                rows.append((variant, [f"[dim]{escape(self.manager.short_image_name(self.manager.AVAILABLE_IMAGES[variant]))}[/]",
                                       f"[dim]{variant}[/]", f"[{C.muted}]○ not installed[/]", NONE, NONE, NONE]))
        if needle:
            rows = [(key, row) for key, row in rows if needle in f"{row[0]} {row[1]}".lower()]
        self.marked_images &= set(self.image_rows)
        for key, row in rows:
            row.insert(0, self._marker(key, selected if view == "images" else (), self.marked_images))
        self._fill(self.query_one("#images", DataTable), rows)
        self._update_title()
        self._dashboard()
        self._empty_state(needle)

    @staticmethod
    def _marker(key: str, selected, marked) -> str:
        return (f"[b {C.accent}]▶[/]" if key in selected else " ") + (f"[b {C.warn}]✔[/]" if key in marked else " ")

    def _empty_state(self, needle: str) -> None:
        view, empty = self._view(), self.query_one("#empty", Static)
        message = ""
        if view != "dashboard" and not self.query_one(f"#{view}", DataTable).row_count:
            if needle:
                message = f"Nothing matches [b]{escape(needle)}[/].  Esc clears the filter."
            elif view == "containers":
                message = (f"[b]No container yet.[/]\n\nPress [b {C.accent}]n[/] to create one, "
                           "or run [b]nihil start <name>[/] in a terminal.")
        empty.update(message)
        empty.set_class(not message, "hidden")
        self.query_one("#main").set_class(bool(message), "empty")  # the message goes right under the header

    @staticmethod
    def _cpu_cell(cpu: float) -> str:
        color = C.err if cpu >= 80 else C.warn if cpu >= 40 else C.fg
        return f"[{color}]{cpu:5.1f} %[/]"

    def _update_cell(self, container, image_current: Optional[bool]) -> str:
        if image_current is False:
            return f"[{C.warn}]⬆ upgrade (u)[/]"  # the local image is newer than the container's
        if self.updates.get(container.attrs.get("Config", {}).get("Image")):
            return f"[{C.warn}]⬆ new image (U)[/]"  # the registry has a newer image
        return f"[{C.ok}]✓[/]"

    @work(thread=True, exclusive=True, group="updates")
    def check_updates(self) -> None:
        """Ask the registry whether installed nihil images have an update (network: on start and R only)."""
        if self._config is not None and not self._config.auto_check_updates:
            return
        tags = [tag for image in self.manager.list_images() for tag in image.tags or []
                if tag in self.manager.AVAILABLE_IMAGES.values()]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = dict(zip(tags, pool.map(self.manager.check_image_update, tags)))
        self.updates.update(results)
        self.call_from_thread(self._render)

    @work(thread=True, exclusive=True, group="usage")
    def poll_usage(self) -> None:
        """CPU and memory of running containers for the list (skipped while the list is not visible)."""
        if isinstance(self.screen, ContainerScreen) or self._view() != "containers":
            return
        running = [c for c in self._data[0] if c.status == "running"]
        def sample(container):
            try:
                return container.name, stats_numbers(container.stats(stream=False))
            except Exception:
                return container.name, None
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.usage_stats = {name: numbers for name, numbers in pool.map(sample, running) if numbers}
        self.call_from_thread(self._render)

    def _update_title(self) -> None:
        self._chrome()

    def _chrome(self) -> None:
        """The status line: what is loaded, what is selected or running, then the keys of the view."""
        containers, images = self._data[0], self._data[1]
        running = sum(c.status == "running" for c in containers)
        needle = self.query_one("#filter", Input).value.strip()
        parts = [f"{running} running, {len(containers) - running} stopped, {len(images)} image{'s' * (len(images) != 1)}"]
        if self.visual:
            parts.append(f"[b {C.accent}]VISUAL {len(self._painted)} selected[/]")
        if self._marks():
            parts.append(f"[b {C.warn}]{len(self._marks())} marked[/]")
        if self.tasks:
            now = time.monotonic()
            tasks = [f"{escape(task)} {_elapsed(now - start)}" for task, start in list(self.tasks.items())[:2]]
            shown = ", ".join(tasks) + (f" +{len(self.tasks) - 2}" if len(self.tasks) > 2 else "")
            parts.append(f"[b {C.warn}]⟳ {shown}[/]")
        if needle:
            parts.append(f"[{C.warn}]filter: {escape(needle)}[/]")
        parts.append(f"Keys: {self.VIEWS[self._view()]}")
        self.query_one("#status", Static).update(" | ".join(parts))
        self._empty_state(needle)

    # ----- filter and marks -----------------------------------------------------------

    def action_filter(self) -> None:
        box = self.query_one("#filter", Input)
        box.remove_class("hidden")
        box.focus()

    @on(Input.Changed, "#filter")
    def _filter_changed(self) -> None:
        self.visual = None  # its rows may be gone
        self._render()

    @on(Input.Submitted, "#filter")
    def _filter_done(self) -> None:
        self.query_one(f"#{self._view()}").focus()

    def _marks(self) -> set:
        """The marked rows of the list on screen."""
        return self.marked_images if self._view() == "images" else self.marked

    def action_mark(self) -> None:
        """Space: mark / unmark the current row, or the whole range selected with v."""
        marks, selected = self._marks(), self._selection()
        if selected:
            if selected <= marks:
                marks -= selected
            else:
                marks |= selected
            self.visual = None
            self._render()
            return
        table = self.query_one(f"#{self._view()}", DataTable)
        name = self._selected(f"#{self._view()}")
        if name is None:
            return
        marks ^= {name}
        self._render()
        table.move_cursor(row=table.cursor_row + 1)

    def action_visual(self) -> None:
        """v: select from here to the cursor; v again or Esc drops the selection."""
        self.visual = None if self.visual else self._selected(f"#{self._view()}")
        self._render()

    def _selection(self) -> set:
        """Rows between the one where v was pressed and the cursor, in the list on screen."""
        if not self.visual:  # always so on the dashboard, which has no list
            return set()
        name = self._selected(f"#{self._view()}")
        if name is None:
            return set()
        names = [key.value for key in self.query_one(f"#{self._view()}", DataTable).rows]
        start, end = sorted((names.index(self.visual), names.index(name)))
        return set(names[start:end + 1])

    @on(DataTable.RowHighlighted, "#containers, #images")
    def _repaint_selection(self) -> None:
        if self._selection() != self._painted:  # _render() moves the cursor too: do not loop
            self._render()

    def action_clear(self) -> None:
        """Esc on the lists: drop the range selection, else clear the filter, then the marks."""
        box = self.query_one("#filter", Input)
        if self.visual:
            self.visual = None
        elif box.value or not box.has_class("hidden"):
            box.value = ""
            box.add_class("hidden")
            if self._view() != "dashboard":
                self.query_one(f"#{self._view()}").focus()
        else:
            self._marks().clear()
        self._render()

    def _dashboard(self) -> None:
        containers, images, _usage, engine, current = self._data
        running = [c for c in containers if c.status == "running"]
        outdated = [c.name for c in containers
                    if "⬆" in self._update_cell(c, current.get(c.name))]
        size = _size(sum(i.attrs.get("Size", 0) for i in images))
        tiles = {
            "running": ("Running", f"[b {C.ok}]{len(running)}[/] [dim]/ {len(containers)}[/]", "containers"),
            "images": ("Images", f"[b {C.accent}]{len(images)}[/]", f"{size} on disk"),
            "updates": ("Updates", f"[b {C.warn if outdated else C.ok}]{len(outdated)}[/]",
                        "containers to upgrade (u / U)" if outdated else "everything is current"),
        }
        for key, (title, value, caption) in tiles.items():
            tile = self.query_one(f"#tile-{key}", Static)
            tile.border_title = title
            tile.update(f"{value}\n[dim]{caption}[/]")

        lines = []
        for c in sorted(containers, key=lambda c: (c.status != "running", c.name)):
            stats = self.usage_stats.get(c.name) if c.status == "running" else None
            extra = [vpn_label(c)] if vpn_label(c) != "-" else []
            if browser_ui_url(c):
                extra.append("browser UI")
            load = f"  [dim]{stats['cpu']:.0f} % cpu[/]" if stats else ""
            dot = f"[{C.ok}]●[/]" if c.status == "running" else f"[{C.muted}]○[/]"
            lines.append(f"{dot} [b]{escape(c.name)}[/]  [dim]{escape(self.manager.short_image_name(c.attrs.get('Config', {}).get('Image', '?')))}"
                         f"{'  ·  ' + '  ·  '.join(extra) if extra else ''}[/]{load}")
        box = self.query_one("#dash-containers", Static)
        box.border_title = "Containers"
        box.update("\n".join(lines) or "[dim]No container yet: press [b]n[/] to create one.[/]")

        system = [("nihil", __version__)]
        if self._config is not None:
            system.append(("Images from", f"{self._config.image_source_active} · {self._config.image_channel}"))
        if engine:
            system.append(("Docker", f"{engine.get('Version', '?')}  [dim]{engine.get('Os', '?')}/{engine.get('Arch', '?')}[/]"))
        system.append(("Update check", "on start and R" if self._config is None or self._config.auto_check_updates
                       else "[dim]off (updates.auto_check)[/]"))
        box = self.query_one("#dash-system", Static)
        box.border_title = "System"
        box.update(card(system))

    @staticmethod
    def _fill(table: DataTable, rows) -> None:
        """Replace the rows but keep the cursor on the same key."""
        keys = [key for key, _ in rows]
        if keys and keys == [key.value for key in table.rows]:
            # clear() scrolls to the top until the next frame: the periodic refresh must not flash
            for y, (_key, row) in enumerate(rows):
                for x, (old, new) in enumerate(zip(table.get_row_at(y), row)):
                    if old != new:
                        table.update_cell_at(Coordinate(y, x), new, update_width=True)
            return
        current, scroll_y = None, table.scroll_y
        if table.row_count:
            current = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        table.clear()
        for key, row in rows:
            table.add_row(*row, key=key)
        if current in keys:
            table.scroll_y = scroll_y
            table.move_cursor(row=keys.index(current))

    def _selected(self, table_id: str) -> Optional[str]:
        table = self.query_one(table_id, DataTable)
        if not table.row_count:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    def _selected_container(self):
        return self.containers.get(self._selected("#containers"))

    def _target_container(self):
        """The container shown on the container page, else the one selected in the list."""
        if isinstance(self.screen, ContainerScreen):
            return self.screen.container
        if self._view() != "containers":
            return None
        return self._selected_container()

    # ----- running nihil commands ----------------------------------------------------

    def run_cli(self, argv: List[str], pause: bool = True) -> None:
        """Run `nihil <argv>` in the real terminal (commands that ask questions), then come back."""
        with self.suspend():
            print(f"$ nihil {shlex.join(argv)}")
            cli.main(argv)
            if pause:
                try:
                    input("\nPress Enter to return to nht...")
                except (EOFError, KeyboardInterrupt):
                    pass
        self.action_refresh()

    @work(thread=True, group="tasks")
    def run_background(self, argv: List[str]) -> None:
        """Run `nihil <argv>` without input; its output goes to the Activity panel.

        A command typed with ':' gets a pseudo-terminal, to keep its colours.
        """
        typed = argv[0] == "exec"  # with ':'
        on_tty = typed and hasattr(os, "openpty")
        label = f"{argv[1]} > {argv[-1]}" if typed else f"nihil {shlex.join(argv)}"
        task = " ".join(argv[:2])
        self.call_from_thread(self._track_task, task, True)
        self.call_from_thread(self._activity_visible, True)
        if not on_tty:  # there, the container prints its prompt and the command
            self.call_from_thread(self._activity_write, f"[b cyan]$ {escape(label)}[/]")
        # Unbuffered: a piped Python child otherwise holds its output until it exits.
        env = {**os.environ, "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "120", "PYTHONUNBUFFERED": "1"}
        try:
            if on_tty:
                code = self._run_on_tty(argv, env)
            else:
                proc = subprocess.Popen(NIHIL_CMD + argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True, errors="replace", env=env)
                self._activity_stream(line.rstrip("\n") for line in proc.stdout)
                code = proc.wait()
        except OSError as exc:
            self.call_from_thread(self._activity_write, f"[red]{escape(str(exc))}[/]")
            code = 1
        # The label can hold a command typed with ':' ("[" in an nmap range...): never read it as markup.
        if code == 0:
            self.call_from_thread(self.notify, f"✓ {escape(label)}")
        else:
            self.call_from_thread(self.notify, f"✗ {escape(label)} (exit {code}), see Activity", severity="error")
        self.call_from_thread(self._track_task, task, False)
        self.call_from_thread(self.action_refresh)

    def _activity_stream(self, lines: Iterable[str]) -> None:
        decoder = AnsiDecoder()  # one for all the lines: a colour can span several
        for line in lines:
            self.call_from_thread(self._activity_write, decode_colours(decoder, line))

    def _run_on_tty(self, argv: List[str], env: Dict[str, str]) -> int:
        import termios  # not on Windows

        master, slave = os.openpty()
        try:
            try:
                termios.tcsetwinsize(slave, PTY_SIZE)
                proc = subprocess.Popen(NIHIL_CMD + exec_on_tty(argv), stdin=slave, stdout=slave, stderr=slave, env=env)
            finally:
                os.close(slave)  # else the end of the output never comes
            self._activity_stream(line for line in pty_lines(master) if line.rstrip("\r") != ZLE_NOISE)
            return proc.wait()
        finally:
            os.close(master)

    def _track_task(self, task: str, running: bool) -> None:
        if running:
            self.tasks[task] = time.monotonic()
        else:
            self.tasks.pop(task, None)
        self._chrome()

    def run_container_action(self, action: str) -> None:
        getattr(self, f"action_{action}")()

    def _targets(self) -> List:
        """On the list, the range selected with v, else the marked containers, else the current one."""
        names = self._selection() or self.marked
        if names and not isinstance(self.screen, ContainerScreen) and self._view() == "containers":
            return [self.containers[name] for name in sorted(names) if name in self.containers]
        container = self._target_container()
        return [container] if container is not None else []

    def _with_containers(self, build) -> None:
        targets = self._targets()
        if not targets:
            if self._view() == "containers":
                self.notify("No container selected.", severity="warning")
            return
        build(targets, [c.name for c in targets])

    def _unmark(self) -> None:
        if self._marks() or self.visual:
            self.visual = None
            self._marks().clear()
            self._render()

    def _with_container(self, build) -> None:
        container = self._target_container()
        if container is None:
            if self._view() == "containers":
                self.notify("No container selected.", severity="warning")
            return
        build(container)

    def _activity_visible(self, visible: bool) -> None:
        self.activity_shown = visible
        for panel in self.activity_panels:
            panel.set_class(not visible, "hidden")

    def _activity_write(self, line: Union[str, Text]) -> None:
        self.activity_lines.append(line)
        for panel in self.activity_panels:
            panel.write(line)

    # ----- container actions --------------------------------------------------------

    def action_shell(self) -> None:
        self._with_container(lambda c: self.run_cli(
            ["exec", c.name] if c.status == "running" else ["start", c.name], pause=False))

    def action_start_stop(self) -> None:
        def run(targets, _names):
            running = [c.name for c in targets if c.status == "running"]
            if running:
                self.run_background(["stop", *running])
            for container in targets:  # `nihil start` takes one name
                if container.status != "running":
                    self.run_background(["start", container.name, "--no-shell"])
            self._unmark()
        self._with_containers(run)

    def _batch(self, argv_for) -> None:
        def run(_targets, names):
            self.run_background(argv_for(names))
            self._unmark()
        self._with_containers(run)

    def action_restart(self) -> None:
        self._batch(lambda names: ["restart", *names, "--no-shell"])

    def action_upgrade(self) -> None:
        self._batch(lambda names: ["upgrade", *names])

    def action_upgrade_pull(self) -> None:
        self._batch(lambda names: ["upgrade", *names, "--pull"])

    def _confirm_then(self, question: str, argv: List[str]) -> None:
        def done(confirmed: Optional[bool]) -> None:
            if confirmed:
                self.run_background(argv)
                self._unmark()
        self.push_screen(ConfirmScreen(question), done)

    def action_remove(self) -> None:
        self._with_containers(lambda _t, names: self._confirm_then(
            f"Remove {', '.join(names)}? Workspaces are kept.", ["remove", *names, "--force"]))

    def action_remove_wipe(self) -> None:
        # nihil only wipes ~/.nihil/workspaces/<name>, never a folder mounted with --workspace.
        self._with_containers(lambda _t, names: self._confirm_then(
            f"Remove {', '.join(names)} AND permanently delete their folders in ~/.nihil/workspaces?",
            ["remove", *names, "--wipe", "--force"]))

    def action_browser(self) -> None:
        def open_ui(container):
            url = browser_ui_url(container)
            if not url:
                self.notify(f"{container.name} has no browser UI (create it with --browser-ui).", severity="warning")
                return
            webbrowser.open(url)
            password = load_password(container.name)
            if password:
                self.copy_to_clipboard(password)  # OSC 52: never printed on screen
                self.notify(f"Opened {url}. User root, password copied to the clipboard.", timeout=8)
            else:
                self.notify(f"Opened {url}. Password: nihil info --containers {container.name}", timeout=8)
        self._with_container(open_ui)

    def action_workspace(self) -> None:
        def open_folder(container):
            path = workspace_path(container)
            if not path or not os.path.isdir(path):
                self.notify(f"{container.name} has no workspace folder on this machine.", severity="warning")
                return
            opener = shutil.which("xdg-open") or shutil.which("open")
            if opener is None:
                self.copy_to_clipboard(path)
                self.notify(f"No file manager opener found; path copied: {escape(path)}")
                return
            # No shell: the path is one argument, whatever it contains.
            subprocess.Popen([opener, path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            self.notify(f"Opened {escape(path)}")
        self._with_container(open_folder)

    def action_command(self) -> None:
        def ask(container):
            if container.status != "running":
                self.notify(f"Start {container.name} first.", severity="warning")
                return
            def done(command: Optional[str]) -> None:
                if command:  # as typed in the container's shell: aliases, pipes, globs
                    self.run_background(["exec", container.name, "--", "zsh", "-ic", command])
            self.push_screen(CommandScreen(container.name), done)
        self._with_container(ask)

    def action_new(self) -> None:
        def done(argv: Optional[List[str]]) -> None:
            if not argv:
                return
            if "--no-shell" in argv:
                self.run_background(argv)
            else:
                self.run_cli(argv, pause=False)
        self.push_screen(NewContainerScreen(), done)

    def action_doctor(self) -> None:
        self.run_background(["doctor"])

    def action_refresh_all(self) -> None:
        self.action_refresh()
        self.check_updates()

    def _set_columns(self, width: Optional[int] = None) -> None:
        narrow = (width or self.size.width) < NARROW
        if narrow == self.narrow:
            return
        self.narrow = narrow
        table = self.query_one("#containers", DataTable)
        table.clear(columns=True)
        table.add_columns(*(c for c in CONTAINER_COLUMNS if not (narrow and c in NARROW_HIDDEN)))

    def on_resize(self, event: events.Resize) -> None:
        if self.is_mounted and self.narrow is not None and (event.size.width < NARROW) != self.narrow:
            self.visual = None  # the columns are rebuilt, which resets the cursor
            self._set_columns(event.size.width)
            self._render()

    def watch_theme(self, theme: str) -> None:
        C.__dict__.update(PALETTES.get(theme, PALETTES["nihil"]))
        if self.is_mounted:
            self._render()
            if isinstance(self.screen, ContainerScreen):
                self.screen._shown = None  # same container, new colours: redraw anyway
                self.screen.show(self.screen.container)

    def action_toggle_theme(self) -> None:
        self.theme = "nihil-light" if self.theme == "nihil" else "nihil"
        try:
            THEME_FILE.write_text(self.theme + "\n", encoding="utf-8")
        except OSError:
            pass  # still switched for this session
        self.notify(f"Theme: {'light' if self.theme == 'nihil-light' else 'dark'}")

    def action_toggle_activity(self) -> None:
        self._activity_visible(not self.activity_shown)

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    # ----- image actions --------------------------------------------------------------

    def _target_images(self) -> List[tuple]:
        """(ref, variant) of the range selected with v, else of the marked images, else of the current one."""
        names = self._selection() or self.marked_images or {self._selected("#images")}
        return [row for key, row in self.image_rows.items() if key in names]

    def action_install(self) -> None:
        if self._view() != "images" or isinstance(self.screen, ContainerScreen):
            return
        variants = [variant for _ref, variant in self._target_images() if variant]
        if not variants:
            self.notify("This is an old or local image: nothing to update. Use i on a row with a variant.", severity="warning")
            return
        self.run_background(["install", *variants])
        self._unmark()

    def action_tools(self) -> None:
        if self._view() != "images" or isinstance(self.screen, (ContainerScreen, ToolsScreen)):
            return
        ref, _variant = self.image_rows.get(self._selected("#images"), (None, None))
        if ref is None:
            self.notify("Install the image first (i) to list its tools.", severity="warning")
            return
        self.push_screen(ToolsScreen(ref))

    def action_uninstall(self) -> None:
        if self._view() != "images" or isinstance(self.screen, ContainerScreen):
            return
        refs = [ref for ref, _variant in self._target_images() if ref]
        if not refs:
            self.notify("This image is not installed.", severity="warning")
            return
        self.run_cli(["uninstall", *refs])  # asks whether to remove the containers using them
        self._unmark()


def main() -> int:
    from nihil.exceptions import NihilError
    try:
        NihilTUI().run()
    except NihilError as exc:
        print(f"nht: {exc}")
        return 1
    return 0

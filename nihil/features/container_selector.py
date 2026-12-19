"""Checkbox selector to pick several containers at once (nihil remove without names)."""

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.coordinate import Coordinate
from textual.widgets import DataTable, Footer, Header, Static


class ContainerSelector(App[list[str] | None]):
    CSS = """
    Screen { layout: vertical; }
    Screen:inline { height: 70vh; }
    #panel-wrap { height: 1fr; width: 100%; align: center middle; }
    #panel { width: 95%; height: 100%; border: round $accent; padding: 1; }
    #title { height: 1; }
    DataTable { height: 1fr; }
    """
    BINDINGS = [
        Binding("j", "move_down", show=False),
        Binding("k", "move_up", show=False),
        Binding("space", "toggle", "Select"),
        Binding("a", "toggle_all", "All"),
        Binding("enter", "select", "Confirm", priority=True),
        Binding("q", "cancel", "Cancel"),
    ]

    def __init__(self, headers: list[str], rows: list[list[str]], title: str) -> None:
        super().__init__()
        self.headers = headers
        self.rows = rows
        self.title_text = title
        self.selected: set[int] = set()

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Container(id="panel-wrap"):
            with Container(id="panel"):
                yield Static(self.title_text, id="title")
                yield Static("↑/↓ or j/k: move | Space: select | a: select all | Enter: confirm (current row if none selected) | q: cancel")
                yield DataTable(id="containers", cursor_type="row")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one(DataTable)
        table.add_column("SELECT", width=8)
        for header in self.headers:
            table.add_column(header)
        for row in self.rows:
            table.add_row("[ ]", *row)
        table.focus()

    def _mark(self, row: int) -> None:
        marker = "[✓]" if row in self.selected else "[ ]"
        self.query_one(DataTable).update_cell_at(Coordinate(row, 0), marker)

    def action_move_down(self) -> None:
        table = self.query_one(DataTable)
        table.move_cursor(row=min((table.cursor_row or 0) + 1, max(table.row_count - 1, 0)))

    def action_move_up(self) -> None:
        table = self.query_one(DataTable)
        table.move_cursor(row=max((table.cursor_row or 0) - 1, 0))

    def action_toggle(self) -> None:
        row = self.query_one(DataTable).cursor_row or 0
        self.selected ^= {row}
        self._mark(row)

    def action_toggle_all(self) -> None:
        self.selected = set() if len(self.selected) == len(self.rows) else set(range(len(self.rows)))
        for row in range(len(self.rows)):
            self._mark(row)

    def action_select(self) -> None:
        chosen = sorted(self.selected) or [self.query_one(DataTable).cursor_row or 0]
        self.exit([str(self.rows[i][0]) for i in chosen])

    def action_cancel(self) -> None:
        self.exit(None)


def select_containers(headers: list[str], rows: list[list[str]], title: str) -> list[str] | None:
    """str(rows[i][0]) must be the container name (cells may be Rich Text). Returns the chosen names, or None if cancelled."""
    return ContainerSelector(headers, rows, title).run(inline=True)

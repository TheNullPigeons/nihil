"""Checkbox selector to pick several containers at once (nihil remove / nihil upgrade without names).
Keys follow the tool selector: j/k, g/G, Space, v (range), / (search), a (all), Enter, q.
Also lists the orphaned workspaces of nihil remove --workspaces, where e checks the empty ones
and a count typed first (3e) checks those holding exactly that many items."""

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.coordinate import Coordinate
from textual.widgets import DataTable, Footer, Header, Input, Static

HELP = ("↑/↓ or j/k: move | g/G: top/bottom | /: search | Space: select | v: select a range | "
        "a: select all | Enter: confirm (current row if none selected) | q: cancel")


def _fuzzy_match(query: str, *values: str) -> bool:
    """Match each query word as an ordered subsequence of one column, like nihil-history's TUI search
    ("ful out" finds a full image that is Outdated)."""
    fields = [value.lower() for value in values]
    return all(any(all(char in chars for char in word) for chars in map(iter, fields)) for word in query.split())


class ContainerSelector(App[list[str] | None]):
    CSS = """
    Screen { layout: vertical; }
    Screen:inline { height: 70vh; }
    #panel-wrap { height: 1fr; width: 100%; align: center middle; }
    #panel { width: 95%; height: 100%; border: round $accent; padding: 1; }
    #title { height: 1; }
    #search { display: none; height: 3; border: solid $accent; }
    DataTable { height: 1fr; }
    """
    BINDINGS = [
        Binding("j", "move_down", show=False),
        Binding("k", "move_up", show=False),
        Binding("g", "move_top", "Top", show=False),
        Binding("G", "move_bottom", "Bottom", show=False),
        Binding("space", "toggle", "Select"),
        Binding("v", "visual_toggle", "Visual (range)"),
        Binding("/", "search_open", "Search"),
        Binding("a", "toggle_all", "All"),
        Binding("e", "toggle_count", "Empty (3e: 3 items)"),
        Binding("escape", "escape", show=False),
        Binding("enter", "select", "Confirm", priority=True),
        Binding("q", "cancel", "Cancel"),
    ]

    def __init__(self, headers: list[str], rows: list[list[str]], title: str,
                 count_column: int | None = None) -> None:
        super().__init__()
        self.headers = headers
        self.rows = rows
        self.count_column = count_column  # column of the item count that `e` / `3e` matches; None: no such key
        self.count = ""  # digits typed before `e`
        self.help = HELP + (" | e: select the empty ones | 3e: those with 3 items" if count_column is not None else "")
        self.title_text = title
        self.selected: set[int] = set()  # indexes into self.rows, kept while the search hides rows
        self.shown: list[int] = list(range(len(rows)))  # indexes shown, in table order
        self.visual_anchor: int | None = None  # table row where visual (range) mode started

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Container(id="panel-wrap"):
            with Container(id="panel"):
                yield Static(self.title_text, id="title")
                yield Static(self.help, id="status")
                yield Input(placeholder="/search...", id="search")
                yield DataTable(id="containers", cursor_type="row")
        yield Footer()

    def on_mount(self) -> None:
        table = self._table()
        table.add_column("SELECT", width=8)  # " [ ]", "▶[✓]" in visual mode
        for header in self.headers:
            table.add_column(header)
        self._render()
        table.focus()

    def _table(self) -> DataTable:
        return self.query_one("#containers", DataTable)

    def _search(self) -> Input:
        return self.query_one("#search", Input)

    def _cursor(self) -> int:
        return self._table().cursor_row or 0

    def _visual_rows(self) -> range:
        if self.visual_anchor is None:
            return range(0)
        cursor = self._cursor()
        return range(min(self.visual_anchor, cursor), max(self.visual_anchor, cursor) + 1)

    def _marker(self, row: int) -> str:
        return ("▶" if row in self._visual_rows() else " ") + ("[✓]" if self.shown[row] in self.selected else "[ ]")

    def _refresh_markers(self) -> None:
        for row in range(len(self.shown)):
            self._table().update_cell_at(Coordinate(row, 0), self._marker(row))

    def _render(self) -> None:
        """Rebuild the rows after the search changed which containers are shown."""
        table = self._table()
        table.clear()
        for row, index in enumerate(self.shown):
            table.add_row(self._marker(row), *self.rows[index])

    def _filter(self, query: str) -> None:
        query = query.strip().lower()
        self.shown = [i for i, row in enumerate(self.rows) if _fuzzy_match(query, *map(str, row))]
        self.visual_anchor = None
        self._render()
        self._update_status()

    def _update_status(self) -> None:
        query = self._search().value.strip().lower()
        if self.count:
            status = f"{self.count}e: select the rows with {int(self.count)} item(s) | Esc: cancel"
        else:
            status = f"Search: {query} | {len(self.shown)} result(s)" if query else self.help
        self.query_one("#status", Static).update(status)

    def on_key(self, event) -> None:
        """Digits typed in the list are the count for `e` (vim style: 3e)."""
        if self.count_column is not None and not self._search().has_focus and (event.character or "").isdigit():
            self.count += event.character
            self._update_status()

    def _close_search(self, *, clear: bool) -> None:
        search = self._search()
        search.display = False
        if clear:
            search.value = ""
            self._filter("")
        self._table().focus()

    @on(Input.Changed, "#search")
    def _on_search_changed(self, event: Input.Changed) -> None:
        self._filter(event.value)

    def _move(self, row: int) -> None:
        self._table().move_cursor(row=min(max(row, 0), max(len(self.shown) - 1, 0)))
        if self.visual_anchor is not None:
            self._refresh_markers()

    def action_move_down(self) -> None:
        self._move(self._cursor() + 1)

    def action_move_up(self) -> None:
        self._move(self._cursor() - 1)

    def action_move_top(self) -> None:
        self._move(0)

    def action_move_bottom(self) -> None:
        self._move(len(self.shown) - 1)

    def action_search_open(self) -> None:
        search = self._search()
        search.display = True
        search.focus()

    def action_visual_toggle(self) -> None:
        if self.shown:
            self.visual_anchor = None if self.visual_anchor is not None else self._cursor()
            self._refresh_markers()

    def action_escape(self) -> None:
        """Escape drops a typed count, else leaves the search box (clearing it), else visual mode, else clears an active filter."""
        if self.count:
            self.count = ""
            self._update_status()
            return
        if self.visual_anchor is not None and not self._search().has_focus:
            self.action_visual_toggle()
        elif self._search().has_focus or len(self.shown) < len(self.rows):
            self._close_search(clear=True)

    def action_toggle(self) -> None:
        if not self.shown:
            return
        rows = {self.shown[r] for r in (self._visual_rows() or [self._cursor()])}
        # A range is checked if any row in it is unchecked, else unchecked (same rule as the tool selector).
        self.selected = (self.selected | rows) if rows - self.selected else (self.selected - rows)
        self.visual_anchor = None
        self._refresh_markers()

    def action_toggle_all(self) -> None:
        shown = set(self.shown)
        self.selected = (self.selected - shown) if shown <= self.selected else (self.selected | shown)
        self._refresh_markers()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Hide `e` when the rows have no item count (containers)."""
        return action != "toggle_count" or self.count_column is not None

    def action_toggle_count(self) -> None:
        wanted, self.count = str(int(self.count or 0)), ""
        rows = {i for i in self.shown if str(self.rows[i][self.count_column]) == wanted}
        self.selected = (self.selected - rows) if rows <= self.selected else (self.selected | rows)
        self._refresh_markers()
        self._update_status()

    def action_select(self) -> None:
        if self._search().has_focus:  # Enter in the search box keeps the filter and goes back to the list
            self._close_search(clear=False)
            return
        chosen = sorted(self.selected) or self.shown[self._cursor():self._cursor() + 1]
        if chosen:
            self.exit([str(self.rows[i][0]) for i in chosen])

    def action_cancel(self) -> None:
        self.exit(None)


def select_containers(headers: list[str], rows: list[list[str]], title: str,
                      count_column: int | None = None) -> list[str] | None:
    """str(rows[i][0]) must be the container name (cells may be Rich Text). Returns the chosen names, or None if cancelled.
    count_column: index of the column holding an item count; enables `e` (0 items) and `3e` (exactly 3)."""
    return ContainerSelector(headers, rows, title, count_column).run(inline=True)

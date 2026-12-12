"""Interactive review and explicit execution of local file operations."""

from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import ClassVar, Literal

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Select,
    Static,
    TabbedContent,
    TabPane,
    Tabs,
)

from .config import Config
from .history import History
from .safety import Safety, valid_state_path
from .service import (
    idle_watch,
    start_background,
    stop_watch,
    watch_log_path,
    watch_status,
)
from .system_clean import ReviewRow, recycle_rows, scan_view
from .tray import open_path

View = Literal["large", "dedup", "dev-system"]
_ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError)


def _size(count: int) -> str:
    value = float(count)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024
    raise AssertionError("unreachable size unit")


def _line(value: object) -> str:
    """Keep filenames and untrusted log text on one terminal line."""
    return "".join(
        char if char.isprintable() else repr(char)[1:-1] for char in str(value)
    )


class Decision(ModalScreen[str]):
    """Every operation that can change managed files starts with Cancel focused."""

    BINDINGS: ClassVar[list[BindingType]] = [("escape", "cancel", "取消")]

    def __init__(
        self,
        title: str,
        details: Iterable[str],
        execute_label: str,
        *,
        preview_label: str | None = None,
    ) -> None:
        super().__init__()
        self.heading = title
        self.details = "\n".join(details)
        self.execute_label = execute_label
        self.preview_label = preview_label

    def compose(self) -> ComposeResult:
        with Vertical(id="decision"):
            yield Label(Text(self.heading), classes="heading")
            with VerticalScroll(id="decision-details"):
                yield Static(Text(self.details))
            with Horizontal(classes="buttons"):
                yield Button("取消", id="cancel")
                if self.preview_label:
                    yield Button(self.preview_label, id="preview", variant="primary")
                yield Button(self.execute_label, id="execute", variant="warning")

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id or "cancel")

    def action_cancel(self) -> None:
        self.dismiss("cancel")


class ReviewTable(DataTable[Text]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("space", "mark", "勾选"),
        Binding("a", "mark_all", "勾选当前结果"),
        Binding("enter", "review", "预览回收"),
    ]

    class Command(Message):
        def __init__(self, action: str) -> None:
            super().__init__()
            self.action = action

    def action_mark(self) -> None:
        self.post_message(self.Command("mark"))

    def action_mark_all(self) -> None:
        self.post_message(self.Command("all"))

    def action_review(self) -> None:
        self.post_message(self.Command("review"))


class ReviewPane(Vertical):
    def __init__(
        self, view: View, config: Config, history: History, safety: Safety
    ) -> None:
        super().__init__(id=f"view-{view}")
        self.view, self.config, self.history, self.policy = (
            view,
            config,
            history,
            safety,
        )
        self.records: list[ReviewRow] = []
        self.visible_rows: list[int] = []
        self.selected: set[int] = set()
        self._generation = 0
        self._cancel = threading.Event()
        self._executing = False
        self._ready = False

    def compose(self) -> ComposeResult:
        root = self.config.watch_dirs[-1] if self.config.watch_dirs else Path.cwd()
        with Horizontal(classes="path-bar"):
            yield Label("扫描目录")
            yield Input(str(root), id=f"path-{self.view}", name="path")
            yield Button("扫描", id=f"scan-{self.view}", name="scan", variant="primary")
        with Horizontal(classes="filter-bar"):
            yield Input(
                placeholder="筛选名称或路径", id=f"filter-{self.view}", name="filter"
            )
            if self.view == "dev-system":
                yield Select(
                    [("全部类别", "")],
                    allow_blank=False,
                    value="",
                    id="category",
                    name="category",
                )
        yield ReviewTable(
            id=f"table-{self.view}", cursor_type="row", zebra_stripes=True
        )
        yield Static("选择目录后开始扫描", id=f"status-{self.view}", classes="status")
        with Horizontal(classes="buttons"):
            label = {
                "large": "勾选当前结果",
                "dedup": "全选旧副本",
                "dev-system": "勾选当前类别",
            }[self.view]
            yield Button(label, name="all", id=f"all-{self.view}")
            yield Button("清空勾选", name="clear", id=f"clear-{self.view}")
            yield Button(
                "预览回收",
                name="review",
                id=f"review-{self.view}",
                variant="primary",
                disabled=True,
            )
        yield Static("已勾选可释放空间  0 B", id=f"total-{self.view}", classes="total")

    @property
    def table(self) -> ReviewTable:
        return self.query_one(ReviewTable)

    def on_mount(self) -> None:
        self.table.add_column("勾选", key="mark", width=5)
        self.table.add_column("逻辑大小")
        self.table.add_column("文件名", width=25)
        self.table.add_columns("分组", "类别 / 操作", "完整路径")
        self._ready = True

    def _status(self, message: str) -> None:
        self.query_one(f"#status-{self.view}", Static).update(Text(message))

    def _invalidate(self) -> None:
        self._cancel.set()
        self._generation += 1
        self.records.clear()
        self.selected.clear()
        if self.view == "dev-system":
            self.query_one(Select).set_options([("全部类别", "")])
        self._render_rows()

    def on_input_changed(self, event: Input.Changed) -> None:
        if not self._ready:
            return
        if event.input.name == "path":
            self._invalidate()
            self._status("选择目录后开始扫描")
        else:
            self._render_rows()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.name == "path":
            self.start_scan()
        else:
            self.table.focus()

    def on_select_changed(self, event: Select.Changed) -> None:
        if self._ready:
            self._render_rows()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self._command(event.button.name or "")

    @on(ReviewTable.Command)
    def table_command(self, event: ReviewTable.Command) -> None:
        self._command(event.action)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        # Mouse selection toggles a row; Enter explicitly opens the preview.
        self._command("mark")

    def _command(self, action: str) -> None:
        if self._executing:
            return
        if action == "scan":
            self.start_scan()
        elif action == "review":
            self.preview()
        elif action == "clear":
            self.selected.clear()
            self._render_rows()
        elif action == "all":
            self.selected.update(
                i for i in self.visible_rows if self.records[i].selectable
            )
            self._render_rows()
        elif action == "mark" and self.visible_rows:
            index = self.visible_rows[self.table.cursor_row]
            if self.records[index].selectable:
                self.selected.symmetric_difference_update({index})
                self.table.update_cell(str(index), "mark", self._mark(index))
                self._update_total()

    def _mark(self, index: int) -> Text:
        if not self.records[index].selectable:
            return Text("保留", style="green")
        return Text("☑" if index in self.selected else "☐", style="bold cyan")

    def _render_rows(self) -> None:
        term = self.query_one(f"#filter-{self.view}", Input).value.casefold()
        category = self.query_one(Select).value if self.view == "dev-system" else ""
        position = self.table.cursor_row
        self.table.clear()
        self.visible_rows = []
        for i, row in enumerate(self.records):
            if isinstance(category, str) and category and category != row.group:
                continue
            if term and term not in f"{row.path} {row.group} {row.label}".casefold():
                continue
            self.visible_rows.append(i)
            self.table.add_row(
                self._mark(i),
                Text(_size(row.size)),
                Text(_line(row.path.name), overflow="ellipsis", no_wrap=True),
                Text(_line(row.group)),
                Text(_line(row.label)),
                Text(_line(row.path)),
                key=str(i),
            )
        if self.visible_rows:
            self.table.move_cursor(
                row=min(position, len(self.visible_rows) - 1), animate=False
            )
        self._update_total()

    def _update_total(self) -> None:
        size = sum(self.records[i].size for i in self.selected)
        hidden = len(self.selected.difference(self.visible_rows))
        detail = f"（含筛选外 {hidden} 项）" if hidden else ""
        total = f"已勾选可释放空间  {_size(size)}  ·  {len(self.selected)} 项{detail}"
        self.query_one(f"#total-{self.view}", Static).update(Text(total))
        self.query_one(f"#review-{self.view}", Button).disabled = not self.selected

    def start_scan(self) -> None:
        if self._executing:
            return
        self._invalidate()
        value = self.query_one(f"#path-{self.view}", Input).value.strip()
        if not value:
            self._status("请输入扫描目录")
            return
        try:
            root = Path(value).expanduser().absolute()
            if not self.policy.allowed(root) or not root.is_dir():
                raise ValueError(f"目录不存在、受保护或已忽略 · {_line(root)}")
        except _ERRORS as error:
            self._status(str(error))
            return
        self._cancel = threading.Event()
        self._status("正在扫描…")
        self.run_worker(
            self._scan(root, self._generation, self._cancel),
            group="scan",
            exclusive=True,
        )

    async def _scan(self, root: Path, generation: int, stop: threading.Event) -> None:
        loop = asyncio.get_running_loop()
        last = 0.0
        count = 0

        def show_progress(message: str) -> None:
            if generation == self._generation and self.is_mounted:
                self._status(message)

        def progress(path: Path) -> None:
            nonlocal last, count
            if stop.is_set():
                raise asyncio.CancelledError
            count += 1
            now = time.monotonic()
            if now - last >= 0.3:
                last = now
                loop.call_soon_threadsafe(
                    show_progress, f"扫描中 · {count:,} 项 · {_line(path)}"
                )

        try:
            rows, issues = await asyncio.to_thread(
                scan_view, self.view, root, self.config, self.policy, progress=progress
            )
        except _ERRORS as error:
            show_progress(f"扫描失败 · {error}")
            return
        if stop.is_set() or generation != self._generation:
            return
        self.records = rows
        if self.view == "dev-system":
            groups = sorted({row.group for row in rows})
            self.query_one(Select).set_options(
                [("全部类别", ""), *((Text(_line(g)), g) for g in groups)]
            )
        self._render_rows()
        self._status(
            f"扫描完成 · {len(rows):,} 项"
            + (
                f" · 跳过 {len(issues)} 项：{_line(issues[0].message)}"
                if issues
                else ""
            )
        )
        page = "deep" if self.view == "dev-system" else self.view
        if (
            not isinstance(self.app.screen, ModalScreen)
            and self.app.query_one(TabbedContent).active == page
        ):
            self.table.focus()

    def preview(self) -> None:
        if not self.selected or self._executing:
            return
        rows = [self.records[i] for i in sorted(self.selected)]
        generation = self._generation
        amount = sum(row.size for row in rows)
        details = [
            f"共 {len(rows)} 项 · 逻辑大小 {_size(amount)}。清空系统回收站后才可能释放磁盘空间。",
            "",
        ]
        details.extend(f"{_size(row.size):>11}  {_line(row.path)}" for row in rows)

        def decide(choice: str | None) -> None:
            if (
                choice == "execute"
                and generation == self._generation
                and not self._executing
            ):
                self._executing = self.disabled = True
                self.run_worker(self._recycle(rows), group="recycle")

        self.app.push_screen(Decision("预览回收", details, "确认移入回收站"), decide)

    async def _recycle(self, rows: Sequence[ReviewRow]) -> None:
        self._status("正在复查并移入回收站…")
        try:
            result = await asyncio.to_thread(recycle_rows, rows, self.history)
            message = f"已回收 {len(result.completed)} 项"
            if result.batch:
                message += f" · 批次 {result.batch}"
            if result.issues:
                issue = result.issues[0]
                message += f" · 跳过 {len(result.issues)} 项（{_line(issue.path)}：{_line(issue.message)}）"
        except _ERRORS as error:
            message = f"操作中断 · {error}"
        finally:
            self._executing = self.disabled = False
            self._invalidate()
        self._status(message + " · 可重新扫描")

    def on_unmount(self) -> None:
        self._cancel.set()


def _log_tail(config: Config) -> str:
    path = watch_log_path(config)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "暂无后台监听日志"
    with path.open("rb") as stream:
        offset = max(0, info.st_size - 16384)
        stream.seek(offset)
        lines = stream.read(16384).decode("utf-8", errors="replace").splitlines()
    if offset:
        lines = lines[1:]
    return "\n".join(_line(line) for line in lines[-12:]) or "暂无后台监听日志"


class Overview(VerticalScroll):
    def __init__(self, config: Config, history: History) -> None:
        super().__init__(id="overview-body")
        self.config, self.history = config, history
        self._reading = False
        self._busy = False
        self._running = False

    def compose(self) -> ComposeResult:
        yield Label("守护状态", classes="heading")
        yield Static("正在读取监听状态…", id="watch-state", classes="metric")
        yield Static("今日归档  —", id="today", classes="metric")
        with Horizontal(classes="buttons"):
            yield Button("启动监听", id="start-watch", variant="primary", disabled=True)
            yield Button("停止监听", id="stop-watch", disabled=True)
            yield Button("撤销上一批", id="undo-batch")
        yield Static("", id="operation-status", classes="status")
        yield Label("最近操作", classes="heading")
        yield Static("暂无操作记录", id="recent")
        yield Label("后台监听日志", classes="heading")
        yield Static("暂无后台监听日志", id="log-tail")

    def on_mount(self) -> None:
        self.read_overview()
        self.set_interval(4, self.read_overview)

    def read_overview(self) -> None:
        if not self._reading:
            self._reading = True
            self.run_worker(self._read(), group="overview")

    async def _read(self) -> None:
        try:
            status = await asyncio.to_thread(watch_status, self.config)
            self._running = status.running
            mode = {False: "预览", True: "执行", None: "模式未知"}[status.execute]
            info = (
                f"监听中 · {mode} · PID {status.pid}"
                if status.running
                else "监听已停止"
            )
            self.query_one("#watch-state", Static).update(Text(info, style="bold"))
            self._buttons()
            today, entries = await asyncio.to_thread(self.history.overview)
            self.query_one("#today", Static).update(f"今日归档  {today:,} 个文件")
            states = {
                "done": "完成",
                "pending": "待核实",
                "failed": "失败",
                "undone": "已撤销",
                "undoing": "回滚中",
            }
            log = []
            for entry in entries:
                kind = "归档" if entry.kind == "move" else "回收"
                item = f"{entry.local_time}  {kind} / {states.get(entry.state, entry.state)}  {_line(entry.source)}"
                if entry.destination:
                    item += f" → {_line(entry.destination)}"
                log.append(item)
            self.query_one("#recent", Static).update(
                Text("\n".join(log) or "暂无操作记录")
            )
            tail = await asyncio.to_thread(_log_tail, self.config)
            self.query_one("#log-tail", Static).update(Text(tail))
        except _ERRORS as error:
            self._message(f"读取状态失败 · {_line(error)}")
        finally:
            self._reading = False

    def _message(self, text: str) -> None:
        self.query_one("#operation-status", Static).update(Text(text))

    def _buttons(self) -> None:
        self.query_one("#start-watch", Button).disabled = self._busy or self._running
        self.query_one("#stop-watch", Button).disabled = self._busy or not self._running
        self.query_one("#undo-batch", Button).disabled = self._busy

    def _launch(self, operation: Callable[[], str]) -> None:
        if self._busy:
            return
        self._busy = True
        self._buttons()
        self._message("正在处理…")
        self.run_worker(self._operate(operation), group="control")

    async def _operate(self, operation: Callable[[], str]) -> None:
        try:
            self._message(await asyncio.to_thread(operation))
        except _ERRORS as error:
            self._message(f"操作失败 · {_line(error)}")
        finally:
            self._busy = False
            self._buttons()
            self.read_overview()

    @on(Button.Pressed, "#start-watch")
    def start_clicked(self) -> None:
        details = [
            "预览监听仅记录拟执行的操作。执行监听会归档稳定文件，并将过期安装包移入回收站。",
            "",
            *(_line(path) for path in self.config.watch_dirs),
        ]

        def decide(choice: str | None) -> None:
            if choice in ("preview", "execute"):
                self._launch(
                    lambda: (
                        f"监听已启动 · PID {start_background(self.config, execute=choice == 'execute')}"
                    )
                )

        self.app.push_screen(
            Decision("启动后台监听", details, "执行监听", preview_label="预览监听"),
            decide,
        )

    @on(Button.Pressed, "#stop-watch")
    def stop_clicked(self) -> None:
        self._launch(
            lambda: "监听已停止" if stop_watch(self.config) else "监听当前未运行"
        )

    @on(Button.Pressed, "#undo-batch")
    def undo_clicked(self) -> None:
        if not self._busy:
            self._busy = True
            self._buttons()
            self.run_worker(self._preview_undo(), group="control")

    async def _preview_undo(self) -> None:
        try:
            rows = await asyncio.to_thread(self.history.undo)
        except _ERRORS as error:
            self._message(f"读取撤销预览失败 · {_line(error)}")
            return
        finally:
            self._busy = False
            self._buttons()
        actionable = frozenset(row.action_id for row in rows if row.status == "preview")
        if not actionable:
            note = f" · {rows[0].message}" if rows else ""
            self._message("没有可恢复的归档文件" + note)
            return
        batch = rows[0].batch
        details = [f"批次 {batch} · 可恢复 {len(actionable)} 项"]
        details.append("恢复前会暂停运行中的监听，恢复后可手动启动。")
        details.extend(
            f"{row.message}  {_line(row.source)} → {_line(row.destination or '系统回收站')}"
            for row in rows
        )

        def restore() -> str:
            running = watch_status(self.config).running
            if running:
                stop_watch(self.config)
            with idle_watch(self.config):
                restored = self.history.undo(batch, execute=True, only_ids=actionable)
            count = sum(row.status == "restored" for row in restored)
            skipped = [row for row in restored if row.status == "skipped"]
            message = f"已恢复 {count} 项 · 批次 {batch}"
            if running:
                message += " · 监听已暂停"
            if skipped:
                message += f" · 跳过 {len(skipped)} 项（{_line(skipped[0].source)}：{_line(skipped[0].message)}）"
            return message

        def decide(choice: str | None) -> None:
            if choice == "execute":
                self._launch(restore)

        self.app.push_screen(
            Decision("预览撤销上一批", details, "确认恢复归档"), decide
        )


class KeeperApp(App[None]):
    TITLE = "neat-keeper"
    SUB_TITLE = "F1–F5 切换页面"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "quit", "退出"),
        *(
            Binding(f"f{i}", f"page('{page}')", show=False)
            for i, page in enumerate(("overview", "large", "dedup", "deep", "rules"), 1)
        ),
    ]
    CSS = """
    Screen { background: #102129; color: #e0ecee; }
    Header { background: #123c42; }
    Footer { background: #19353e; }
    TabbedContent, ContentSwitcher, TabPane, ReviewPane { height: 1fr; }
    TabPane { padding: 0 1; }
    .heading { color: #70d8ce; text-style: bold; margin-top: 1; }
    .metric { color: #d7f5ed; }
    .path-bar, .filter-bar, .buttons { height: auto; }
    .path-bar Label { height: 3; content-align: left middle; margin-right: 1; }
    .path-bar Input, .filter-bar Input { width: 1fr; }
    .filter-bar Select { width: 42%; }
    Button { min-width: 8; margin-right: 1; }
    ReviewTable { height: 1fr; min-height: 3; }
    .status { color: #aabfc8; max-height: 3; }
    .total { color: #75e1d2; text-style: bold; }
    #rules-body, #overview-body { padding: 0 1 1 1; height: 1fr; }
    Decision { align: center middle; background: $background 70%; }
    #decision { width: 90%; max-width: 105; height: 80%; background: #172e38;
                border: round #70d8ce; padding: 0 2 1 2; }
    #decision-details { height: 1fr; margin: 1 0; }
    """

    def __init__(self, config: Config) -> None:
        super().__init__()
        self.config = config
        self.policy = Safety(config)
        self.history = History(config.state_dir / "history.sqlite", self.policy)

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with TabbedContent():
            with TabPane("总览 & 守护状态", id="overview"):
                yield Overview(self.config, self.history)
            with TabPane("大文件雷达", id="large"):
                yield ReviewPane("large", self.config, self.history, self.policy)
            with TabPane("重复文件清理", id="dedup"):
                yield ReviewPane("dedup", self.config, self.history, self.policy)
            with TabPane("深度清理（Dev & System）", id="deep"):
                yield ReviewPane("dev-system", self.config, self.history, self.policy)
            with TabPane("规则配置", id="rules"), VerticalScroll(id="rules-body"):
                yield Label("配置文件", classes="heading")
                yield Static(Text(_line(self.config.config_path)))
                yield Button("打开配置文件", id="open-config", variant="primary")
                yield Label("监听目录", classes="heading")
                yield Static(
                    Text("\n".join(map(_line, self.config.watch_dirs)) or "无")
                )
                yield Label("清理白名单（跳过的路径与名称）", classes="heading")
                yield Static(
                    Text(
                        "\n".join(
                            map(
                                _line,
                                (*self.config.ignore_paths, *self.config.ignore_names),
                            )
                        )
                        or "无"
                    )
                )
                yield Label("归档规则", classes="heading")
                yield Static(
                    Text(
                        "\n".join(
                            f"{_line(name)}  {' '.join(suffixes)}"
                            for name, suffixes in self.config.categories.items()
                        )
                        or "无"
                    )
                )
                yield Static(Text(f"过期天数  {self.config.expiry_days} 天"))
                yield Static(
                    "修改后重新启动面板和监听进程，即可加载新规则。", classes="status"
                )
        yield Footer()

    @on(Button.Pressed, "#open-config")
    def open_config(self) -> None:
        path = self.config.config_path
        try:
            if not valid_state_path(path) or not path.is_file():
                raise ValueError("找不到可安全打开的配置文件")
            open_path(path)
        except _ERRORS as error:
            self.notify(_line(error), severity="error")

    def action_page(self, page: str) -> None:
        if not isinstance(self.screen, ModalScreen):
            content = self.query_one(TabbedContent)
            content.query_one(Tabs).focus()
            content.active = page


def run_ui(config: Config) -> None:
    KeeperApp(config).run()

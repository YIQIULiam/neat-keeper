"""Typer entry points. All changes to managed files go through History."""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.filesize import decimal
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table
from rich.text import Text

from .config import Config, load_config
from .history import History
from .onboarding import initialize
from .safety import Safety
from .scan import (
    Issue,
    cache_still_safe,
    duplicate_still_safe,
    find_caches,
    find_duplicates,
    find_large,
)
from .service import idle_watch, serve, start_background, stop_watch

for _stream in (sys.stdout, sys.stderr):
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass

app = typer.Typer(
    name="neat-keeper", help="预览、整理和清理本地文件。", add_completion=False
)
console = Console(highlight=False)
Execute = Annotated[bool, typer.Option("--execute", help="执行已列出的操作。")]
DryRun = Annotated[bool, typer.Option("--dry-run", help="仅预览（默认）。")]
Directory = Annotated[Path, typer.Argument(metavar="DIR", help="本地扫描目录。")]


@dataclass(frozen=True)
class Session:
    config: Config
    safety: Safety
    history: History


@contextmanager
def _errors() -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        console.print(f"错误 · {exc}", style="red", markup=False)
        raise typer.Exit(1) from exc


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    config: Annotated[
        Path | None, typer.Option("--config", help="指定 YAML 配置文件。")
    ] = None,
) -> None:
    path = (config or Path.home() / ".neat-keeper/config.yaml").expanduser().absolute()
    with _errors():
        guided = ctx.invoked_subcommand == "init" or (
            ctx.invoked_subcommand in (None, "ui") and _interactive()
        )
        settings = initialize(path, console) if guided else load_config(path)
        policy = Safety(settings)
        ctx.obj = Session(
            settings, policy, History(settings.state_dir / "history.sqlite", policy)
        )
    if ctx.invoked_subcommand is None:
        if _interactive():
            ui(ctx)
        else:
            console.print(f"配置文件 · {settings.config_path}", markup=False)
            typer.echo(ctx.get_help())


def _interactive() -> bool:
    return bool(sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty())


@app.command("init")
def init_command(ctx: typer.Context) -> None:
    """检测桌面、下载及聊天接收目录，确认后建立配置；已有配置直接复用。"""
    console.print(f"配置已就绪 · {_session(ctx).config.config_path}", markup=False)


@app.command()
def ui(ctx: typer.Context) -> None:
    """打开交互式终端面板。"""
    if not _interactive():
        raise typer.BadParameter("请在交互式终端中打开控制面板。")
    from .tui import run_ui

    with _errors():
        run_ui(_session(ctx).config)


@app.command()
def gui(ctx: typer.Context) -> None:
    """打开支持浅色和深色外观的桌面窗口。"""
    from .gui import run_gui

    with _errors():
        run_gui(_session(ctx).config)


@app.command()
def tray(ctx: typer.Context, execute: Execute = False, dry_run: DryRun = False) -> None:
    """启动系统托盘，默认预览监听。"""
    from .tray import run_tray

    _mode(execute, dry_run)
    with _errors():
        run_tray(_session(ctx).config, execute=execute)


@app.command()
def autostart(
    ctx: typer.Context,
    enable: Annotated[bool, typer.Option("--enable")] = False,
    disable: Annotated[bool, typer.Option("--disable")] = False,
    status: Annotated[bool, typer.Option("--status")] = False,
    execute: Execute = False,
) -> None:
    """管理当前用户下次登录时的托盘启动项。默认查询。"""
    from . import autostart as login

    if sum((enable, disable, status)) > 1 or (execute and not enable):
        raise typer.BadParameter("请选择一种操作。仅 --enable 可指定监听 --execute。")
    cfg = _session(ctx).config
    with _errors():
        if enable:
            login.enable(cfg, execute=execute)
            console.print(
                "已启用登录启动，监听模式为" + ("执行。" if execute else "预览。")
            )
        elif disable:
            console.print(
                "已关闭登录启动。" if login.disable(cfg) else "未设置登录启动。"
            )
        else:
            console.print(
                "已启用登录启动。" if login.is_enabled(cfg) else "未设置登录启动。"
            )


@app.command()
def organize(
    ctx: typer.Context, execute: Execute = False, dry_run: DryRun = False
) -> None:
    """对监听目录进行一次稳定性检查和文件归档。"""
    from .watch import organize_once

    _mode(execute, dry_run)
    cfg = _session(ctx).config
    with _errors(), idle_watch(cfg):
        organize_once(
            cfg,
            execute=execute,
            report=lambda msg: console.print(msg, markup=False, soft_wrap=True),
        )


def _session(ctx: typer.Context) -> Session:
    session: Session = ctx.obj
    return session


def _mode(execute: bool, dry_run: bool) -> None:
    if execute and dry_run:
        raise typer.BadParameter("--dry-run 和 --execute 只能选择一个。")


def _root(path: Path, safety: Safety) -> Path:
    expanded = path.expanduser()
    if ".." in expanded.parts:
        raise typer.BadParameter("请使用不含 .. 的目录路径。")
    directory = expanded.absolute()
    if not safety.allowed(directory):
        raise typer.BadParameter(f"目录受保护、已忽略或含链接 · {directory}")
    if not directory.is_dir():
        raise typer.BadParameter(f"找不到目录 · {directory}")
    console.print(f"扫描目录 · {directory}", markup=False, soft_wrap=True)
    return directory


@contextmanager
def _scan_progress() -> Iterator[Callable[[Path], None]]:
    with Progress(
        SpinnerColumn(),
        TextColumn("正在扫描"),
        BarColumn(),
        TextColumn("{task.completed:.0f} 项"),
        TimeElapsedColumn(),
        console=console,
        transient=True,
        disable=not console.is_terminal,
    ) as display:
        task = display.add_task("scan", total=None)

        def advance(_: Path) -> None:
            display.advance(task)

        yield advance


def _issues(issues: list[Issue]) -> None:
    if issues:
        console.print(f"有 {len(issues)} 项未能完整扫描", style="yellow")
        for issue in issues[:20]:
            console.print(f"  {issue.path} · {issue.message}", markup=False)
        if len(issues) > 20:
            console.print(f"另有 {len(issues) - 20} 项。")


def _date(nanoseconds: int) -> str:
    try:
        return datetime.fromtimestamp(nanoseconds / 1e9).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return f"{nanoseconds} ns (Unix)"


def _show(table: Table) -> None:
    # Every character of a long filename must remain visible before confirmation.
    for column in table.columns:
        column.overflow = "fold"
    console.print(table)


@dataclass(frozen=True)
class TrashItem:
    path: Path
    size: int
    validate: Callable[[], bool]


def _recycle(
    session: Session, label: str, items: list[TrashItem], execute: bool
) -> None:
    size = decimal(sum(item.size for item in items))
    console.print(
        f"候选 {len(items)} 项 · 逻辑大小 {size}。实际释放量取决于文件系统和回收站清空时间。"
    )
    if not items:
        return
    if not execute:
        console.print("预览完成。添加 --execute 可确认执行。", style="cyan")
        return
    if not typer.confirm(f"将以上 {len(items)} 项移入系统回收站？", default=False):
        console.print("已取消。")
        return
    failures = 0
    with _errors():
        batch = session.history.new_batch(label)
        console.print(f"批次 {batch}", style="cyan")
        for item in items:
            try:
                session.history.trash(batch, item.path, validate=item.validate)
            except (OSError, ValueError, sqlite3.Error) as exc:
                console.print(f"跳过 {item.path} · {exc}", style="yellow", markup=False)
                failures += 1
            else:
                console.print(f"已回收 {item.path}", style="green", markup=False)
    if failures:
        raise typer.Exit(1)


@app.command("clean-dev")
def clean_dev(
    ctx: typer.Context,
    directory: Directory,
    execute: Execute = False,
    dry_run: DryRun = False,
    days: Annotated[
        int | None,
        typer.Option("--days", min=0, max=365000, help="本次覆盖配置中的过期天数。"),
    ] = None,
) -> None:
    """查找整棵子树均已过期的开发缓存。"""
    _mode(execute, dry_run)
    session = _session(ctx)
    root = _root(directory, session.safety)
    age = session.config.expiry_days if days is None else days
    cutoff = time.time() - age * 86400
    with _scan_progress() as progress:
        caches, issues = find_caches(
            root, session.config.cache_names, cutoff, session.safety, progress=progress
        )
    _issues(issues)
    table = Table("缓存目录", "大小", "子树最后修改时间", title=f"超过 {age} 天的缓存")
    items: list[TrashItem] = []
    for cache in caches:
        table.add_row(
            Text(str(cache.path.relative_to(root))),
            decimal(cache.size),
            _date(cache.newest_mtime_ns),
        )
        items.append(
            TrashItem(
                cache.path,
                cache.size,
                partial(cache_still_safe, cache, cutoff, session.safety),
            )
        )
    _show(table)
    _recycle(session, "clean-dev", items, execute)


@app.command()
def dedup(
    ctx: typer.Context,
    directory: Directory,
    execute: Execute = False,
    dry_run: DryRun = False,
) -> None:
    """按内容分组，保留每组修改时间最新的一份。"""
    _mode(execute, dry_run)
    session = _session(ctx)
    root = _root(directory, session.safety)
    with _scan_progress() as progress:
        groups, issues = find_duplicates(root, session.safety, progress=progress)
    _issues(issues)
    table = Table("组", "操作", "文件", "大小", "修改时间", title="重复文件")
    items: list[TrashItem] = []
    for number, group in enumerate(groups, start=1):
        for record in (group.keeper, *group.copies):
            keep = record == group.keeper
            table.add_row(
                str(number),
                Text("保留" if keep else "回收", style="green" if keep else "yellow"),
                Text(str(record.path.relative_to(root))),
                decimal(record.size),
                _date(record.mtime_ns),
            )
            if not keep:
                items.append(
                    TrashItem(
                        record.path,
                        record.size,
                        partial(duplicate_still_safe, group, record, session.safety),
                    )
                )
    _show(table)
    _recycle(session, "dedup", items, execute)


@app.command()
def large(ctx: typer.Context, directory: Directory) -> None:
    """列出最大的 30 个文件及所有空子目录。"""
    session = _session(ctx)
    root = _root(directory, session.safety)
    with _scan_progress() as progress:
        files, empty, issues = find_large(root, session.safety, progress=progress)
    _issues(issues)
    table = Table("排名", "文件", "大小", title="最大的 30 个文件")
    for rank, record in enumerate(files, start=1):
        table.add_row(
            str(rank), Text(str(record.path.relative_to(root))), decimal(record.size)
        )
    _show(table)
    directories = Table("空目录", title=f"{len(empty)} 个空子目录")
    for path in empty:
        directories.add_row(Text(str(path.relative_to(root))))
    _show(directories)


@app.command()
def watch(
    ctx: typer.Context,
    execute: Execute = False,
    dry_run: DryRun = False,
    background: Annotated[
        bool, typer.Option("--background", help="后台运行，写入 watch.log。")
    ] = False,
    stop: Annotated[
        bool, typer.Option("--stop", help="请求当前监听进程正常退出。")
    ] = False,
) -> None:
    """等待文件写入稳定后归档，定期回收过期安装包。"""
    _mode(execute, dry_run)
    if stop and (background or execute or dry_run):
        raise typer.BadParameter("--stop 应单独使用。")
    session = _session(ctx)
    with _errors():
        if stop:
            stopped = stop_watch(session.config)
            console.print("监听已停止。" if stopped else "当前没有运行中的监听进程。")
        elif background:
            pid = start_background(session.config, execute=execute)
            log = session.config.state_dir / "watch.log"
            console.print(
                f"后台{'执行' if execute else '预览'}监听已就绪 · PID {pid} · {log}",
                markup=False,
            )
        else:

            def report(message: str) -> None:
                console.print(message, markup=False, soft_wrap=True)

            serve(
                session.config,
                session.safety,
                session.history if execute else None,
                execute=execute,
                report=report,
                token=os.environ.get("NEAT_KEEPER_WATCH_TOKEN"),
            )


@app.command()
def undo(
    ctx: typer.Context,
    execute: Execute = False,
    dry_run: DryRun = False,
    batch: Annotated[
        str | None, typer.Option("--batch", help="批次 ID，默认最近的归档批次。")
    ] = None,
) -> None:
    """按批次还原归档路径。回收条目可在系统回收站恢复。"""
    _mode(execute, dry_run)
    with _errors():
        rows = _session(ctx).history.undo(batch, execute=execute)
    if not rows:
        console.print("没有可撤销的归档记录。")
        return
    table = Table(
        "文件",
        "恢复位置",
        "状态",
        title=f"{'执行' if execute else '预览'}批次 {rows[0].batch}",
    )
    for row in rows:
        table.add_row(
            Text(str(row.source)),
            Text(str(row.destination)) if row.destination else "系统回收站",
            Text(
                row.message,
                style="yellow" if row.status in {"trash", "skipped"} else "green",
            ),
        )
    _show(table)
    if execute and any(row.status == "skipped" for row in rows):
        raise typer.Exit(1)

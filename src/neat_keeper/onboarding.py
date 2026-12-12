"""Interactive first-run setup before any configuration is created."""

from pathlib import Path

import typer
import yaml
from rich.console import Console

from .config import Config, default_yaml, load_config
from .locations import known_folder, messenger_folders
from .safety import valid_state_path


def initialize(path: Path, console: Console) -> Config:
    if not valid_state_path(path):
        raise ValueError("配置文件必须位于受保护目录以外的普通本地路径。")
    if path.exists():
        return load_config(path)
    watches = [known_folder("Desktop"), known_folder("Downloads")]
    for directory in watches:
        available = valid_state_path(directory) and directory.is_dir()
        console.print(
            f"监听目录 · {directory}（{'已找到' if available else '暂不可用'}）",
            markup=False,
        )
    folders = messenger_folders(known_folder("Documents"))
    for directory in folders:
        console.print(f"接收目录 · {directory}", markup=False)
    data = yaml.safe_load(default_yaml())
    if folders and typer.confirm(
        "将这些微信 / QQ 接收目录加入过期大文件扫描？", default=False
    ):
        data["system_clean"]["messenger_dirs"] = [str(p) for p in folders]
    console.print(f"配置文件 · {path}", markup=False)
    if not typer.confirm("使用上述配置开始？", default=True):
        raise typer.Abort()
    template = yaml.safe_dump(data, allow_unicode=True, sort_keys=False).encode("utf-8")
    return load_config(path, initial=template)

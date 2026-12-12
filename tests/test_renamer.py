from __future__ import annotations

import os
import threading
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import httpx
import pytest
from pypdf import PdfWriter

from neat_keeper.config import SmartRename, load_config
from neat_keeper.history import History
from neat_keeper.renamer import RenamePlanner
from neat_keeper.safety import Safety
from neat_keeper.watch import organize_once


def named(path: Path, settings: SmartRename | None = None) -> str | None:
    return RenamePlanner(settings or SmartRename()).suggest(
        path, path.suffix, "initial", network=False, valid=lambda: True
    )


def test_screenshot_and_copy_names(tmp_path: Path) -> None:
    shot = tmp_path / "屏幕截图 2024-09-18.png"
    shot.touch()
    assert named(shot) == "2024-09-18_屏幕截图.png"
    assert named(shot, SmartRename(enabled=False)) == shot.name
    doc = tmp_path / "作业 (1).txt"
    doc.touch()
    assert named(doc) == f"{date.today()}_作业.txt"
    ordinary = tmp_path / "产品文档.txt"
    ordinary.touch()
    assert named(ordinary) == ordinary.name


def test_pdf_metadata_and_damaged_pdf(tmp_path: Path) -> None:
    pdf = tmp_path / "download (1).pdf"
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    writer.add_metadata({"/Title": "采购合同", "/CreationDate": "D:20240509140500Z"})
    writer.write(pdf)
    assert named(pdf) == "2024-05-09_采购合同.pdf"
    pdf.write_bytes(b"%PDF-damaged")
    assert named(pdf) == f"{date.today()}_文档.pdf"


def test_ai_preview_never_sends_and_name_is_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = tmp_path / "download.txt"
    text.write_text("字" * 750, encoding="utf-8")
    sent = threading.Event()
    calls: list[dict[str, Any]] = []

    def respond(url: str, **kwargs: Any) -> httpx.Response:
        calls.append(kwargs)
        assert url == "https://mock.invalid/v1/chat/completions"
        sent.set()
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "../../outside"}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", respond)
    monkeypatch.setenv("OPENAI_API_KEY", "mock-only")
    settings = SmartRename(base_url="https://mock.invalid/v1", model="test")
    assert named(text, settings) == f"{date.today()}_文档.txt" and not calls
    planner = RenamePlanner(settings)
    assert planner.suggest(text, ".txt", 1, network=True, valid=lambda: True) is None
    assert sent.wait(2)
    result = poll(planner, text)
    assert result == f"{date.today()}_文档.txt"
    assert calls[0]["json"]["messages"][-1]["content"] == "字" * 500
    assert calls[0]["headers"]["Authorization"] == "Bearer mock-only"
    assert not calls[0]["follow_redirects"]


def poll(planner: RenamePlanner, path: Path) -> str:
    import time

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        suggestion = planner.suggest(
            path, path.suffix, 1, network=True, valid=lambda: True
        )
        if suggestion:
            return suggestion
        time.sleep(0.005)
    pytest.fail("Naming request did not finish")


def test_ai_timeout_does_not_block_other_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tmp_path / "document.txt"
    first.write_text("set of meeting notes", encoding="utf-8")
    second = tmp_path / "keep-original.md"
    second.touch()
    began, release = threading.Event(), threading.Event()

    def stall(*args: object, **kwargs: object) -> httpx.Response:
        began.set()
        release.wait(3)
        raise httpx.ReadTimeout("offline")

    monkeypatch.setattr(httpx, "post", stall)
    clock = [0.0]
    planner = RenamePlanner(
        SmartRename(True, "https://mock.invalid/v1", "fake", "model", 0.2),
        clock=lambda: clock[0],
    )
    try:
        assert (
            planner.suggest(first, ".txt", 1, network=True, valid=lambda: True) is None
        )
        assert began.wait(2)
        assert (
            planner.suggest(second, ".md", 2, network=True, valid=lambda: True)
            == second.name
        )
        clock[0] = 1
        assert poll(planner, first) == f"{date.today()}_文档.txt"
    finally:
        release.set()


def test_docx_ai_uses_document_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = tmp_path / "file.docx"
    with ZipFile(doc, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="urn:test"><w:t>summary of meeting</w:t></w:document>',
        )

    def reply(url: str, **kwargs: Any) -> httpx.Response:
        assert kwargs["json"]["messages"][-1]["content"] == "summary of meeting"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "会议纪要"}}]},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx, "post", reply)
    planner = RenamePlanner(SmartRename(True, "https://mock.invalid", "key", "m"))
    assert planner.suggest(doc, ".docx", 1, network=True, valid=lambda: True) is None
    assert poll(planner, doc) == f"{date.today()}_会议纪要.docx"


def test_archive_rename_collision_batch_undo_and_archive_only(tmp_path: Path) -> None:
    incoming = tmp_path / "Downloads"
    images = incoming / "Images"
    images.mkdir(parents=True)
    source = incoming / "Screenshot 2023-01-02.png"
    source.write_bytes(b"new")
    existing = images / "2023-01-02_Screenshot.png"
    existing.write_bytes(b"keep")
    old_zip = incoming / "archive.zip"
    old_zip.touch()
    old = datetime(2001, 2, 3).timestamp()
    os.utime(old_zip, (old, old))
    config = replace(
        load_config(state_dir=tmp_path / "app"),
        watch_dirs=(incoming,),
        stable_seconds=0.01,
    )
    organize_once(config, execute=False, report=lambda _: None)
    assert source.exists() and old_zip.exists()
    assert not (config.state_dir / "history.sqlite").exists()
    organize_once(config, execute=True, report=lambda _: None)
    assert (images / "2023-01-02_Screenshot (1).png").read_bytes() == b"new"
    assert (
        existing.read_bytes() == b"keep"
        and (incoming / "Archives/archive.zip").exists()
    )
    history = History(config.state_dir / "history.sqlite", Safety(config))
    assert {item.status for item in history.undo(execute=True)} == {"restored"}
    assert source.exists() and old_zip.exists()

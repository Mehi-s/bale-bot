from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

from bale_bot.delivery import Delivery


class RecordingAPI:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []

    async def send_document(
        self,
        chat_id: int,
        document: bytes,
        filename: str,
        caption: str | None = None,
        reply_markup: Any = None,
        content_type: str = "application/octet-stream",
    ) -> dict[str, Any]:
        self.documents.append(
            {
                "chat_id": chat_id,
                "document": document,
                "filename": filename,
                "caption": caption,
                "reply_markup": reply_markup,
                "content_type": content_type,
            }
        )
        return {"message_id": 1}


def test_make_zip_wraps_file_in_top_level_folder(tmp_path: Path) -> None:
    source = tmp_path / "report.pdf"
    source.write_bytes(b"pdf-data")
    dest = tmp_path / "report.pdf.zip"
    Delivery._make_zip(source, dest, "report.pdf")
    with zipfile.ZipFile(dest) as archive:
        assert archive.namelist() == ["report/report.pdf"]
        assert archive.read("report/report.pdf") == b"pdf-data"


def test_make_zip_keeps_multi_dot_name_in_folder(tmp_path: Path) -> None:
    source = tmp_path / "backup.tar.gz"
    source.write_bytes(b"gz-data")
    dest = tmp_path / "backup.zip"
    Delivery._make_zip(source, dest, "folder/backup.tar.gz")
    with zipfile.ZipFile(dest) as archive:
        assert archive.namelist() == ["backup.tar/backup.tar.gz"]


async def test_send_file_smart_oversized_zip_contains_folder(tmp_path: Path, make_config) -> None:
    config = make_config(upload_limit=1_000, photo_limit=1_000)
    api = RecordingAPI()
    delivery = Delivery(api, config)  # type: ignore[arg-type]
    source = tmp_path / "notes.txt"
    source.write_bytes(b"\0" * 5_000)
    await delivery.send_file_smart(10, source, "notes.txt", kind="document", caption="file")
    assert len(api.documents) == 1
    sent = api.documents[0]
    assert sent["filename"] == "notes_txt.zip"
    assert sent["content_type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(sent["document"])) as archive:
        assert archive.namelist() == ["notes/notes.txt"]
        assert archive.read("notes/notes.txt") == b"\0" * 5_000
    assert not source.with_name(source.name + ".zip").exists()

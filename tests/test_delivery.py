from __future__ import annotations

import io
import random
import zipfile
from pathlib import Path
from typing import Any

from bale_bot.api import sanitize_upload_name
from bale_bot.delivery import Delivery


class RecordingAPI:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []
        self.videos: list[dict[str, Any]] = []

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

    async def send_video(
        self,
        chat_id: int,
        video: bytes,
        filename: str,
        caption: str | None = None,
        reply_markup: Any = None,
        content_type: str = "video/mp4",
    ) -> dict[str, Any]:
        self.videos.append(
            {
                "chat_id": chat_id,
                "video": video,
                "filename": filename,
                "caption": caption,
                "reply_markup": reply_markup,
                "content_type": content_type,
            }
        )
        return {"message_id": 2}


def test_sanitize_upload_name_preserves_split_archive_suffix() -> None:
    assert sanitize_upload_name("Arman-VPN-Android-arm64-v8a.zip.001") == "Arman-VPN-Android-arm64-v8a.zip.001"
    assert sanitize_upload_name("Arman-VPN-Android-arm64-v8a.apk.zip.001") == "Arman-VPN-Android-arm64-v8a_apk.zip.001"
    assert sanitize_upload_name("video.mp4") == "video.mp4"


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
    assert sent["filename"] == "notes.zip"
    assert sent["content_type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(sent["document"])) as archive:
        assert archive.namelist() == ["notes/notes.txt"]
        assert archive.read("notes/notes.txt") == b"\0" * 5_000
    assert "قالب ZIP" in sent["caption"]
    assert not source.with_name(source.name + ".zip").exists()


async def test_send_file_smart_splits_apk_with_clean_parts_and_folder(tmp_path: Path, make_config) -> None:
    config = make_config(upload_limit=2_000, photo_limit=2_000)
    api = RecordingAPI()
    delivery = Delivery(api, config)  # type: ignore[arg-type]
    name = "Arman-VPN-Android-arm64-v8a.apk"
    source = tmp_path / name
    payload = random.Random(42).randbytes(5_000)
    source.write_bytes(payload)
    await delivery.send_file_smart(10, source, name, kind="document", caption="file")
    assert [doc["filename"] for doc in api.documents] == [
        "Arman-VPN-Android-arm64-v8a.zip.001",
        "Arman-VPN-Android-arm64-v8a.zip.002",
        "Arman-VPN-Android-arm64-v8a.zip.003",
    ]
    for index, doc in enumerate(api.documents, start=1):
        assert f"بخش {index} از 3" in doc["caption"]
        assert doc["content_type"] == "application/octet-stream"
    assert api.documents[0]["reply_markup"] is None
    joined = b"".join(doc["document"] for doc in api.documents)
    with zipfile.ZipFile(io.BytesIO(joined)) as archive:
        assert archive.namelist() == [
            "Arman-VPN-Android-arm64-v8a/Arman-VPN-Android-arm64-v8a.apk"
        ]
        assert archive.read("Arman-VPN-Android-arm64-v8a/Arman-VPN-Android-arm64-v8a.apk") == payload
    assert not source.with_name(name + ".zip").exists()


async def test_send_file_smart_oversized_video_is_zipped_and_split(tmp_path: Path, make_config) -> None:
    config = make_config(upload_limit=2_000, photo_limit=2_000)
    api = RecordingAPI()
    delivery = Delivery(api, config)  # type: ignore[arg-type]
    source = tmp_path / "clip.mp4"
    payload = random.Random(43).randbytes(5_000)
    source.write_bytes(payload)
    await delivery.send_file_smart(10, source, "clip.mp4", kind="video", caption="video")
    assert api.videos == []
    assert [doc["filename"] for doc in api.documents] == [
        "clip.zip.001",
        "clip.zip.002",
        "clip.zip.003",
    ]
    joined = b"".join(doc["document"] for doc in api.documents)
    with zipfile.ZipFile(io.BytesIO(joined)) as archive:
        assert archive.namelist() == ["clip/clip.mp4"]
        assert archive.read("clip/clip.mp4") == payload
    assert "7-Zip" in api.documents[0]["caption"]


async def test_send_file_smart_video_below_limit_sent_directly(tmp_path: Path, make_config) -> None:
    config = make_config(upload_limit=10_000, photo_limit=2_000)
    api = RecordingAPI()
    delivery = Delivery(api, config)  # type: ignore[arg-type]
    source = tmp_path / "small.mp4"
    source.write_bytes(b"video-bytes")
    await delivery.send_file_smart(10, source, "small.mp4", kind="video", caption="video")
    assert api.documents == []
    assert api.videos[0]["filename"] == "small.mp4"


async def test_send_file_smart_gzipped_source_keeps_archive_name_when_splitting(tmp_path: Path, make_config) -> None:
    config = make_config(upload_limit=2_000, photo_limit=2_000)
    api = RecordingAPI()
    delivery = Delivery(api, config)  # type: ignore[arg-type]
    source = tmp_path / "bundle.zip"
    source.write_bytes(random.Random(44).randbytes(5_000))
    await delivery.send_file_smart(10, source, "bundle.zip", kind="document", caption="file")
    assert [doc["filename"] for doc in api.documents] == [
        "bundle.zip.001",
        "bundle.zip.002",
        "bundle.zip.003",
    ]

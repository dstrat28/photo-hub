from pathlib import Path
import sys

import pytest

from photo_hub.samsung import SamsungConfig, SamsungError, SamsungFrame


class FakeArt:
    def __init__(self):
        self.upload_kwargs = None
        self.selected_content_id = None
        self.closed = False

    def get_artmode(self):
        raise AssertionError("delivery should not require Art Mode status")

    def upload(self, image_path, **kwargs):
        self.upload_kwargs = kwargs
        assert Path(image_path).name == "photo.jpg"
        return "MY_F0006"

    def select_image(self, content_id):
        self.selected_content_id = content_id

    def get_current(self):
        return self.selected_content_id

    def close(self):
        self.closed = True


def test_tv_upload_uses_samsung_matte(monkeypatch, tmp_path):
    fake_art = FakeArt()
    frame = SamsungFrame(SamsungConfig(host="192.168.1.50"))
    monkeypatch.setattr(frame, "_art", lambda: fake_art)
    image_path = tmp_path / "photo.jpg"
    image_path.write_bytes(b"jpeg")

    content_id = frame._execute("upload", str(image_path))

    assert content_id == "MY_F0006"
    assert fake_art.upload_kwargs == {
        "file_type": "JPEG",
        "matte": "shadowbox_polar",
        "portrait_matte": "shadowbox_polar",
    }
    assert fake_art.closed is True

def test_real_client_creates_expected_art_connection():
    art = SamsungFrame(SamsungConfig(host="192.0.2.5"))._art()
    try:
        assert art.port == 8001
        expected = "samsungframetv." if sys.version_info >= (3, 10) else "samsungtvws."
        assert type(art).__module__.startswith(expected)
    finally:
        art.close()


def test_cleanup_never_deletes_displayed_art(monkeypatch):
    art = FakeArt()
    art.selected_content_id = "MY_F0006"
    frame = SamsungFrame(SamsungConfig(host="192.0.2.5"))
    monkeypatch.setattr(frame, "_art", lambda: art)
    with pytest.raises(SamsungError, match="still on screen"):
        frame._execute("delete", "MY_F0006")


def test_cleanup_recovers_if_delete_reply_lost(monkeypatch):
    art = FakeArt()
    art.selected_content_id = "MY_F0006"
    art.delete = lambda content_id: False
    art.available = lambda: [{"content_id": "MY_F0006"}]
    frame = SamsungFrame(SamsungConfig(host="192.0.2.5"))
    monkeypatch.setattr(frame, "_art", lambda: art)
    frame._execute("delete", "MY_F0005")

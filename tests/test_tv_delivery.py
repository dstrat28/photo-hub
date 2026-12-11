import sqlite3
from types import SimpleNamespace

from photo_hub.samsung import SamsungError
from photo_hub.service import PhotoHubService
from photo_hub.store import PendingTVJob, Store


class FakeFrame:
    def __init__(self):
        self.uploads = 0
        self.selected = None
        self.selection_fails = False
        self.cleanup_fails = True
        self.deleted = []

    def upload(self, image):
        self.uploads += 1
        return "MY_F0006"

    def select(self, content_id):
        self.selected = content_id
        if self.selection_fails:
            raise SamsungError("lost confirmation")

    def delete(self, content_id):
        if self.cleanup_fails:
            raise SamsungError("TV unavailable")
        self.deleted.append(content_id)


def service_with_pending_photo(tmp_path):
    service = PhotoHubService.__new__(PhotoHubService)
    service.config = SimpleNamespace(tv=SimpleNamespace(enabled=True))
    service.store = Store(tmp_path / "state.db")
    image = tmp_path / "photo.jpg"
    image.write_bytes(b"jpeg")
    service.store.set_current_tv_content_id("MY_F0005")
    service.store.replace_pending_tv(PendingTVJob("1", "sender@example.com", image))
    service.tv = FakeFrame()
    return service, image


def test_cleanup_failure_cannot_reupload_displayed_art(tmp_path):
    service, image = service_with_pending_photo(tmp_path)
    service.process_pending_tv()
    service.process_tv_cleanup()
    assert service.store.get_current_tv_content_id() == "MY_F0006"
    assert service.store.get_pending_tv() is None
    assert service.store.next_tv_cleanup() == "MY_F0005"
    assert not image.exists()

    service.store.conn.close()
    service.store = Store(tmp_path / "state.db")
    service.process_pending_tv()
    service.tv.cleanup_fails = False
    service.process_tv_cleanup()
    assert service.tv.uploads == 1
    assert service.tv.deleted == ["MY_F0005"]
    assert service.store.next_tv_cleanup() is None


def test_selection_retry_after_restart_reuses_upload(tmp_path):
    service, image = service_with_pending_photo(tmp_path)
    service.tv.selection_fails = True
    service.process_pending_tv()
    assert service.store.get_pending_tv().uploaded_content_id == "MY_F0006"
    assert service.store.next_tv_cleanup() is None
    assert image.exists()

    service.store.conn.close()
    service.store = Store(tmp_path / "state.db")
    service.tv.selection_fails = False
    service.process_pending_tv()
    assert service.tv.uploads == 1
    assert service.store.get_current_tv_content_id() == "MY_F0006"


def test_existing_database_migrates_without_losing_pending_job(tmp_path):
    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            create table pending_tv (
                id integer primary key, message_uid text not null,
                sender text not null, image_path text not null,
                updated_at text not null default current_timestamp
            );
            insert into pending_tv(id,message_uid,sender,image_path)
                values (1,'37','sender@example.com','photo.jpg');
        """)
    store = Store(db)
    assert store.get_pending_tv().message_uid == "37"
    assert store.get_pending_tv().uploaded_content_id is None
    store.record_pending_upload("37", "MY_F0042")
    store.complete_pending_tv("37", "MY_F0042")
    assert store.get_current_tv_content_id() == "MY_F0042"


def test_replacing_an_uploaded_pending_photo_queues_only_its_id(tmp_path):
    service, image = service_with_pending_photo(tmp_path)
    service.store.record_pending_upload("1", "MY_F0006")
    service.store.replace_pending_tv(PendingTVJob("2", "sender@example.com", tmp_path / "next.jpg"))
    assert service.store.get_pending_tv().uploaded_content_id is None
    assert service.store.get_current_tv_content_id() == "MY_F0005"
    assert service.store.next_tv_cleanup() == "MY_F0006"

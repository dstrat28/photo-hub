"""Photo Hub service orchestration."""

from __future__ import annotations

import logging
from pathlib import Path
import time
from typing import Optional

from .config import AppConfig
from .authentication import AuthenticationUnavailable
from .images import normalize_jpeg, tv_canvas_jpeg
from .intake import IntakeError, is_image_part, normalize_sender, parse_submission
from .mailbox import GmailMailbox, MailItem
from .samsung import SamsungConfig, SamsungError, SamsungFrame
from .store import PendingTVJob, Store


logger = logging.getLogger(__name__)


class PhotoHubService:
    def __init__(self, config: AppConfig):
        self.config = config
        self.state_dir = config.paths.state_dir
        self.image_dir = self.state_dir / "images"
        self.image_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.store = Store(self.state_dir / "photo-hub.sqlite3")
        self.mail = GmailMailbox(config.gmail)
        self.tv = SamsungFrame(
            SamsungConfig(
                host=config.tv.host,
                client_name=config.tv.client_name,
                timeout_seconds=config.tv.timeout_seconds,
            )
        )

    def run_forever(self) -> None:
        while True:
            self.run_once()
            time.sleep(self.config.poll_interval_seconds)

    def run_once(self) -> None:
        self.process_pending_tv()
        for item in self.mail.unseen(self.store.max_processed_uid()):
            if self.store.has_processed(item.uid):
                continue
            try:
                self.process_mail(item)
            except AuthenticationUnavailable:
                # Never advance the UID cursor beyond a message awaiting authentication.
                break
        self.process_pending_tv()
        self.process_tv_cleanup()

    def process_mail(self, item: MailItem) -> None:
        try:
            if item.rejection:
                raise IntakeError(item.rejection)
            ignore_status = self.ignore_status(item)
            if ignore_status:
                self.store.mark_processed(item.uid, ignore_status)
            else:
                submission = parse_submission(
                    item.raw_message,
                    self.config.allowed_senders,
                    self.config.max_attachment_bytes,
                )
                if submission.destination in {"frame", "both"}:
                    normalized = normalize_jpeg(submission.attachment.data)
                    self.mail.send_photo(
                        self.config.aura.frame_email,
                        "Photo Hub Aura submission",
                        "photo-hub.jpg",
                        normalized,
                    )
                if submission.destination in {"tv", "both"}:
                    tv_path = self.image_dir / "{}-tv.jpg".format(item.uid)
                    tv_path.write_bytes(tv_canvas_jpeg(submission.attachment.data))
                    old_path = self.store.replace_pending_tv(
                        PendingTVJob(item.uid, submission.sender, tv_path)
                    )
                    if old_path and old_path.exists():
                        old_path.unlink()
                self.store.mark_processed(item.uid, "accepted")
        except AuthenticationUnavailable:
            raise
        except IntakeError as exc:
            self.store.mark_processed(item.uid, "rejected", str(exc))
        except Exception as exc:
            self.store.mark_processed(item.uid, "failed", str(exc))
            self.mail.mark_failed(item.uid)
            return
        self.mail.mark_done(item.uid)

    def ignore_status(self, item: MailItem) -> Optional[str]:
        sender = normalize_sender(item.message.get("From", ""))
        if sender == self.config.gmail.email.lower():
            return "ignored_self"
        if sender not in self.config.allowed_senders and not any(
            is_image_part(part) for part in item.message.walk()
        ):
            return "ignored_non_submission"
        return None

    def process_pending_tv(self) -> None:
        if not self.config.tv.enabled:
            return
        pending = self.store.get_pending_tv()
        if pending is None:
            return
        try:
            content_id = pending.uploaded_content_id
            if content_id is None:
                content_id = self.tv.upload(pending.image_path)
                self.store.record_pending_upload(pending.message_uid, content_id)
            self.tv.select(content_id)
            self.store.complete_pending_tv(pending.message_uid, content_id)
            if pending.image_path.exists():
                pending.image_path.unlink()
        except SamsungError as exc:
            logger.warning(
                "TV delivery for message UID %s remains queued: %s", pending.message_uid, exc
            )

    def process_tv_cleanup(self) -> None:
        if not self.config.tv.enabled:
            return
        content_id = self.store.next_tv_cleanup()
        if content_id is None:
            return
        try:
            self.tv.delete(content_id)
        except SamsungError as exc:
            self.store.finish_tv_cleanup(content_id, deleted=False)
            logger.warning("Old TV art cleanup remains queued: %s", exc)
        else:
            self.store.finish_tv_cleanup(content_id, deleted=True)

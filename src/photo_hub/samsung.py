"""Samsung Frame Art delivery over the local Art channel."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import logging
import multiprocessing
from pathlib import Path
import queue
import signal
import sys

from .tv_probe import extract_content_id, interpret_art_mode

logger = logging.getLogger(__name__)


class SamsungError(RuntimeError):
    """Samsung TV operation failed."""


def connect_art(host: str, *, port: int, timeout: int, name: str):
    """Use the maintained Frame fork where supported; retain the Python 3.9 client."""
    try:
        if sys.version_info >= (3, 10):
            from samsungframetv.art import SamsungTVArt
        else:
            from samsungtvws.art import SamsungTVArt
    except ImportError as exc:
        raise SamsungError("The Samsung Frame Art library is not installed.") from exc
    return SamsungTVArt(host=host, port=port, timeout=timeout, name=name)


@dataclass(frozen=True)
class SamsungConfig:
    host: str
    client_name: str = "Frame TV"
    timeout_seconds: int = 30


class SamsungFrame:
    def __init__(self, config: SamsungConfig):
        self.config = config

    def _art(self):
        return connect_art(
            self.config.host, port=8001, timeout=self.config.timeout_seconds,
            name=self.config.client_name,
        )

    @contextmanager
    def _operation_timeout(self):
        def timeout_handler(signum, frame):
            raise TimeoutError("Samsung TV operation timed out.")

        previous = signal.signal(signal.SIGALRM, timeout_handler)
        signal.alarm(self.config.timeout_seconds)
        try:
            yield
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    @contextmanager
    def _session(self):
        art = self._art()
        try:
            with self._operation_timeout():
                yield art
        except SamsungError:
            raise
        except Exception as exc:
            raise SamsungError("Samsung Frame request failed: {}".format(exc)) from exc
        finally:
            try:
                art.close()
            except Exception:
                logger.debug("Closing the Samsung Frame connection failed.", exc_info=True)

    def is_art_mode(self) -> bool:
        with self._session() as art:
            mode = interpret_art_mode(art.get_artmode())
            if mode is None:
                raise SamsungError("Could not interpret Art Mode status.")
            return mode

    def upload(self, image_path: Path) -> str:
        return self._run_worker("upload", str(image_path))

    def select(self, content_id: str) -> None:
        self._run_worker("select", content_id)

    def delete(self, content_id: str) -> None:
        self._run_worker("delete", content_id)

    def _run_worker(self, operation: str, value: str) -> str:
        ctx = multiprocessing.get_context("spawn")
        results = ctx.Queue()
        process = ctx.Process(target=_tv_worker, args=(self.config, operation, value, results))
        process.start()
        try:
            process.join(self.config.timeout_seconds + 5)
            if process.is_alive():
                process.terminate()
                process.join(2)
                if process.is_alive():
                    process.kill()
                    process.join()
                raise SamsungError("Samsung TV operation timed out.")
            try:
                status, payload = results.get_nowait()
            except queue.Empty as exc:
                raise SamsungError("Samsung TV operation did not return a result.") from exc
            if status == "error":
                raise SamsungError(payload)
            return payload
        finally:
            results.close()
            process.close()

    def _execute(self, operation: str, value: str) -> str:
        with self._session() as art:
            if operation == "upload":
                return extract_content_id(art.upload(
                    value, file_type="JPEG", matte="shadowbox_polar",
                    portrait_matte="shadowbox_polar",
                ))
            if operation == "select":
                art.select_image(value)
                if extract_content_id(art.get_current()) != value:
                    raise SamsungError("TV did not confirm selected image as current artwork.")
            elif operation == "delete":
                # Never delete what the TV is currently displaying, even if
                # the user has manually switched back to a formerly queued image.
                if extract_content_id(art.get_current()) == value:
                    raise SamsungError("Old artwork is still on screen; cleanup deferred.")
                try:
                    deleted = art.delete(value)
                except Exception:
                    deleted = False
                if deleted is not True:
                    available = art.available()
                    if not isinstance(available, list) or value in {
                        extract_content_id(item) for item in available
                    }:
                        raise SamsungError("TV did not confirm deletion of previous app image.")
            else:
                raise SamsungError("Unknown Samsung TV operation.")
            return ""


def _tv_worker(config: SamsungConfig, operation: str, value: str, results) -> None:
    try:
        results.put(("ok", SamsungFrame(config)._execute(operation, value)))
    except Exception as exc:
        results.put(("error", str(exc)))

"""One daily stock result on a shared Linux filesystem."""

from contextlib import contextmanager
from datetime import date
import json
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile

from app.config.settings import resolve_runtime_path, settings


class StockAlertState:
    def __init__(self) -> None:
        root = resolve_runtime_path(settings.stock_alert_state_dir)
        for location in (settings.rag_source_dir, settings.document_output_dir, settings.payment_order_output_dir):
            protected = resolve_runtime_path(location)
            if root.is_relative_to(protected) or protected.is_relative_to(root):
                raise ValueError("Stock alerts require a separate directory")
        # A missing mount must never silently become per-worker storage.
        info = root.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
            raise PermissionError("Stock alerts require a private service-owned directory")
        self._root = root
        self._lock = root / "stock-alert.lock"
        self._snapshot = root / "stock-alert.json"

    @contextmanager
    def writer(self):
        import fcntl

        # The lock inode stays fixed when the result is atomically replaced.
        fd = os.open(self._lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+b") as lock:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Invalid stock alert lock")
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield
            # Distinguish a missing previously published snapshot from first use.
            if os.fstat(fd).st_size == 0 and self._snapshot.exists():
                lock.write(b"1")
                lock.flush()
                os.fsync(fd)

    def read(self, day: date) -> dict | None:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(self._snapshot, flags)
        except FileNotFoundError:
            try:
                lock_info = self._lock.lstat()
            except FileNotFoundError:
                self._root.stat()
                return None
            if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_nlink != 1:
                raise ValueError("Invalid stock alert lock")
            if lock_info.st_size == 0:
                return None
            # A concurrent first publication may have finished since our open.
            fd = os.open(self._snapshot, flags)
        with os.fdopen(fd, encoding="utf-8") as source:
            info = os.fstat(fd)
            # A reader may still hold the previous (unlinked) inode during rename.
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                raise ValueError("Invalid stock alert file")
            record = json.load(source)
        if not isinstance(record, dict) or set(record) != {"date", "message"}:
            raise ValueError("Invalid stock alert record")
        if not isinstance(record["date"], str) or not isinstance(record["message"], str):
            raise ValueError("Invalid stock alert fields")
        recorded = date.fromisoformat(record["date"])
        if recorded.isoformat() != record["date"] or recorded > day:
            raise ValueError("Invalid stock alert date")
        if recorded != day:
            return None
        return {"date": recorded, "message": record["message"]}

    def publish(self, day: date, message: str) -> None:
        with NamedTemporaryFile("w", encoding="utf-8", dir=self._root, delete=False) as output:
            temporary = Path(output.name)
            try:
                json.dump({"date": day.isoformat(), "message": message}, output, ensure_ascii=False)
                output.flush()
                os.fsync(output.fileno())
                os.replace(temporary, self._snapshot)
                directory = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                temporary.unlink(missing_ok=True)

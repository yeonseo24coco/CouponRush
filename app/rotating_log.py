"""여러 프로세스(uvicorn worker)가 함께 쓰는 로그 파일을 크기 기준으로 회전한다.

파이썬 기본 RotatingFileHandler는 프로세스 하나가 쓰는 파일에만 안전하다. worker 여러 개가 같은 파일을
동시에 회전하면 이름 바꾸기가 겹쳐서 줄이 사라진다. 그래서 줄을 쓸 때마다 파일 잠금을 잡고,
잠금 안에서 크기를 확인해 회전한 뒤 이어서 쓴다. 잠금 밖에서는 아무도 파일을 열어 두지 않으므로
Windows에서도 이름 바꾸기가 된다.

회전 방식: app.log -> app.log.1 -> app.log.2 ... (backup_count개까지, 가장 오래된 것은 지운다).
파일은 최대 max_bytes까지 차고, 그보다 긴 한 줄이 들어올 때만 그 줄 하나가 한도를 넘을 수 있다.
"""

import logging
import os
import sys
import time
from pathlib import Path

LOCK_TIMEOUT_S = 5.0


class _FileLock:
    """프로세스 사이의 배타적 잠금. 잠금 파일은 평소에 열어 두고, 줄을 쓸 때만 잡는다."""

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None
        self._pid = os.getpid()  # fork된 자식이 부모의 fd를 물려받아 쓰지 않게 한다

    def _open(self) -> int:
        if self._fd is None or self._pid != os.getpid():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
            self._pid = os.getpid()
        return self._fd

    def acquire(self) -> bool:
        fd = self._open()
        if sys.platform == "win32":
            import msvcrt

            deadline = time.monotonic() + LOCK_TIMEOUT_S
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    return True
                except OSError:
                    if time.monotonic() > deadline:
                        return False
                    time.sleep(0.001)
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)
        return True

    def release(self) -> None:
        fd = self._open()
        if sys.platform == "win32":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)


class LockedRotatingFileHandler(logging.Handler):
    def __init__(self, filename: str | os.PathLike, max_bytes: int, backup_count: int, encoding: str = "utf-8"):
        super().__init__()
        self.path = Path(filename)
        self.max_bytes = max(0, int(max_bytes))
        self.backup_count = max(0, int(backup_count))
        self.encoding = encoding
        # 잠금 파일 이름이 'app.log'로 끝나지 않게 점으로 시작하고 .lock으로 끝낸다.
        self._lock = _FileLock(self.path.parent / f".{self.path.name}.lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _backup(self, number: int) -> Path:
        return self.path.with_name(f"{self.path.name}.{number}")

    def _rotate(self) -> None:
        if self.backup_count <= 0:
            self.path.unlink(missing_ok=True)
            return
        self._backup(self.backup_count).unlink(missing_ok=True)
        for number in range(self.backup_count - 1, 0, -1):
            if self._backup(number).exists():
                os.replace(self._backup(number), self._backup(number + 1))
        os.replace(self.path, self._backup(1))

    def _rotate_if_needed(self, incoming: int) -> None:
        if self.max_bytes <= 0:
            return
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return
        if size > 0 and size + incoming > self.max_bytes:
            self._rotate()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            data = (self.format(record) + "\n").encode(self.encoding, "replace")
            locked = self._lock.acquire()
            try:
                if locked:  # 잠금을 못 잡았으면 회전은 건너뛰고 덧붙이기만 한다 (줄을 잃지 않는 쪽을 택함)
                    self._rotate_if_needed(len(data))
                with open(self.path, "ab") as file:
                    file.write(data)
            finally:
                if locked:
                    self._lock.release()
        except Exception:
            self.handleError(record)

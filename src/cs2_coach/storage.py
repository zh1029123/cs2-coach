"""跨进程文件锁与原子文本替换；锁文件不删除，避免锁住不同 inode。"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import tempfile


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def durable_mkdir(path):
    path = Path(path)
    if not path.is_dir():
        durable_mkdir(path.parent)
        path.mkdir(exist_ok=True)
    # A concurrent creator may have made the entry visible just before its fsync.
    if path != path.parent:
        sync_directory(path.parent)


@contextmanager
def file_lock(path, *, blocking=True):
    path = Path(path)
    durable_mkdir(path.parent)
    with path.open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def atomic_text(path, text):
    atomic_bytes(path, text.encode('utf-8'))


def atomic_bytes(path, content):
    path = Path(path)
    durable_mkdir(path.parent)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_json(path, data):
    atomic_text(path, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))


def backup_once(source, target):
    """Publish a complete original without replacing an earlier backup on resume."""
    durable_mkdir(target.parent)
    if target.exists():
        return
    with tempfile.NamedTemporaryFile(dir=target.parent) as stream, source.open("rb") as original:
        shutil.copyfileobj(original, stream)
        stream.flush()
        os.fsync(stream.fileno())
        try:
            os.link(stream.name, target)
        except FileExistsError:
            return
        sync_directory(target.parent)

"""只缓存公开聚合响应；依赖文件发生变化时立即失效，不缓存上传与管理状态。"""
import ctypes
import errno
import os
from pathlib import Path
from struct import Struct
import threading

PATTERNS = ('service/matches/*.json', 'parsed/*/*/*.json', 'reports/**/result.json',
            'blocks/*/*.json', 'reference/*', 'platform/**/*.json',
            'cosmetics/*/*.json', 'avatars/*', 'match_dates.json')


def fingerprint(data, patterns=PATTERNS):
    rows = []
    for pattern in patterns:
        for path in Path(data).glob(pattern):
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            rows.append((str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns))
    return tuple(sorted(rows))


class DataRevision:
    """Consume Linux directory notifications before comparing ETags, including external edits.

    A new watch is installed before inspecting its children. A lost watch or overflowing
    queue invalidates every cached response. A filesystem without watches uses the full
    dependency fingerprint on every lookup.
    """

    # linux/inotify.h, the fixed prefix of each variable-size inotify_event.
    event = Struct("iIII")
    MODIFY = 0x0002
    ATTRIB = 0x0004
    CLOSE_WRITE = 0x0008
    MOVE_FROM = 0x0040
    MOVE_TO = 0x0080
    CREATE = 0x0100
    DELETE = 0x0200
    DELETE_SELF = 0x0400
    MOVE_SELF = 0x0800
    OVERFLOW = 0x4000
    IGNORED = 0x8000
    IS_DIR = 0x40000000
    mask = MODIFY | ATTRIB | CLOSE_WRITE | MOVE_FROM | MOVE_TO | CREATE | DELETE | DELETE_SELF | MOVE_SELF

    def __init__(self, data):
        self.data = Path(data)
        self.lock = threading.Lock()
        self.fd = None
        self.watches = {}
        self.epoch = 0
        self.members_epoch = 0
        self.fallback = False

    @staticmethod
    def relevant_directory(parts):
        if not parts:
            return True
        top = parts[0]
        if top == "service":
            return parts in (("service",), ("service", "matches"))
        if top == "reports":
            # Public aggregates depend on cross reports. Individual reports are served uncached.
            return len(parts) <= 2 or (len(parts) <= 4 and parts[2] == "cross")
        if top == "parsed":
            return len(parts) <= 3
        return top in {"blocks", "reference", "cosmetics", "avatars", "platform"}

    def add_tree(self, path, parts):
        wd = self.lib.inotify_add_watch(self.fd, os.fsencode(path), self.mask)
        if wd < 0:
            error = ctypes.get_errno()
            if error == errno.ENOENT and parts:
                return
            raise OSError(error, "inotify_add_watch")
        self.watches[wd] = parts
        with os.scandir(path) as entries:
            for entry in entries:
                child = (*parts, entry.name)
                if self.relevant_directory(child) and entry.is_dir(follow_symlinks=False):
                    self.add_tree(entry.path, child)

    def start(self):
        self.lib = ctypes.CDLL(None, use_errno=True)
        fd = self.lib.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        self.fd = fd
        self.add_tree(self.data, ())

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
            self.epoch += 1
            self.members_epoch += 1
        self.watches.clear()

    def consume(self):
        while True:
            try:
                events = os.read(self.fd, 65536)
            except BlockingIOError:
                return
            offset = 0
            while offset < len(events):
                wd, mask, _, length = self.event.unpack_from(events, offset)
                offset += self.event.size
                name = os.fsdecode(events[offset:offset + length].rstrip(b"\0"))
                offset += length
                parts = self.watches.get(wd, ())
                child = (*parts, name)
                if mask & (self.OVERFLOW | self.DELETE_SELF | self.MOVE_SELF | self.IGNORED):
                    self.epoch += 1
                    self.members_epoch += 1
                    self.close()
                    self.start()
                    break
                if mask & self.IS_DIR:
                    if not self.relevant_directory(child):
                        continue
                    if mask & (self.CREATE | self.MOVE_TO):
                        self.add_tree(self.data.joinpath(*child), child)
                elif (not parts and name != "match_dates.json") or parts == ("service",):
                    continue
                elif parts[0:1] == ("reports",) and name != "result.json":
                    continue
                self.epoch += 1
                if child[0] in ("service", "reference"):
                    self.members_epoch += 1

    def signature(self, *, members_only=False):
        with self.lock:
            if not self.fallback:
                try:
                    if self.fd is None:
                        self.start()
                    self.consume()
                    return self.members_epoch if members_only else self.epoch
                except (AttributeError, OSError):
                    self.close()
                    self.fallback = True
            patterns = ('service/matches/*.json', 'reference/*') if members_only else PATTERNS
            return fingerprint(self.data, patterns)

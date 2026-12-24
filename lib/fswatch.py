"""File changes as events (inotify through libc: no process, no polling, no dependency).

    w = Watch(loop); w.add(path, callback); w.remove(path, callback); w.close()

`callback(name)` runs on the event loop: `name` is the file in a watched directory, "" for a
watched file. A path that is not there yet, or a kernel that refuses (a watch limit, a file
system without events), makes add() return False: the caller keeps its slow look for that
path. Events are hints. Every user also looks by itself from time to time, so a lost one
costs time, never news.
"""
import ctypes
import errno
import logging
import os
import struct

log = logging.getLogger("clanker.fswatch")

MODIFY, ATTRIB, CLOSE_WRITE, MOVED_TO, DELETE, DELETE_SELF, MOVE_SELF = 0x2, 0x4, 0x8, 0x80, 0x200, 0x400, 0x800
IGNORED, Q_OVERFLOW, ONLYDIR = 0x8000, 0x4000, 0x01000000
FILE = MODIFY | DELETE_SELF | MOVE_SELF
DIR = CLOSE_WRITE | MOVED_TO | DELETE | ONLYDIR
_EVENT = struct.Struct("iIII")


class Watch:
    def __init__(self, loop):
        self.loop, self.fd = loop, -1
        self.by_wd, self.by_path = {}, {}        # wd -> path; path -> (wd, [callbacks])
        try:
            self._libc = ctypes.CDLL(None, use_errno=True)
            self.fd = self._libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        except (OSError, AttributeError) as e:   # not Linux
            log.info("no file events here (%s): polling", e)
        if self.fd >= 0:
            loop.add_reader(self.fd, self._read)

    def add(self, path, callback):
        if self.fd < 0:
            return False
        path = os.path.realpath(path)
        known = self.by_path.get(path)
        if known:
            if callback not in known[1]:
                known[1].append(callback)
            return True
        wd = self._libc.inotify_add_watch(self.fd, os.fsencode(path), DIR if os.path.isdir(path) else FILE)
        if wd < 0:
            e = ctypes.get_errno()
            if e != errno.ENOENT:
                log.warning("no events for %s: %s", path, os.strerror(e))
            return False
        if wd in self.by_wd:                     # a hard link of a watched file: the first name has the events
            return False
        self.by_wd[wd] = path
        self.by_path[path] = (wd, [callback])
        return True

    def remove(self, path, callback):
        path = os.path.realpath(path)
        known = self.by_path.get(path)
        if not known or callback not in known[1]:
            return
        known[1].remove(callback)
        if not known[1]:
            self._forget(path)
            self._libc.inotify_rm_watch(self.fd, known[0])

    def _forget(self, path):
        wd, _ = self.by_path.pop(path)
        if self.by_wd.get(wd) == path:
            del self.by_wd[wd]

    def _read(self):
        try:
            raw = os.read(self.fd, 65536)
        except OSError:                          # EAGAIN; or closed
            return
        at, calls = 0, {}
        while at < len(raw):
            wd, mask, _cookie, n = _EVENT.unpack_from(raw, at)
            name = raw[at + _EVENT.size:at + _EVENT.size + n].rstrip(b"\0")
            at += _EVENT.size + n
            if mask & Q_OVERFLOW:                # events were lost: everyone looks
                calls.update({(cb, ""): None for _wd, cbs in list(self.by_path.values()) for cb in cbs})
                continue
            path = self.by_wd.get(wd)
            if path is None:
                continue
            calls.update({(cb, os.fsdecode(name)): None for cb in self.by_path[path][1]})
            if mask & IGNORED:                   # the file is gone: its watch is over
                self._forget(path)
        for cb, name in calls:                   # each once, however many events there were
            try:
                cb(name)
            except Exception:
                log.exception("a file event was not handled")

    def watching(self, path):
        return os.path.realpath(path) in self.by_path

    def close(self):
        if self.fd >= 0:
            self.loop.remove_reader(self.fd)
            os.close(self.fd)
            self.fd = -1
        self.by_wd.clear()
        self.by_path.clear()

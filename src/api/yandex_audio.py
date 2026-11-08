# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dmitrymake
"""Seekable MP3 cache in tmpfs with lazy CDN delivery.

CDN credentials never enter MPD or the browser. Complete tracks are cached
atomically. A cache miss is relayed from Yandex while the same bytes are written
through to tmpfs, so playback starts after the first bytes instead of waiting for
the whole file. MPD still sees a complete, seekable HTTP response.
"""
from concurrent.futures import Future
from contextlib import contextmanager
import os
from pathlib import Path
from threading import RLock, Semaphore, Thread
import time
from urllib.parse import urlparse
import uuid

import requests

from yandex_client import ApiError, identifier

MAX_TRACK_BYTES = 32 * 1024 * 1024
MAX_CACHE_BYTES = 96 * 1024 * 1024
MAX_DOWNLOADS = 4
LINK_TTL = 240
READY_TTL = 60
REDIRECTS = (301, 302, 303, 307, 308)


def byte_range(value, size):
    if not value:
        return 0, size - 1, False
    import re
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value)
    if not match or not any(match.groups()):
        raise ApiError(416, "Invalid audio range")
    left, right = match.groups()
    if not left:
        length = int(right)
        if length <= 0:
            raise ApiError(416, "Invalid audio range")
        start, end = max(0, size - length), size - 1
    else:
        start, end = int(left), min(int(right), size - 1) if right else size - 1
    if start >= size or start > end:
        raise ApiError(416, "Audio range is outside the track")
    return start, end, True


class StreamWrite:
    """Write-through cache for the bytes relayed by a streaming HTTP response."""

    def __init__(self, cache, track_id, path):
        self.cache = cache
        self.track_id = track_id
        self.path = path
        self.stream = None
        self.size = 0
        self.finished = False

    def write(self, chunk):
        if self.finished or not chunk:
            return not self.finished
        if self.size + len(chunk) > MAX_TRACK_BYTES:
            # Keep playing the oversized track, but never let it enter the RAM cache.
            self.abort()
            return False
        if self.stream is None:
            self.stream = self.path.open("xb")
            os.chmod(self.path, 0o600)
        self.stream.write(chunk)
        self.size += len(chunk)
        return True

    def complete(self):
        if self.finished:
            return
        self.finished = True
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        self.cache._finish_write(self.track_id, self.path, self.size)

    def abort(self):
        if self.finished:
            return
        self.finished = True
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        self.path.unlink(missing_ok=True)
        with self.cache.lock:
            if self.cache.writers.get(self.track_id) == self.path:
                self.cache.writers.pop(self.track_id, None)


class AudioCache:
    def __init__(self, directory, catalog, fetch=None, max_bytes=MAX_CACHE_BYTES, clock=time.monotonic):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.catalog = catalog
        self.fetch = fetch or requests.get
        self.max_bytes = max_bytes
        self.clock = clock
        self.lock = RLock()
        self.jobs = {}
        self.links = {}
        self.ready = {}
        self.writers = {}
        self.download_slots = Semaphore(MAX_DOWNLOADS)
        for path in self.directory.glob("*.part"):
            path.unlink(missing_ok=True)

    @staticmethod
    def _validate_url(url):
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not host.endswith((".yandex.net", ".yandex.ru", ".yandex.com")):
            raise ApiError(502, "Yandex returned an unsupported audio host")

    def _path(self, track_id):
        return self.directory / (identifier(track_id).split(":")[0] + ".mp3")

    def cached_path(self, track_id):
        """Return a complete cached track without taking the download path."""
        path = self._path(track_id)
        with self.lock:
            try:
                if path.exists() and path.stat().st_size:
                    path.touch()
                    return path
            except OSError:
                return None
        return None

    def stream_link(self, track_id, refresh=False):
        """Resolve one stable track id to a signed CDN URL and reuse it briefly."""
        tid = identifier(track_id).split(":")[0]
        now = self.clock()
        with self.lock:
            cached = self.links.get(tid)
            if cached and not refresh and cached[1] > now:
                return cached[0]
        url = self.catalog.direct_link(tid)
        if not isinstance(url, str):
            raise ApiError(502, "Yandex returned no audio link")
        self._validate_url(url)
        with self.lock:
            self.links[tid] = (url, self.clock() + LINK_TTL)
        return url

    def _open(self, url, headers=None, timeout=(5, 10)):
        """Open a CDN response while validating every redirect target."""
        for _ in range(4):
            self._validate_url(url)
            try:
                response = self.fetch(url, stream=True, timeout=timeout,
                                      allow_redirects=False, headers=headers or {})
            except requests.RequestException:
                raise ApiError(502, "Could not reach Yandex audio") from None
            if response.status_code not in REDIRECTS:
                return response
            location = response.headers.get("Location", "")
            response.close()
            if not location:
                raise ApiError(502, "Yandex audio redirect is missing its destination")
            url = location
        raise ApiError(502, "Too many Yandex audio redirects")

    def open_upstream(self, track_id, headers=None, refresh=False):
        """Open a CDN response for MPD's Range request. Never waits for the file."""
        tid = identifier(track_id).split(":")[0]
        url = self.stream_link(tid, refresh=refresh)
        return self._open(url, headers=headers, timeout=(5, 30))

    def ensure_ready(self, track_id):
        """Verify that the CDN link answers, without downloading the whole track."""
        tid = identifier(track_id).split(":")[0]
        if self.cached_path(tid) is not None:
            return
        now = self.clock()
        with self.lock:
            ready = self.ready.get(tid, 0)
            linked = self.links.get(tid)
            if ready > now and linked and linked[1] > now:
                return
        response = None
        try:
            response = self.open_upstream(tid, {"Range": "bytes=0-0"})
            if response.status_code not in (200, 206):
                raise ApiError(502, "Yandex audio is temporarily unavailable")
        finally:
            if response is not None:
                response.close()
        with self.lock:
            self.ready[tid] = self.clock() + READY_TTL

    def prepare(self, track_id):
        """Download and cache one complete track. Used by background prefetch."""
        tid = identifier(track_id).split(":")[0]
        path = self.cached_path(tid)
        if path is not None:
            return path
        return self._job(tid).result()

    def _job(self, track_id):
        with self.lock:
            job = self.jobs.get(track_id)
            if job is None:
                job = Future()
                self.jobs[track_id] = job
                Thread(target=self._download_job, args=(track_id, job), daemon=True,
                       name=f"yandex-audio-{track_id}").start()
        return job

    def _download_job(self, track_id, job):
        try:
            result = self._download(track_id)
        except BaseException as error:
            job.set_exception(error)
        else:
            job.set_result(result)
        finally:
            with self.lock:
                if self.jobs.get(track_id) is job:
                    self.jobs.pop(track_id, None)

    def _download(self, track_id):
        path = self._path(track_id)
        with self.lock:
            try:
                if path.exists() and path.stat().st_size:
                    path.touch()
                    return path
            except OSError:
                pass
        url = self.stream_link(track_id)
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".part")
        try:
            with self.download_slots:
                started = time.monotonic()
                response = self._open(url)
                with response:
                    if response.status_code != 200:
                        raise ApiError(502, "Yandex audio is temporarily unavailable")
                    expected = int(response.headers.get("Content-Length") or 0)
                    if expected > MAX_TRACK_BYTES:
                        raise ApiError(502, "Yandex audio exceeds the RAM cache limit")
                    size = 0
                    with temporary.open("xb") as stream:
                        os.chmod(temporary, 0o600)
                        for chunk in response.iter_content(64 * 1024):
                            size += len(chunk)
                            if size > MAX_TRACK_BYTES or time.monotonic() - started > 40:
                                raise ApiError(504, "Yandex audio download exceeded its limit")
                            stream.write(chunk)
                    if not size or (expected and size != expected):
                        raise ApiError(502, "Incomplete Yandex audio response")
            with self.lock:
                temporary.replace(path)
                self._prune(path)
            return path
        except ApiError:
            raise
        except (requests.RequestException, OSError, ValueError):
            # Never expose a requests exception: it can contain a signed URL.
            raise ApiError(502, "Could not cache Yandex audio") from None
        finally:
            temporary.unlink(missing_ok=True)

    def begin_stream_cache(self, track_id):
        """Start a write-through cache only when no full download already owns it."""
        tid = identifier(track_id).split(":")[0]
        path = self._path(tid)
        with self.lock:
            try:
                if path.exists() and path.stat().st_size:
                    return None
            except OSError:
                return None
            if tid in self.jobs or tid in self.writers:
                return None
            temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".part")
            self.writers[tid] = temporary
            return StreamWrite(self, tid, temporary)

    def _finish_write(self, track_id, temporary, size):
        path = self._path(track_id)
        with self.lock:
            if self.writers.get(track_id) == temporary:
                self.writers.pop(track_id, None)
            if size <= 0 or not temporary.exists():
                temporary.unlink(missing_ok=True)
                return
            temporary.replace(path)
            self._prune(path)

    def _prune(self, keep):
        with self.lock:
            files = []
            for path in self.directory.glob("*.mp3"):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                files.append((stat.st_mtime, path, stat.st_size))
            files.sort(key=lambda row: row[0])
            total = sum(row[2] for row in files)
            count = len(files)
            for _, path, size in files:
                if total <= self.max_bytes and count <= 8:
                    break
                if path == keep:
                    continue
                path.unlink(missing_ok=True)
                total -= size
                count -= 1

    @contextmanager
    def open_cached(self, track_id):
        """Open a complete cached file without triggering a download."""
        path = self.cached_path(track_id)
        if path is None:
            raise ApiError(503, "Audio is not cached")
        with self.lock:
            stream = path.open("rb")
        try:
            yield stream
        finally:
            stream.close()

    @contextmanager
    def open(self, track_id):
        path = self.prepare(track_id)
        try:
            with self.lock:
                stream = path.open("rb")
        except FileNotFoundError:
            # Another download may have evicted the file between prepare and open.
            path = self.prepare(track_id)
            with self.lock:
                stream = path.open("rb")
        try:
            yield stream
        finally:
            stream.close()

# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dmitrymake
"""Seekable M4A cache in tmpfs (/dev/shm) with write-through CDN delivery.

Matches yandex_audio.py: complete tracks live in tmpfs for sub-millisecond
MPD playback and zero-latency seeking, while cache misses stream immediately
and write through to tmpfs in the background.
"""

from concurrent.futures import Future
from contextlib import contextmanager
import os
from pathlib import Path
import re
from threading import RLock, Semaphore, Thread
import time
import uuid

import requests

MAX_TRACK_BYTES = 32 * 1024 * 1024
MAX_CACHE_BYTES = 96 * 1024 * 1024
MAX_DOWNLOADS = 2
DOWNLOAD_CHUNK_BYTES = 1024 * 1024
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def valid_video_id(value, error_cls):
    if not isinstance(value, str) or not VIDEO_ID_RE.fullmatch(value):
        raise error_cls(400, "Invalid YouTube Music id")
    return value


class StreamWrite:
    """Write-through tmpfs cache for bytes relayed during an active MPD stream."""

    def __init__(self, cache, video_id, path, expected_size=0):
        self.cache = cache
        self.video_id = video_id
        self.path = path
        self.expected_size = expected_size
        self.stream = None
        self.size = 0
        self.finished = False

    def write(self, chunk):
        if self.finished or not chunk:
            return not self.finished
        if self.size + len(chunk) > MAX_TRACK_BYTES:
            self.abort()
            return False
        try:
            if self.stream is None:
                self.stream = self.path.open("xb")
                os.chmod(self.path, 0o600)
            self.stream.write(chunk)
            self.size += len(chunk)
            return True
        except OSError:
            self.abort()
            return False

    def complete(self):
        if self.finished:
            return
        if self.expected_size and self.size != self.expected_size:
            self.abort()
            return
        self.finished = True
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        self.cache._finish_write(self.video_id, self.path, self.size)

    def abort(self):
        if self.finished:
            return
        self.finished = True
        if self.stream is not None:
            try:
                self.stream.close()
            except OSError:
                pass
            self.stream = None
        self.path.unlink(missing_ok=True)
        with self.cache.lock:
            if self.cache.writers.get(self.video_id) == self.path:
                self.cache.writers.pop(self.video_id, None)


class YoutubeAudioCache:
    def __init__(self, directory, bridge, fetch=None, max_bytes=MAX_CACHE_BYTES, clock=time.monotonic):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.bridge = bridge
        self.fetch = fetch
        self.max_bytes = max_bytes
        self.clock = clock
        self.lock = RLock()
        self.jobs = {}
        self.writers = {}
        self.download_slots = Semaphore(MAX_DOWNLOADS)
        for part in self.directory.glob("*.part"):
            part.unlink(missing_ok=True)

    def _error(self, status, message):
        err_cls = getattr(self.bridge, "error_cls", None)
        if err_cls is not None:
            return err_cls(status, message)
        raise RuntimeError(message)

    def _get(self, url, **kwargs):
        if self.fetch is not None:
            return self.fetch(url, **kwargs)
        session = getattr(self.bridge, "cdn_session", None)
        return (session.get if session is not None else requests.get)(url, **kwargs)

    def _path(self, video_id):
        vid = valid_video_id(video_id, self._error)
        return self.directory / f"{vid}.m4a"

    def clear(self):
        with self.lock:
            for item in self.directory.glob("*.m4a"):
                item.unlink(missing_ok=True)
            for part in self.directory.glob("*.part"):
                part.unlink(missing_ok=True)
            self.writers.clear()

    def cached_path(self, video_id):
        path = self._path(video_id)
        with self.lock:
            try:
                if path.exists() and path.stat().st_size > 0:
                    path.touch()
                    return path
            except OSError:
                return None
        return None

    @contextmanager
    def open_cached(self, video_id):
        path = self.cached_path(video_id)
        if path is None:
            raise self._error(503, "Audio is not cached")
        with self.lock:
            stream = path.open("rb")
        try:
            yield stream
        finally:
            stream.close()

    def ensure_ready(self, video_id):
        vid = valid_video_id(video_id, self._error)
        if self.cached_path(vid) is not None:
            return self.bridge.get_cached_or_meta_track(vid)
        info = self.bridge.audio(vid)
        return info.get("track")

    def prepare(self, video_id):
        """Download and cache one complete M4A track in tmpfs (background prefetch)."""
        vid = valid_video_id(video_id, self._error)
        existing = self.cached_path(vid)
        if existing is not None:
            return existing
        return self._job(vid).result()

    def _job(self, video_id):
        with self.lock:
            job = self.jobs.get(video_id)
            if job is None:
                job = Future()
                self.jobs[video_id] = job
                Thread(
                    target=self._download_job,
                    args=(video_id, job),
                    daemon=True,
                    name=f"youtube-audio-{video_id}",
                ).start()
        return job

    def _download_job(self, video_id, job):
        try:
            result = self._download(video_id)
        except BaseException as exc:
            job.set_exception(exc)
        else:
            job.set_result(result)
        finally:
            with self.lock:
                if self.jobs.get(video_id) is job:
                    self.jobs.pop(video_id, None)

    def _open_range(self, video_id, audio, first, last):
        for attempt in range(2):
            headers = {**audio["headers"], "Accept-Encoding": "identity", "Range": f"bytes={first}-{last}"}
            resp = self._get(audio["url"], headers=headers, stream=True, timeout=(8, 20))
            if resp.status_code != 403 or attempt > 0:
                return resp, audio
            resp.close()
            audio = self.bridge.audio(video_id, refresh=True)
        return resp, audio

    def _download(self, video_id):
        path = self._path(video_id)
        existing = self.cached_path(video_id)
        if existing is not None:
            return existing
        audio = self.bridge.audio(video_id)
        temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.part")
        resp = None
        try:
            with self.download_slots:
                existing = self.cached_path(video_id)
                if existing is not None:
                    return existing
                started = self.clock()
                size = audio.get("size") or 0
                if not size:
                    resp, audio = self._open_range(video_id, audio, 0, 0)
                    match = re.fullmatch(r"bytes \d+-\d+/(\d+)", resp.headers.get("Content-Range", ""))
                    if resp.status_code != 206 or not match:
                        raise self._error(502, "YouTube audio does not support range caching")
                    size = int(match[1])
                    audio["size"] = size
                    resp.close()
                    resp = None
                if size <= 0 or size > MAX_TRACK_BYTES:
                    raise self._error(502, "YouTube audio exceeds the RAM cache limit")
                position = 0
                head = audio.get("head")
                with temporary.open("xb") as out:
                    os.chmod(temporary, 0o600)
                    if isinstance(head, (bytes, bytearray)) and 0 < len(head) <= size:
                        out.write(head)
                        position = len(head)
                    retries = 0
                    while position < size:
                        if self.clock() - started > 45:
                            raise self._error(504, "YouTube audio prefetch timed out")
                        chunk_end = min(size - 1, position + DOWNLOAD_CHUNK_BYTES - 1)
                        resp, audio = self._open_range(video_id, audio, position, chunk_end)
                        expected = f"bytes {position}-{chunk_end}/{size}"
                        if resp.status_code != 206 or resp.headers.get("Content-Range") != expected:
                            raise self._error(502, "Incomplete YouTube audio range")
                        previous = position
                        try:
                            for chunk in resp.iter_content(32768):
                                if not chunk:
                                    continue
                                if position + len(chunk) > chunk_end + 1:
                                    raise self._error(502, "Oversized YouTube audio chunk")
                                out.write(chunk)
                                position += len(chunk)
                        except requests.RequestException:
                            pass
                        finally:
                            resp.close()
                            resp = None
                        if position <= chunk_end:
                            retries += 1
                            if retries > 2 or position == previous:
                                raise self._error(502, "YouTube audio prefetch interrupted")
                        else:
                            retries = 0
            with self.lock:
                temporary.replace(path)
                self._prune(path)
            return path
        except (requests.RequestException, OSError, ValueError):
            raise self._error(502, "Could not cache YouTube audio") from None
        finally:
            if resp is not None:
                resp.close()
            temporary.unlink(missing_ok=True)

    def begin_stream_cache(self, video_id, expected_size):
        vid = valid_video_id(video_id, self._error)
        if expected_size <= 0 or expected_size > MAX_TRACK_BYTES:
            return None
        path = self._path(vid)
        with self.lock:
            try:
                if path.exists() and path.stat().st_size > 0:
                    return None
            except OSError:
                return None
            if vid in self.jobs or vid in self.writers:
                return None
            temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.part")
            self.writers[vid] = temporary
            return StreamWrite(self, vid, temporary, expected_size=expected_size)

    def _finish_write(self, video_id, temporary, size):
        path = self._path(video_id)
        with self.lock:
            if self.writers.get(video_id) == temporary:
                self.writers.pop(video_id, None)
            if size <= 0 or not temporary.exists():
                temporary.unlink(missing_ok=True)
                return
            temporary.replace(path)
            self._prune(path)

    def _prune(self, keep):
        with self.lock:
            files = []
            for item in self.directory.glob("*.m4a"):
                try:
                    stat = item.stat()
                except OSError:
                    continue
                files.append((stat.st_mtime, item, stat.st_size))
            files.sort(key=lambda row: row[0])
            total = sum(row[2] for row in files)
            count = len(files)
            for _, item, size in files:
                if total <= self.max_bytes and count <= 10:
                    break
                if item == keep:
                    continue
                item.unlink(missing_ok=True)
                total -= size
                count -= 1

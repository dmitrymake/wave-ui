# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dmitrymake
"""Single-owner MPD queue and radio-session state machine for YouTube Music.

Matches yandex_player.py: MPD observation never blocks on network I/O,
refill and tmpfs full-track prefetch run on bounded background executors,
and generation tokens prevent superseded requests from touching MPD.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import re
import socket
import tempfile
from threading import Event, RLock, Thread
import time
import uuid

STREAM_PREFIX_RE = re.compile(r"^http://127\.0\.0\.1:\d+/youtube/stream/([A-Za-z0-9_-]{11})$")
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
BROWSE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
HISTORY_WINDOW = 100


def _atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".wave-yt-")
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(data, out, ensure_ascii=False)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _read_json(path, default):
    try:
        with Path(path).open() as src:
            data = json.load(src)
        return data if isinstance(data, dict) else default
    except (OSError, ValueError):
        return default


def _escape_mpd(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"')


class LocalMpdClient:
    """Minimal stdlib MPD protocol client matching python-mpd2 / FakeMPD methods."""

    def __init__(self, host="127.0.0.1", port=6600, timeout=3.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.file = self.sock.makefile("rwb", buffering=0)
        self._buf = b""
        greeting = self._readline()
        if not greeting.startswith("OK MPD"):
            self.close()
            raise OSError("Unexpected MPD greeting")

    def close(self):
        try:
            self.file.close()
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

    def _readline(self):
        while b"\n" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise OSError("MPD connection closed")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return line.decode("utf-8", errors="replace").rstrip("\r")

    def _cmd_lines(self, command):
        self.sock.sendall((command + "\n").encode("utf-8"))
        lines = []
        while True:
            line = self._readline()
            if line == "OK":
                return lines
            if line.startswith("ACK "):
                raise RuntimeError(line)
            lines.append(line)

    def _cmd_dict(self, command):
        result = {}
        for line in self._cmd_lines(command):
            if ": " in line:
                key, val = line.split(": ", 1)
                result[key.lower()] = val
        return result

    def status(self):
        return self._cmd_dict("status")

    def currentsong(self):
        return self._cmd_dict("currentsong")

    def playlistinfo(self):
        rows = []
        current = None
        for line in self._cmd_lines("playlistinfo"):
            if ": " not in line:
                continue
            key, val = line.split(": ", 1)
            k = key.lower()
            if k == "file":
                if current is not None:
                    rows.append(current)
                current = {"file": val}
            elif current is not None:
                current[k] = val
        if current is not None:
            rows.append(current)
        return rows

    def addid(self, uri):
        res = self._cmd_dict(f'addid "{_escape_mpd(uri)}"')
        if "id" not in res:
            raise RuntimeError("MPD addid returned no id")
        return res["id"]

    def playid(self, sid):
        self._cmd_lines(f"playid {int(sid)}")

    def deleteid(self, sid):
        self._cmd_lines(f"deleteid {int(sid)}")

    def moveid(self, sid, pos):
        self._cmd_lines(f"moveid {int(sid)} {int(pos)}")

    def stop(self):
        self._cmd_lines("stop")

    def clear(self):
        self._cmd_lines("clear")

    def repeat(self, value):
        self._cmd_lines(f"repeat {int(value)}")

    def single(self, value):
        self._cmd_lines(f"single {int(value)}")

    def random(self, value):
        self._cmd_lines(f"random {int(value)}")

    def consume(self, value):
        self._cmd_lines(f"consume {int(value)}")


@contextmanager
def mpd_connection(error_cls=RuntimeError):
    client = None
    try:
        client = LocalMpdClient()
        yield client
    except Exception as error:
        if isinstance(error, error_cls) and hasattr(error, "status"):
            raise
        raise error_cls(503, "MPD is not available") from None
    finally:
        if client is not None:
            client.close()


class YoutubeWavePlayer:
    def __init__(self, bridge, audio, runtime_dir, data_dir, mpd_factory=None, clock=time.monotonic):
        self.bridge = bridge
        self.audio = audio
        self.clock = clock
        self.error_cls = getattr(bridge, "error_cls", RuntimeError)
        self.mpd_factory = mpd_factory or (lambda: mpd_connection(self.error_cls))
        self.lock = RLock()
        self.path = Path(runtime_dir) / "bridge-state.json"
        self.history_path = Path(data_dir) / "history.json"
        saved = _read_json(self.path, {})
        self.state = {
            "active": False,
            "mode": "idle",
            "generation": uuid.uuid4().hex,
            "context_name": "YouTube Music",
            "buffer": [],
            "entries": {},
            "current": None,
            "seed_id": None,
            "source": None,
            "resume_when_ready": False,
            "preparing": False,
            "last_error": None,
        }
        if isinstance(saved, dict) and saved.get("version") == 1:
            self.state.update(saved)
        self.state["preparing"] = False
        self.last_checkpoint = self.clock()
        self.history = _read_json(self.history_path, {"ids": []})
        if not isinstance(self.history, dict) or not isinstance(self.history.get("ids"), list):
            self.history = {"ids": []}
        self.stop_event = Event()
        self.refill_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="youtube-refill")
        self.audio_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="youtube-prefetch")
        self.job_generation = None
        self.prefetching = set()
        self.prefetch_retry = {}
        self.retry_at = 0.0
        self.failures = 0
        self.threads = []

    def _error(self, status, message):
        return self.error_cls(status, message)

    def _stream_url(self, video_id):
        return f"http://127.0.0.1:{self.bridge.port}/youtube/stream/{video_id}"

    @staticmethod
    def _extract_stream_id(uri):
        match = STREAM_PREFIX_RE.fullmatch(str(uri or ""))
        return match[1] if match else None

    def _save(self):
        _atomic_json(self.path, {**self.state, "version": 1})
        self.last_checkpoint = self.clock()

    def reset_account(self):
        with self.lock:
            self.state.update(
                active=False,
                mode="idle",
                generation=uuid.uuid4().hex,
                buffer=[],
                entries={},
                current=None,
                seed_id=None,
                source=None,
                preparing=False,
                resume_when_ready=False,
                last_error=None,
            )
            self.history = {"ids": []}
            _atomic_json(self.history_path, self.history)
            self._save()

    def _begin(self):
        with self.lock:
            generation = uuid.uuid4().hex
            self.state.update(generation=generation, preparing=True)
            self._save()
            return generation

    def _cancel(self, generation):
        with self.lock:
            if self.state["generation"] == generation:
                self.state["preparing"] = False
                self._save()

    @staticmethod
    def _novel(tracks, excluded):
        seen = set(excluded)
        out = []
        for track in tracks:
            vid = str(track.get("id") or "")
            if VIDEO_ID_RE.fullmatch(vid) and vid not in seen:
                seen.add(vid)
                out.append(track)
        return out

    def _exclusions(self):
        return list(
            dict.fromkeys(
                self.history["ids"][-HISTORY_WINDOW:]
                + [e["track"]["id"] for e in self.state["entries"].values() if isinstance(e, dict) and e.get("track")]
                + [e["track"]["id"] for e in self.state["buffer"] if isinstance(e, dict) and e.get("track")]
            )
        )

    def _resolve_radio_seed(self, seed):
        raw = str(seed or "my_mix").strip()
        if not raw or raw == "my_mix":
            candidates = self.bridge.personal_seed_ids(self.history["ids"][-20:])
            if not candidates:
                raise self._error(400, "Like a song or play a track first to start My Mix")
            return candidates[0], "My Mix", candidates[1:]
        if raw.startswith("artist:"):
            artist_id = raw.split(":", 1)[1]
            if not BROWSE_ID_RE.fullmatch(artist_id):
                raise self._error(400, "Invalid YouTube artist id")
            data = self.bridge.dispatch("get_artist", {"id": artist_id})
            tracks = data.get("tracks") or []
            if not tracks:
                raise self._error(404, "No playable artist tracks found")
            return tracks[0]["id"], f"Radio: {data.get('title') or 'Artist'}", [t["id"] for t in tracks[1:4]]
        if raw.startswith("album:"):
            album_id = raw.split(":", 1)[1]
            if not BROWSE_ID_RE.fullmatch(album_id):
                raise self._error(400, "Invalid YouTube album id")
            data = self.bridge.dispatch("get_album", {"id": album_id})
            tracks = data.get("tracks") or []
            if not tracks:
                raise self._error(404, "No playable album tracks found")
            return tracks[0]["id"], f"Mix: {data.get('title') or 'Album'}", [t["id"] for t in tracks[1:4]]
        if not VIDEO_ID_RE.fullmatch(raw):
            raise self._error(400, "Invalid YouTube radio seed")
        meta = self.bridge.get_cached_or_meta_track(raw)
        label = f"Radio: {meta['title']}" if meta and meta.get("title") else "Track Radio"
        return raw, label, []

    def start_radio(self, seed=None, context=None):
        deadline = self.clock() + 65
        self.bridge.require_authorized()
        generation = self._begin()
        try:
            seed_id, default_label, fallbacks = self._resolve_radio_seed(seed)
            with self.lock:
                excluded = list(self.history["ids"][-HISTORY_WINDOW:])
            tracks = []
            chosen_seed = seed_id
            for candidate in [seed_id, *fallbacks]:
                batch = self.bridge.dispatch("get_radio", {"id": candidate}).get("tracks") or []
                novel = self._novel(batch, excluded)
                if novel:
                    tracks = novel
                    chosen_seed = novel[-1]["id"]
                    break
                if batch and not tracks:
                    # If every track in the radio batch was heard recently, allow replay rather than failing.
                    tracks = batch
                    chosen_seed = batch[-1]["id"]
            if not tracks:
                raise self._error(502, "YouTube Music returned no radio tracks; try another seed")
            ready_idx = self._ensure_first_playable(tracks)
            tracks = tracks[ready_idx:]
            entries = [{"track": t} for t in tracks]
            label = str(context or default_label)[:200]
            self._activate(generation, entries, "station", label, seed_id=chosen_seed, deadline=deadline)
            return {"status": "started", "context": label, "tracks": len(entries)}
        except Exception:
            self._cancel(generation)
            raise

    def _ensure_first_playable(self, tracks):
        last_err = None
        for idx, track in enumerate(tracks[:4]):
            try:
                self.audio.ensure_ready(track["id"])
                return idx
            except Exception as err:
                last_err = err
        if last_err is not None:
            raise last_err
        raise self._error(502, "No playable tracks available")

    def start_playlist(self, tracks, context="YouTube Playlist", source=None, deadline=None):
        deadline = self.clock() + 65 if deadline is None else deadline
        self.bridge.require_authorized()
        clean = self.bridge.normalize_client_tracks(tracks)
        if not clean:
            raise self._error(400, "No playable tracks provided")
        valid_source = None
        if source is not None:
            if not isinstance(source, dict) or not BROWSE_ID_RE.fullmatch(str(source.get("id") or "")):
                raise self._error(400, "Invalid playlist source")
            try:
                offset = int(source.get("offset", 0))
            except (TypeError, ValueError):
                raise self._error(400, "Invalid playlist offset") from None
            if 0 <= offset <= 10000:
                valid_source = {"id": str(source["id"]), "offset": offset}
        generation = self._begin()
        try:
            ready_idx = self._ensure_first_playable(clean)
            usable = clean[ready_idx:]
            entries = [{"track": t} for t in usable]
            self._activate(
                generation,
                entries,
                "static",
                str(context or "YouTube Playlist")[:200],
                source=valid_source,
                deadline=deadline,
            )
            return {"status": "ok", "buffered": max(0, len(usable) - 5)}
        except Exception:
            self._cancel(generation)
            raise

    def _activate(self, generation, entries, mode, context, seed_id=None, source=None, deadline=None):
        with self.lock:
            if self.state["generation"] != generation:
                raise self._error(409, "Playback request was superseded")
            if deadline is not None and self.clock() > deadline:
                raise self._error(504, "YouTube audio took too long to prepare; try again")
            with self.mpd_factory() as mpd:
                self._observe(mpd.status(), mpd.currentsong())
                mpd.stop()
                mpd.clear()
                self._normalize(mpd)
                self.state.update(
                    active=True,
                    generation=generation,
                    mode=mode,
                    context_name=context,
                    seed_id=seed_id,
                    source=source,
                    buffer=list(entries),
                    entries={},
                    current=None,
                    resume_when_ready=False,
                    preparing=False,
                    last_error=None,
                )
                first = self._append(mpd, 5)
                self._save()
                if first is None:
                    raise self._error(502, "Could not add tracks to MPD")
                mpd.playid(first)
                self._observe(mpd.status(), mpd.currentsong())
                self._save()
            self.failures, self.retry_at = 0, 0.0

    @staticmethod
    def _normalize(mpd):
        mpd.repeat(0)
        mpd.single(0)
        mpd.random(0)
        mpd.consume(0)

    def _append(self, mpd, limit):
        first = None
        for _ in range(min(limit, len(self.state["buffer"]))):
            entry = self.state["buffer"].pop(0)
            song_id = str(mpd.addid(self._stream_url(entry["track"]["id"])))
            self.state["entries"][song_id] = entry
            if first is None:
                first = song_id
        return first

    def append_tracks(self, tracks):
        self.bridge.require_authorized()
        clean = self.bridge.normalize_client_tracks(tracks)
        if not clean:
            raise self._error(400, "No playable tracks provided")
        with self.lock:
            self.state.update(
                active=True,
                mode="static",
                source=None,
                seed_id=None,
                generation=uuid.uuid4().hex,
                preparing=False,
                resume_when_ready=False,
            )
            self.state["buffer"].extend({"track": t} for t in clean)
            if len(self.state["buffer"]) > 1000:
                self.state["buffer"] = self.state["buffer"][:1000]
            with self.mpd_factory() as mpd:
                self._append(mpd, min(3, len(self.state["buffer"])))
            self._save()
        return {"status": "ok", "added": len(clean)}

    def play_track(self, video_id, append=False, track_meta=None):
        deadline = self.clock() + 65
        self.bridge.require_authorized()
        if not isinstance(video_id, str) or not VIDEO_ID_RE.fullmatch(video_id):
            raise self._error(400, "Invalid YouTube Music id")
        if isinstance(track_meta, dict):
            normalized = self.bridge.normalize_client_tracks([track_meta])
            track = normalized[0] if normalized else None
        else:
            track = None
        if not track:
            track = self.bridge.get_cached_or_meta_track(video_id) or {
                "id": video_id,
                "file": self._stream_url(video_id),
                "service": "youtube",
                "title": "Untitled",
                "artist": "",
                "album": "",
                "time": 0,
                "genre": "",
                "track": "",
            }
        if not append:
            return self.start_playlist([track], track.get("title") or "Single Track", deadline=deadline)
        ready_meta = self.audio.ensure_ready(video_id)
        if isinstance(ready_meta, dict):
            track = ready_meta
        with self.lock:
            if self.clock() > deadline:
                raise self._error(504, "YouTube audio took too long to prepare; try again")
            with self.mpd_factory() as mpd:
                sid = str(mpd.addid(self._stream_url(video_id)))
                self.state["entries"][sid] = {"track": track}
            self._save()
        return {"status": "ok", "mpd_id": int(sid), "track": track}

    def stop(self):
        with self.lock:
            self.state.update(
                active=False,
                mode="idle",
                preparing=False,
                buffer=[],
                source=None,
                seed_id=None,
                generation=uuid.uuid4().hex,
                context_name="Stopped",
                resume_when_ready=False,
            )
            self._save()
        return {"status": "stopped"}

    def _observe(self, status, song):
        sid = str(song.get("id", ""))
        playback = status.get("state", "stop")
        uri = str(song.get("file", ""))
        stream_vid = self._extract_stream_id(uri)
        current = self.state.get("current")
        same = current and current["song_id"] == sid
        if current and (not same or playback == "stop"):
            was_playing = current.get("playback") == "play"
            self.state["current"] = None
            if playback == "stop" and self.state["active"] and same and was_playing:
                # Queue reached the end while refill is in flight; resume once buffer appends.
                if self.state["mode"] == "station" or self.state.get("source") or self.state["buffer"]:
                    self.state["resume_when_ready"] = True
                else:
                    self.state.update(active=False, buffer=[], resume_when_ready=False)
        entry = self.state["entries"].get(sid)
        if playback == "play" and not self.state.get("current"):
            if entry or stream_vid:
                vid = entry["track"]["id"] if entry else stream_vid
                self.state["current"] = {"song_id": sid, "video_id": vid, "playback": "play"}
                if vid and (not self.history["ids"] or self.history["ids"][-1] != vid):
                    self.history["ids"].append(vid)
                    self.history["ids"] = self.history["ids"][-500:]
                    _atomic_json(self.history_path, self.history)
                self._save()
            elif self.state["active"] and uri:
                # Another source (local FLAC, internet radio, Yandex) took over MPD: yield cleanly.
                self.state.update(
                    active=False,
                    buffer=[],
                    source=None,
                    seed_id=None,
                    resume_when_ready=False,
                    preparing=False,
                    generation=uuid.uuid4().hex,
                )
                self._save()

    def _refill(self, generation):
        try:
            with self.lock:
                if self.state["generation"] != generation or not self.state["active"]:
                    return
                mode = self.state["mode"]
                source = dict(self.state["source"]) if isinstance(self.state.get("source"), dict) else None
                seed_id = self.state.get("seed_id")
                excluded = self._exclusions()
            new_seed = seed_id
            next_source = source
            if mode == "station":
                anchor = seed_id or (excluded[-1] if excluded else None)
                if not anchor:
                    return
                batch = self.bridge.dispatch("get_radio", {"id": anchor}).get("tracks") or []
                novel = self._novel(batch, excluded)
                if not novel and self.history["ids"]:
                    # Try an earlier anchor if the last track hit a dead-end mix.
                    alt = self.history["ids"][0]
                    batch = self.bridge.dispatch("get_radio", {"id": alt}).get("tracks") or []
                    novel = self._novel(batch, excluded)
                if not novel:
                    raise self._error(502, "YouTube radio returned no new tracks; will retry")
                entries = [{"track": t} for t in novel]
                new_seed = novel[-1]["id"]
            elif source:
                page = self.bridge.dispatch("get_playlist", {"id": source["id"], "offset": source["offset"]})
                tracks = page.get("tracks") or []
                has_more = bool(page.get("hasMore"))
                next_offset = int(page.get("nextOffset") or (source["offset"] + 50))
                next_source = {"id": source["id"], "offset": next_offset} if has_more and next_offset > source["offset"] else None
                entries = [{"track": t} for t in tracks]
            else:
                return
            with self.lock:
                if self.state["generation"] != generation or not self.state["active"] or self.state["preparing"]:
                    return
                if mode == "station":
                    entries = [{"track": t} for t in self._novel([e["track"] for e in entries], self._exclusions())]
                    if not entries:
                        return
                    self.state["seed_id"] = new_seed
                else:
                    self.state["source"] = next_source
                self.state["buffer"].extend(entries[:300])
                self.state["last_error"] = None
                self.failures, self.retry_at = 0, 0.0
                self._save()
        except Exception as error:
            with self.lock:
                if self.state["generation"] == generation:
                    self.failures += 1
                    self.retry_at = self.clock() + min(60, 2 ** min(self.failures, 5))
                    self.state["last_error"] = str(error) if hasattr(error, "status") else "Queue refill failed"
                    self._save()
                    logging.warning("YouTube refill failed (%s); retry scheduled", type(error).__name__)
        finally:
            with self.lock:
                if self.job_generation == generation:
                    self.job_generation = None

    def _prefetch(self, video_id):
        try:
            self.audio.prepare(video_id)
        except Exception as error:
            with self.lock:
                self.prefetch_retry[video_id] = self.clock() + 60
            logging.warning("YouTube tmpfs prefetch failed track=%s (%s)", video_id, type(error).__name__)
        finally:
            with self.lock:
                self.prefetching.discard(video_id)

    def tick(self):
        with self.lock:
            with self.mpd_factory() as mpd:
                status, song, queue = mpd.status(), mpd.currentsong(), mpd.playlistinfo()
                self._observe(status, song)
                live_ids = {str(row.get("id")) for row in queue}
                self.state["entries"] = {sid: entry for sid, entry in self.state["entries"].items() if sid in live_ids}
                current_pos = int(song.get("pos", -1))
                ahead = len(queue) - current_pos - 1 if current_pos >= 0 else len(queue)
                if self.state["active"] and not self.state["preparing"]:
                    if self.state["mode"] == "station":
                        if any(status.get(k) not in (None, "0", "off") for k in ("repeat", "single", "random", "consume")):
                            self._normalize(mpd)
                    if (self.state["mode"] == "station" or self.state.get("source")) and current_pos > 3:
                        for row in queue[: current_pos - 3]:
                            mpd.deleteid(row["id"])
                            self.state["entries"].pop(str(row["id"]), None)
                    if ahead < 3 and self.state["buffer"]:
                        first = self._append(mpd, 3 - ahead)
                        if self.state["resume_when_ready"] and first is not None:
                            mpd.playid(first)
                            self.state["resume_when_ready"] = False
                        self._save()
                    can_page = self.state["mode"] == "station" or bool(self.state.get("source"))
                    if ahead < 3 and not self.state["buffer"] and can_page and self.clock() >= self.retry_at:
                        generation = self.state["generation"]
                        if self.job_generation != generation:
                            self.job_generation = generation
                            self.refill_executor.submit(self._refill, generation)
                # Proactively download the complete next YouTube track(s) into /dev/shm tmpfs,
                # even when tracks were added manually outside a radio session.
                if status.get("state") == "play" and current_pos >= 0:
                    for row in queue[current_pos + 1 : current_pos + 3]:
                        vid = self._extract_stream_id(row.get("file"))
                        if not vid or self.audio.cached_path(vid) is not None:
                            continue
                        if (
                            vid not in self.prefetching
                            and len(self.prefetching) < 2
                            and self.clock() >= self.prefetch_retry.get(vid, 0)
                        ):
                            self.prefetching.add(vid)
                            self.prefetch_retry[vid] = self.clock() + 60
                            self.audio_executor.submit(self._prefetch, vid)
                if self.clock() - self.last_checkpoint >= 5:
                    self._save()

    def snapshot(self):
        with self.lock:
            return {
                "active": self.state["active"],
                "context_name": self.state["context_name"],
                "backend": "python",
                "mode": self.state["mode"],
                "preparing": self.state["preparing"],
                "buffered": len(self.state["buffer"]),
                "history_count": len(self.history["ids"]),
                "last_error": self.state["last_error"],
            }

    def _poll_loop(self):
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception as error:
                logging.debug("YouTube MPD poll skipped (%s)", type(error).__name__)
            self.stop_event.wait(0.5)

    def start(self):
        thread = Thread(target=self._poll_loop, name="youtube-mpd", daemon=True)
        self.threads.append(thread)
        thread.start()

    def close(self):
        self.stop_event.set()
        for thread in self.threads:
            thread.join(timeout=5)
        self.refill_executor.shutdown(wait=False, cancel_futures=True)
        self.audio_executor.shutdown(wait=False, cancel_futures=True)
        with self.lock:
            self._save()

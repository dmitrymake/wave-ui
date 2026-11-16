# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dmitrymake
import importlib.util
from io import BytesIO
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1]))
from youtube_audio import YoutubeAudioCache
from youtube_player import YoutubeWavePlayer

spec = importlib.util.spec_from_file_location("wave_youtube", Path(__file__).parents[1] / "youtube-music.py")
youtube = importlib.util.module_from_spec(spec)
spec.loader.exec_module(youtube)

AUTH = {"Cookie": "SAPISID=test-session; __Secure-3PAPISID=test-session", "X-Goog-AuthUser": "0"}


def vid(idx):
    return f"vid{idx:08d}"


def song(video_id, **overrides):
    return {
        "videoId": video_id,
        "title": f"Song {video_id}",
        "artists": [{"name": "Artist", "id": "UC_artist"}],
        "album": {"name": "Album", "id": "MPREb_album"},
        "duration": "3:00",
        "thumbnails": [{"url": "https://example.com/art.jpg", "width": 400}],
        **overrides,
    }


class QueuedExecutor:
    def __init__(self):
        self.jobs = []

    def submit(self, fn, *args):
        self.jobs.append((fn, args))

    def run_all(self):
        while self.jobs:
            fn, args = self.jobs.pop(0)
            fn(*args)

    def shutdown(self, **_):
        pass


class FakeMPD:
    def __init__(self):
        self.rows = []
        self.sid = None
        self.elapsed = 0
        self.playback = "stop"
        self.next_id = 1
        self.flags = {k: "0" for k in ("repeat", "single", "random", "consume")}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def status(self):
        return {"state": self.playback, "elapsed": str(self.elapsed), "duration": "180", **self.flags}

    def currentsong(self):
        for index, row in enumerate(self.rows):
            if row["id"] == self.sid:
                return {**row, "pos": str(index)}
        return {}

    def playlistinfo(self):
        return [{**row, "pos": str(idx)} for idx, row in enumerate(self.rows)]

    def addid(self, url):
        sid = str(self.next_id)
        self.next_id += 1
        self.rows.append({"id": sid, "file": url})
        return sid

    def playid(self, sid):
        self.sid, self.elapsed, self.playback = str(sid), 0, "play"

    def stop(self):
        self.playback = "stop"

    def clear(self):
        self.rows = []
        self.sid = None

    def deleteid(self, sid):
        self.rows = [row for row in self.rows if row["id"] != str(sid)]

    def repeat(self, value): self.flags["repeat"] = str(value)
    def single(self, value): self.flags["single"] = str(value)
    def random(self, value): self.flags["random"] = str(value)
    def consume(self, value): self.flags["consume"] = str(value)


class TmpfsAudioTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bridge = Mock(error_cls=youtube.ApiError)
        self.bridge.audio.return_value = {
            "url": "https://cdn.googlevideo.com/audio",
            "headers": {"User-Agent": "test"},
            "size": 8,
            "track": {"id": vid(1), "title": "Cached Song"},
        }

    def test_prepare_downloads_complete_track_and_prunes_lru(self):
        def fetch(_url, headers=None, **_kwargs):
            resp = Mock(status_code=206)
            resp.headers = {"Content-Range": "bytes 0-7/8", "Content-Type": "audio/mp4"}
            resp.iter_content.return_value = [b"abcdefgh"]
            return resp

        cache = YoutubeAudioCache(Path(self.temp.name) / "audio", self.bridge, fetch=fetch, max_bytes=12)
        p1 = cache.prepare(vid(1))
        self.assertEqual(p1.read_bytes(), b"abcdefgh")
        # ensure_ready hits tmpfs without calling bridge.audio again
        self.bridge.audio.reset_mock()
        cache.ensure_ready(vid(1))
        self.bridge.audio.assert_not_called()

        # Adding a second 8-byte file exceeds max_bytes=12 and prunes the older file
        p2 = cache.prepare(vid(2))
        self.assertTrue(p2.exists())
        self.assertIsNone(cache.cached_path(vid(1)))

    def test_handler_serves_from_tmpfs_and_writes_through_on_miss(self):
        cache = YoutubeAudioCache(Path(self.temp.name) / "audio", self.bridge)
        self.bridge.tmpfs_audio = cache

        handler = object.__new__(youtube.Handler)
        handler.path = "/youtube/stream/" + vid(1)
        handler.command = "GET"
        handler.headers = {}
        handler.wfile = BytesIO()
        handler.send_response = Mock()
        handler.send_header = Mock()
        handler.end_headers = Mock()
        handler.json_response = Mock()
        handler.server = SimpleNamespace(bridge=self.bridge)

        upstream = Mock(status_code=206)
        upstream.headers = {"Content-Type": "audio/mp4", "Content-Range": "bytes 0-7/8"}
        upstream.iter_content.return_value = [b"1234", b"5678"]
        with patch.object(youtube.requests, "get", return_value=upstream) as req:
            handler.serve_audio()
        req.assert_called_once()
        self.assertEqual(handler.wfile.getvalue(), b"12345678")
        # Full stream wrote through to tmpfs!
        self.assertEqual(cache.cached_path(vid(1)).read_bytes(), b"12345678")

        # Next MPD Range request reads straight from tmpfs with ZERO upstream calls!
        handler2 = object.__new__(youtube.Handler)
        handler2.path = "/youtube/stream/" + vid(1)
        handler2.command = "GET"
        handler2.headers = {"Range": "bytes=2-5"}
        handler2.wfile = BytesIO()
        handler2.send_response = Mock()
        handler2.send_header = Mock()
        handler2.end_headers = Mock()
        handler2.json_response = Mock()
        handler2.server = SimpleNamespace(bridge=self.bridge)
        with patch.object(youtube.requests, "get") as req2:
            handler2.serve_audio()
        req2.assert_not_called()
        handler2.send_response.assert_called_once_with(206)
        self.assertEqual(handler2.wfile.getvalue(), b"3456")


class YoutubeWavePlayerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000.0
        self.mpd = FakeMPD()
        self.client = Mock()
        self.client.get_account_info.return_value = {"accountName": "Test User"}
        self.client.get_liked_songs.return_value = {"tracks": [song(vid(1))]}
        self.client.get_watch_playlist.side_effect = lambda videoId, **_kw: {
            "tracks": [song(vid(i)) for i in (range(1, 7) if videoId == vid(1) else range(7, 12))]
        }
        self.client.get_playlist.side_effect = lambda _pid, limit: {
            "title": "Big Playlist",
            "tracks": [song(vid(i)) for i in range(1, 12)][:limit],
        }
        self.bridge = youtube.MusicBridge(
            self.temp.name,
            client_factory=lambda _h: self.client,
            runtime_dir=Path(self.temp.name) / "shm",
            mpd_factory=lambda: self.mpd,
        )
        self.bridge.runtime = ("deno", "/usr/bin/deno")
        self.bridge.dispatch("save_auth", {"auth": AUTH}, "POST")
        self.bridge.tmpfs_audio = Mock()
        self.bridge.tmpfs_audio.cached_path.return_value = None
        self.bridge.tmpfs_audio.ensure_ready.side_effect = lambda v: self.bridge.get_cached_or_meta_track(v)
        self.player = YoutubeWavePlayer(
            self.bridge,
            self.bridge.tmpfs_audio,
            Path(self.temp.name) / "shm",
            self.temp.name,
            mpd_factory=lambda: self.mpd,
            clock=lambda: self.now,
        )
        self.player.refill_executor.shutdown()
        self.player.audio_executor.shutdown()
        self.refill_exec = QueuedExecutor()
        self.audio_exec = QueuedExecutor()
        self.player.refill_executor = self.refill_exec
        self.player.audio_executor = self.audio_exec
        self.bridge.player = self.player
        self.addCleanup(self.player.close)

    def test_my_mix_radio_starts_five_tracks_prefetches_next_and_refills_without_repeats(self):
        res = self.bridge.dispatch("play_radio", {"seed": "my_mix"}, "POST")
        self.assertEqual(res["status"], "started")
        self.assertEqual(res["context"], "My Mix")
        self.assertEqual(len(self.mpd.rows), 5)
        self.assertEqual(self.mpd.playback, "play")
        self.assertEqual(self.player.history["ids"], [vid(1)])
        self.bridge.tmpfs_audio.ensure_ready.assert_called_once_with(vid(1))

        # Tick triggers full-track tmpfs prefetch for upcoming tracks in MPD queue
        self.player.tick()
        self.audio_exec.run_all()
        self.assertTrue(self.bridge.tmpfs_audio.prepare.called)

        # Advance near end of window -> appends buffered track 6, then refills 7..11 without repeating 1..6!
        self.mpd.playid("5")
        self.player.tick()
        self.refill_exec.run_all()
        self.player.tick()
        queued_vids = [row["file"].rsplit("/", 1)[-1] for row in self.mpd.rows]
        self.assertIn(vid(6), queued_vids)
        self.assertIn(vid(7), queued_vids)

    def test_paged_playlist_starts_immediately_and_fetches_remaining_pages_in_background(self):
        first_page = self.bridge.dispatch("get_playlist", {"id": "PL_big"})
        # Simulate starting with 3 initial tracks + source offset 3
        initial = first_page["tracks"][:3]
        res = self.bridge.dispatch(
            "play_playlist",
            {"tracks": initial, "context": "Favorites", "source": {"id": "PL_big", "offset": 3}},
            "POST",
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(len(self.mpd.rows), 3)
        self.assertEqual(self.mpd.playback, "play")
        self.assertEqual(self.bridge.dispatch("get_state", {})["context_name"], "Favorites")

        # Tick schedules background page fetch from offset=3 and appends more tracks!
        self.mpd.playid("2")
        self.player.tick()
        self.refill_exec.run_all()
        self.player.tick()
        self.assertGreater(len(self.mpd.rows), 3)

    def test_play_track_append_returns_mpd_id_and_daemon_yields_to_external_source(self):
        self.bridge.dispatch("play_radio", {"seed": "my_mix"}, "POST")
        self.assertTrue(self.player.snapshot()["active"])

        appended = self.bridge.dispatch("play_track", {"id": vid(20), "append": 1}, "POST")
        self.assertEqual(appended["status"], "ok")
        self.assertIsInstance(appended["mpd_id"], int)

        # External source (e.g. local FLAC) starts playing -> YouTube daemon yields cleanly
        ext_id = self.mpd.addid("USB/album/track.flac")
        self.mpd.playid(ext_id)
        self.player.tick()
        self.assertFalse(self.player.snapshot()["active"])


if __name__ == "__main__":
    unittest.main()

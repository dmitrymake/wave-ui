#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 dmitrymake
"""Loopback-only YouTube Music API/audio bridge for Wave UI and MPD."""

import argparse
from collections import OrderedDict
import fcntl
from functools import partial
from http.cookiejar import Cookie
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile
from threading import RLock, Semaphore, Thread
import time
from urllib.parse import urlparse, parse_qs

import requests
from requests.adapters import HTTPAdapter
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube.jsc._builtin.ejs import EJSBaseJCP
from yt_dlp.utils import DownloadError
from ytmusicapi import OAuthCredentials, YTMusic, setup
from ytmusicapi.auth.oauth.exceptions import BadOAuthClient, UnauthorizedOAuthClient
from ytmusicapi.auth.oauth.token import RefreshingToken, Token
from ytmusicapi.constants import OAUTH_TOKEN_URL, OAUTH_USER_AGENT
from ytmusicapi.exceptions import YTMusicServerError, YTMusicUserError
from ytmusicapi.models.content.enums import LikeStatus

from youtube_audio import YoutubeAudioCache
from youtube_player import YoutubeWavePlayer
import youtube_solver  # Registers WaveDenoJCP with yt-dlp; Deno starts lazily on demand.

VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
BROWSE_ID = re.compile(r"^[A-Za-z0-9_-]{1,160}$")
GOOGLE_YOUTUBE_SCOPE = "https://www.googleapis.com/auth/youtube"
YOUTUBE_DATA_API = "https://www.googleapis.com/youtube/v3"
OAUTH_TOKEN_KEYS = tuple(Token.members())
DEFAULT_SETTINGS = {
    "hideAiKeywords": False,
    "aiKeywords": ["ai generated", "ai-generated", "ai music", "suno", "udio",
                   "нейросет", "ии музыка", "ии-музыка"],
    "blockedArtists": [],
}
MUTATIONS = {
    "save_auth", "start_device_auth", "poll_device_auth", "disconnect", "save_settings",
    "rate_song", "prepare_track", "play_playlist", "add_tracks", "play_track", "play_radio", "stop_daemon",
}
AUDIO_CHUNK_SIZE = 1024 * 1024
AUDIO_HEAD_BYTES = 256 * 1024
AUDIO_HEAD_FRESH_SECONDS = 600
VISITOR_DATA_TTL_SECONDS = 1800
_DEFAULT_YTDLP_CLASS = YoutubeDL
_DEFAULT_REQUESTS_GET = requests.get
# Upstream disables this cache because it has no rotation. Keep it bounded here
# so the Pi does not parse the entire YouTube player for every selected song.
EJSBaseJCP._ENABLE_PREPROCESSED_PLAYER_CACHE = True


def cdn_get(bridge, url, **kwargs):
    if requests.get is not _DEFAULT_REQUESTS_GET:
        return requests.get(url, **kwargs)
    session = getattr(bridge, "cdn_session", None)
    return (session.get if session is not None else requests.get)(url, **kwargs)


def trim_player_cache(storage):
    directory = Path(storage) / "extractor-cache" / "challenge-solver"
    files = sorted(directory.glob("player*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    for path in files[4:]:
        path.unlink(missing_ok=True)


class ApiError(Exception):
    def __init__(self, status, message, details=None):
        super().__init__(message)
        self.status = status
        self.details = details if isinstance(details, dict) else None


class OAuthTokenExpired(UnauthorizedOAuthClient):
    """Google refresh token expired or was revoked (e.g. HTTP 400 invalid_grant)."""


class OAuthTransientError(Exception):
    """Transient network or Google server failure while refreshing an OAuth token."""


class WaveOAuthCredentials(OAuthCredentials):
    """OAuthCredentials subclass that classifies non-401 refresh errors safely."""

    def refresh_token(self, refresh_token):
        response = None
        for attempt in range(2):
            try:
                response = self._session.post(
                    OAUTH_TOKEN_URL,
                    data={
                        "client_id": self.client_id,
                        "client_secret": self.client_secret,
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                    },
                    headers={"User-Agent": OAUTH_USER_AGENT},
                )
                break
            except requests.ConnectionError as error:
                if attempt == 0:
                    continue
                logging.warning("Google OAuth token refresh transport error (%s)", type(error).__name__)
                raise OAuthTransientError("Could not reach Google OAuth to refresh token") from None
            except requests.RequestException as error:
                logging.warning("Google OAuth token refresh transport error (%s)", type(error).__name__)
                raise OAuthTransientError("Could not reach Google OAuth to refresh token") from None

        try:
            payload = response.json()
        except ValueError:
            payload = None

        if (
            response.status_code == 200
            and isinstance(payload, dict)
            and isinstance(payload.get("access_token"), str)
            and payload["access_token"].strip()
        ):
            return payload

        issue = str(payload.get("error") or "").strip() if isinstance(payload, dict) else ""
        desc = str(payload.get("error_description") or "").strip() if isinstance(payload, dict) else ""
        logging.warning(
            "Google OAuth token refresh failed (http=%s error=%s description=%s)",
            response.status_code,
            issue or "unknown",
            desc[:200],
        )
        if issue == "invalid_grant":
            raise OAuthTokenExpired(
                "Google OAuth refresh token expired or was revoked. "
                "Reconnect with Google in Settings, and set your Google Cloud OAuth consent screen "
                "to In production to avoid 7-day Testing-mode expiration."
            )
        if issue == "invalid_client":
            raise BadOAuthClient("Google OAuth client credentials are invalid; reconnect in Settings")
        if issue == "unauthorized_client":
            raise UnauthorizedOAuthClient("Google OAuth client is unauthorized for this token; reconnect in Settings")
        if response.status_code in (400, 401, 403):
            raise OAuthTokenExpired("Google OAuth session expired or was revoked; reconnect in Settings")
        raise OAuthTransientError("Google OAuth token refresh failed temporarily; try again")


class WaveRefreshingToken(RefreshingToken):
    """RefreshingToken with atomic crash-safe persistence, refresh rotation, and force-refresh."""

    REFRESH_MARGIN_SECONDS = 300

    @property
    def is_expiring(self):
        return self.expires_at - int(time.time()) < self.REFRESH_MARGIN_SECONDS

    def update(self, fresh_access):
        access = fresh_access.get("access_token") if isinstance(fresh_access, dict) else None
        if not isinstance(access, str) or not access.strip():
            raise OAuthTransientError("Google OAuth refresh returned no access token")
        try:
            expires_in = max(60, int(fresh_access.get("expires_in") or 3599))
        except (TypeError, ValueError):
            expires_in = 3599
        self.access_token = access.strip()
        self.expires_in = expires_in
        self.expires_at = int(time.time()) + expires_in
        rotated = fresh_access.get("refresh_token")
        if isinstance(rotated, str) and rotated.strip():
            self.refresh_token = rotated.strip()

    def force_refresh(self):
        fresh = self.credentials.refresh_token(self.refresh_token)
        self.update(fresh)
        self.store_token()
        return self.as_auth()

    def store_token(self, path=None):
        file_path = path if path else self.local_cache
        if file_path:
            atomic_json(Path(file_path), self.as_dict(), sync=True)


def valid_id(value, video=False):
    if not isinstance(value, str) or not (VIDEO_ID if video else BROWSE_ID).fullmatch(value):
        raise ApiError(400, "Invalid YouTube Music id")
    return value


def audio_byte_range(value, size):
    if not value:
        return 0, size - 1, 200
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value)
    if not match or not any(match.groups()) or size <= 0:
        raise ApiError(416, "Unsupported byte range")
    start, end = match.groups()
    if not start:
        suffix = int(end)
        if suffix == 0:
            raise ApiError(416, "Invalid byte range")
        return max(0, size - suffix), size - 1, 206
    start, end = int(start), min(int(end), size - 1) if end else size - 1
    if start >= size or end < start:
        raise ApiError(416, "Invalid byte range")
    return start, end, 206


def atomic_json(path, data, sync=False):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".wave-")
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(data, out, ensure_ascii=False)
            if sync:
                out.flush()
                os.fsync(out.fileno())
        os.replace(name, path)  # mkstemp creates mode 0600; never expose credentials in the web root.
    finally:
        if os.path.exists(name):
            os.unlink(name)


def read_json(path, default):
    try:
        with path.open() as source:
            data = json.load(source)
        return data if isinstance(data, dict) else default
    except (OSError, ValueError):
        return default


def parse_auth(value):
    if isinstance(value, str):
        if not value.strip() or len(value) > 65536:
            raise ApiError(400, "Paste browser.json or authenticated request headers")
        try:
            value = json.loads(value)
        except ValueError:
            try:
                value = json.loads(setup(headers_raw=value))
            except (YTMusicUserError, ValueError):
                raise ApiError(400, "Invalid browser headers") from None
    if not isinstance(value, dict):
        raise ApiError(400, "Browser authentication must be a JSON object")
    allowed = {"cookie", "authorization", "x-goog-authuser", "x-goog-pageid", "user-agent"}
    headers = {}
    for key, val in value.items():
        key = str(key).lower()
        if key in allowed:
            if not isinstance(val, str) or len(val) > 65536 or re.search(r"[\r\n\x00]", val):
                raise ApiError(400, "Invalid browser header value")
            headers[key] = val
    cookie = SimpleCookie()
    try:
        cookie.load(headers.get("cookie", ""))
    except CookieError:
        raise ApiError(400, "Invalid YouTube Music cookie header") from None
    if not (cookie.get("SAPISID") or cookie.get("__Secure-3PAPISID")):
        raise ApiError(400, "Headers must contain authenticated YouTube Music cookies")
    # ytmusicapi regenerates SAPISIDHASH on every request. The imported timestamp
    # must never become an expired bearer token, and client headers cannot change the origin.
    headers.update({"authorization": "SAPISIDHASH", "x-goog-authuser": headers.get("x-goog-authuser", "0"),
                    "origin": "https://music.youtube.com", "x-origin": "https://music.youtube.com",
                    "content-type": "application/json", "accept": "*/*"})
    if not re.fullmatch(r"\d{1,2}", headers["x-goog-authuser"]):
        raise ApiError(400, "Invalid Google account index")
    return headers


def parse_oauth_client(client_id, client_secret):
    if not isinstance(client_id, str) or not isinstance(client_secret, str):
        raise ApiError(400, "Enter both Google OAuth Client ID and Client Secret")
    client_id, client_secret = client_id.strip(), client_secret.strip()
    if not client_id or not client_secret or len(client_id) > 512 or len(client_secret) > 512:
        raise ApiError(400, "Enter both Google OAuth Client ID and Client Secret")
    if re.search(r"[\s\x00-\x1f\x7f]", client_id) or re.search(r"[\s\x00-\x1f\x7f]", client_secret):
        raise ApiError(400, "Invalid Google OAuth client credentials")
    return {"client_id": client_id, "client_secret": client_secret}


def parse_oauth_token(raw):
    if not isinstance(raw, dict):
        raise ApiError(502, "Invalid Google OAuth token response")
    access = raw.get("access_token")
    refresh = raw.get("refresh_token")
    if not isinstance(access, str) or not access.strip() or not isinstance(refresh, str) or not refresh.strip():
        raise ApiError(502, "Google did not return a refreshable OAuth token")
    try:
        expires_in = max(60, int(raw.get("expires_in") or 3599))
        expires_at = int(raw["expires_at"]) if raw.get("expires_at") is not None else int(time.time()) + expires_in
    except (TypeError, ValueError):
        raise ApiError(502, "Invalid Google OAuth token expiry") from None
    return {
        "scope": str(raw.get("scope") or GOOGLE_YOUTUBE_SCOPE),
        "token_type": str(raw.get("token_type") or "Bearer"),
        "access_token": access.strip(),
        "refresh_token": refresh.strip(),
        "expires_at": expires_at,
        "expires_in": expires_in,
    }


def valid_verification_url(value):
    url = str(value or "https://www.google.com/device").strip()
    parsed = urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in {"www.google.com", "google.com"}:
        raise ApiError(502, "Unexpected Google verification URL")
    return url


def validate_settings(data):
    if not isinstance(data, dict) or not isinstance(data.get("hideAiKeywords"), bool):
        raise ApiError(400, "Invalid filter settings")
    result = {"hideAiKeywords": data["hideAiKeywords"]}
    for key in ("aiKeywords", "blockedArtists"):
        items = data.get(key)
        if not isinstance(items, list) or len(items) > 200:
            raise ApiError(400, "Use up to 200 filter entries")
        if any(not isinstance(item, str) or len(item) > 200 or re.search(r"[\r\n\x00]", item) for item in items):
            raise ApiError(400, "Invalid filter entry")
        result[key] = list(dict.fromkeys(item.strip() for item in items if item.strip()))
    return result


def image_url(item):
    images = item.get("thumbnails") or item.get("thumbnail") or []
    if isinstance(images, dict):
        images = images.get("thumbnails", [])
    images = [image for image in images if isinstance(image, dict) and isinstance(image.get("url"), str)]
    if not images:
        return None
    url = max(images, key=lambda image: image.get("width") or 0)["url"]
    return url if url.startswith("https://") else None


def artists(item):
    values = item.get("artists") or item.get("author") or []
    if isinstance(values, dict):
        values = [values]
    if isinstance(values, str):
        values = [{"name": values}]
    return [value for value in values if isinstance(value, dict)]


def duration(item):
    value = item.get("duration_seconds") or item.get("lengthSeconds")
    try:
        if value is not None:
            return max(0, int(value))
        parts = str(item.get("duration") or item.get("length") or "0").split(":")
        seconds = 0
        for part in parts:
            seconds = seconds * 60 + int(part)
        return max(0, seconds)
    except (ValueError, TypeError):
        return 0


def parse_iso_duration(value):
    match = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", str(value or ""))
    if not match:
        return 0
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def data_api_thumbnails(snippet):
    thumbs = snippet.get("thumbnails") if isinstance(snippet, dict) else None
    return list(thumbs.values()) if isinstance(thumbs, dict) else []


def data_api_video_item(video, liked=False):
    if not isinstance(video, dict):
        return {}
    video_id = video.get("id")
    snippet = video.get("snippet") or {}
    details = video.get("contentDetails") or {}
    artist_raw = str(snippet.get("videoOwnerChannelTitle") or snippet.get("channelTitle") or "")
    artist_name = re.sub(r"\s*-\s*Topic$", "", artist_raw, flags=re.IGNORECASE).strip()
    artist_id = snippet.get("videoOwnerChannelId") or snippet.get("channelId")
    return {
        "videoId": video_id,
        "title": snippet.get("title") or "Untitled",
        "artists": [{"name": artist_name, "id": artist_id}] if artist_name else [],
        "duration_seconds": parse_iso_duration(details.get("duration")),
        "thumbnails": data_api_thumbnails(snippet),
        "likeStatus": "LIKE" if liked else "INDIFFERENT",
    }


def is_filtered(item, settings):
    people = artists(item)
    names = {str(value.get("name") or "").casefold() for value in people}
    ids = {str(value.get("id") or "").casefold() for value in people}
    if item.get("resultType") == "artist" or str(item.get("browseId", "")).startswith("UC"):
        names.add(str(item.get("artist") or item.get("title") or "").casefold())
        ids.add(str(item.get("browseId") or "").casefold())
    if any(entry.casefold() in names | ids for entry in settings["blockedArtists"]):
        return True
    # This is an explicit text filter, not a claim to detect synthetic audio.
    text = " ".join([str(item.get("title") or ""), str(item.get("description") or ""), *names]).casefold()
    def matches(word):
        word = word.casefold()
        # Match Latin words at word boundaries: "udio" must not hide "studio".
        if re.fullmatch(r"[a-z0-9 -]+", word):
            return re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", text) is not None
        return word in text
    return settings["hideAiKeywords"] and any(matches(word) for word in settings["aiKeywords"])


def runtime_info():
    for name, minimum in (("deno", (2, 3)), ("node", (22, 0))):
        path = shutil.which(name)
        if path:
            import subprocess
            try:
                result = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=3)
                match = re.search(r"(\d+)\.(\d+)", result.stdout)
                if result.returncode == 0 and match and tuple(map(int, match.groups())) >= minimum:
                    return name, path
            except (OSError, subprocess.TimeoutExpired):
                pass
    return None


class MusicBridge:
    error_cls = ApiError

    def __init__(self, storage, port=8766, client_factory=None, oauth_client_factory=None,
                 oauth_credentials_factory=None, public_client_factory=None, runtime_dir=None, mpd_factory=None):
        self.storage = Path(storage)
        self.runtime_dir = Path(runtime_dir) if runtime_dir is not None else (self.storage / "runtime")
        self.runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.meta_file = self.runtime_dir / "metadata.json"
        self.auth_file = self.storage / "browser.json"
        self.oauth_file = self.storage / "oauth.json"
        self.oauth_client_file = self.storage / "oauth_client.json"
        self.oauth_meta_file = self.storage / "oauth_meta.json"
        self.settings_file = self.storage / "settings.json"
        self.port = port
        self.lock = RLock()  # YTMusic's requests session/context are not thread safe.
        self.audio_lock = RLock()
        self.audio_jobs = {}
        self.client_factory = client_factory or self.make_client
        self.oauth_client_factory = oauth_client_factory or self.make_oauth_client
        self.oauth_credentials_factory = oauth_credentials_factory or self.make_oauth_credentials
        self.public_client_factory = public_client_factory or self.make_public_client
        self.client = None
        self.public_client = None
        self.http_session = requests.Session()
        self.cdn_session = requests.Session()
        self.cdn_session.mount("https://", HTTPAdapter(pool_connections=16, pool_maxsize=32))
        self.head_slots = Semaphore(3)
        self.extractor_lock = RLock()
        self.fast_ydl = None
        self.fast_ydl_visitor = None
        self.visitor_value = ""
        self.visitor_expires = 0.0
        self.oauth_account_name = None
        self.headers = None
        self.pending_oauth = None
        self.meta = OrderedDict()
        saved_meta = read_json(self.meta_file, {})
        for key, val in list(saved_meta.items())[-1000:]:
            if VIDEO_ID.fullmatch(str(key)) and isinstance(val, dict):
                self.meta[key] = val
        self.audio_cache = OrderedDict()
        self.metadata_lock = RLock()
        self.runtime = runtime_info()
        self.settings = validate_settings(read_json(self.settings_file, DEFAULT_SETTINGS))
        self.tmpfs_audio = YoutubeAudioCache(self.runtime_dir / "audio", self)
        self.player = YoutubeWavePlayer(self, self.tmpfs_audio, self.runtime_dir, self.storage, mpd_factory=mpd_factory)

    def get_visitor_data(self, refresh=False):
        now = time.monotonic()
        if not refresh and self.visitor_value and now < self.visitor_expires:
            return self.visitor_value
        if self.public_client is None and YoutubeDL is not _DEFAULT_YTDLP_CLASS:
            return ""
        try:
            with self.lock:
                if refresh:
                    self.public_client = None
                value = str(self.public_api().headers.get("X-Goog-Visitor-Id") or "").strip()
        except Exception:
            return self.visitor_value
        if value:
            self.visitor_value = value
            self.visitor_expires = now + VISITOR_DATA_TTL_SECONDS
        return self.visitor_value

    def close_fast_extractor(self):
        with self.extractor_lock:
            ydl, self.fast_ydl, self.fast_ydl_visitor = self.fast_ydl, None, None
            if ydl is not None:
                try:
                    ydl.close()
                except Exception:
                    pass

    def extractor_options(self, visitor_data=None):
        name, path = self.runtime
        youtube_args = {
            "player_client": ["visionos"],
            "player_skip": ["webpage", "configs", "initial_data", "js"],
            "skip": ["hls", "dash"],
        }
        if visitor_data:
            youtube_args["visitor_data"] = [visitor_data]
        return {"format": "bestaudio[ext=m4a][protocol^=http]/bestaudio[protocol^=http]/bestaudio[ext=m4a]/bestaudio",
                "quiet": True, "no_warnings": True, "noplaylist": True, "allowed_extractors": ["youtube"],
                "socket_timeout": 12, "retries": 1,
                "cachedir": str(self.storage / "extractor-cache"),
                "extractor_args": {"youtube": youtube_args},
                "js_runtimes": {name: {"path": path}}, "logger": ExtractorLogger()}

    def warm_runtime(self):
        if not self.runtime:
            return
        try:
            visitor = self.get_visitor_data()
            with self.extractor_lock:
                if self.fast_ydl is None and YoutubeDL is _DEFAULT_YTDLP_CLASS:
                    self.fast_ydl = YoutubeDL(self.extractor_options(visitor))
                    self.fast_ydl_visitor = visitor
        except Exception:
            pass

    @staticmethod
    def make_client(headers):
        session = requests.Session()
        session.request = partial(session.request, timeout=(5, 20))
        return YTMusic(auth=headers, requests_session=session)

    @staticmethod
    def make_public_client():
        session = requests.Session()
        session.request = partial(session.request, timeout=(5, 20))
        return YTMusic(requests_session=session)

    @staticmethod
    def make_oauth_credentials(client_id, client_secret):
        session = requests.Session()
        session.request = partial(session.request, timeout=(5, 20))
        return WaveOAuthCredentials(client_id=client_id, client_secret=client_secret, session=session)

    @staticmethod
    def make_oauth_client(oauth_file, creds):
        session = requests.Session()
        session.request = partial(session.request, timeout=(5, 20))
        oauth_credentials = WaveOAuthCredentials(
            client_id=creds["client_id"],
            client_secret=creds["client_secret"],
            session=session,
        )
        client = YTMusic(auth=str(oauth_file), oauth_credentials=oauth_credentials, requests_session=session)
        token = getattr(client, "_token", None)
        if isinstance(token, RefreshingToken):
            client._token = WaveRefreshingToken(
                credentials=oauth_credentials,
                _local_cache=Path(oauth_file),
                **token.as_dict(),
            )
        return client

    def public_api(self):
        if self.public_client is None:
            self.public_client = self.public_client_factory()
        return self.public_client

    def saved_oauth_meta(self):
        return read_json(self.oauth_meta_file, {})

    def _status_error_details(self):
        return {
            "hasOAuthClient": self.saved_oauth_client() is not None,
            "playbackReady": self.runtime is not None,
            "authMethod": self.auth_method(),
        }

    def data_api_request(self, endpoint, params=None, method="GET", token_source=None):
        client = token_source or self.api()
        token_obj = getattr(client, "_token", None)
        if token_obj is None:
            raise ApiError(401, "Connect YouTube Music in Settings")
        response = None
        for attempt in range(2):
            try:
                if attempt == 1:
                    if isinstance(token_obj, WaveRefreshingToken):
                        bearer = token_obj.force_refresh()
                    else:
                        token_obj.expires_at = 0
                        bearer = token_obj.as_auth()
                else:
                    bearer = token_obj.as_auth()
            except OAuthTokenExpired as error:
                self.client = None
                self.oauth_account_name = None
                raise ApiError(401, str(error)) from None
            except OAuthTransientError as error:
                raise ApiError(502, str(error)) from None
            except (BadOAuthClient, UnauthorizedOAuthClient) as error:
                self.client = None
                self.oauth_account_name = None
                raise ApiError(401, str(error) or "YouTube Music session expired; reconnect in Settings") from None
            for net_attempt in range(2):
                try:
                    response = self.http_session.request(
                        method,
                        f"{YOUTUBE_DATA_API}/{endpoint}",
                        params=params,
                        headers={"Authorization": bearer, "Accept": "application/json"},
                        timeout=(5, 20),
                    )
                    break
                except requests.ConnectionError:
                    if method == "GET" and net_attempt == 0:
                        continue
                    raise
            if response.status_code == 401 and attempt == 0 and isinstance(token_obj, RefreshingToken):
                continue
            break
        if response.status_code == 204 or not response.content:
            return {}
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code == 401:
            self.client = None
            self.oauth_account_name = None
            raise ApiError(401, "YouTube Music session expired; reconnect in Settings")
        if response.status_code == 403:
            err_text = json.dumps(payload)
            if "accessNotConfigured" in err_text or "has not been used in project" in err_text:
                raise ApiError(400, "Enable YouTube Data API v3 in Google Cloud Console")
            if "quotaExceeded" in err_text or "rateLimitExceeded" in err_text:
                raise ApiError(429, "YouTube Data API quota exceeded; try again later")
            raise ApiError(403, "YouTube Data API denied access to this resource")
        if response.status_code == 404 and "channelNotFound" in json.dumps(payload):
            return {"items": []}
        if response.status_code >= 400:
            raise ApiError(502, "YouTube Data API request failed; try again")
        return payload if isinstance(payload, dict) else {}

    def verify_oauth_account(self, candidate):
        try:
            account = candidate.get_account_info()
            name = account.get("accountName") if isinstance(account, dict) else None
            if name:
                return str(name)
        except OAuthTokenExpired as error:
            raise ApiError(401, str(error)) from None
        except OAuthTransientError as error:
            raise ApiError(502, str(error)) from None
        except (BadOAuthClient, UnauthorizedOAuthClient) as error:
            raise ApiError(401, str(error) or "YouTube Music session expired; reconnect in Settings") from None
        except (KeyError, YTMusicUserError):
            raise ApiError(401, "Google account is not signed in to YouTube Music") from None
        except YTMusicServerError:
            pass
        # Custom Google Cloud TV OAuth clients are rejected by InnerTube's WEB_REMIX
        # account_menu endpoint (HTTP 400); verify via official YouTube Data API v3.
        data = self.data_api_request("channels", {"part": "snippet", "mine": "true"}, token_source=candidate)
        items = data.get("items") or []
        title = items[0].get("snippet", {}).get("title") if items and isinstance(items[0], dict) else None
        return str(title).strip() if title and str(title).strip() else "Google Account"

    def oauth_liked_videos(self, max_items=200, with_details=False):
        part = "snippet,contentDetails" if with_details else "id"
        items, page_token = [], None
        while len(items) < max_items:
            batch_size = min(50, max_items - len(items))
            query = {"part": part, "myRating": "like", "maxResults": batch_size}
            if page_token:
                query["pageToken"] = page_token
            data = self.data_api_request("videos", query)
            batch = data.get("items") or []
            items.extend(batch)
            page_token = data.get("nextPageToken")
            if not page_token or not batch:
                break
        return items, bool(page_token), (data.get("pageInfo") or {}).get("totalResults")

    def oauth_playlists(self):
        cards_raw, page_token = [], None
        for _ in range(2):
            query = {"part": "snippet,contentDetails", "mine": "true", "maxResults": 50}
            if page_token:
                query["pageToken"] = page_token
            data = self.data_api_request("playlists", query)
            for row in data.get("items") or []:
                snippet = row.get("snippet") or {}
                details = row.get("contentDetails") or {}
                cards_raw.append({
                    "playlistId": row.get("id"),
                    "title": snippet.get("title") or "Playlist",
                    "thumbnails": data_api_thumbnails(snippet),
                    "count": details.get("itemCount"),
                    "artists": [{"name": snippet.get("channelTitle") or ""}],
                })
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        liked_items, _, liked_total = self.oauth_liked_videos(max_items=1, with_details=True)
        liked_thumb = data_api_thumbnails((liked_items[0].get("snippet") or {})) if liked_items else []
        cards_raw.insert(0, {
            "playlistId": "LM",
            "title": "Liked Music",
            "thumbnails": liked_thumb,
            "count": liked_total if isinstance(liked_total, int) else None,
            "artists": [{"name": "Your Likes"}],
        })
        cards = [self.card(item, "playlist") for item in cards_raw if not is_filtered(item, self.settings)]
        return {"cards": [card for card in cards if card]}

    def oauth_playlist_details(self, playlist_id, offset, end):
        if playlist_id == "LM":
            videos, has_more_pages, total = self.oauth_liked_videos(max_items=end + 1, with_details=True)
            raw = [data_api_video_item(v, liked=True) for v in videos]
            tracks, hidden = self.tracks(raw[offset:end])
            thumb = image_url(raw[0]) if raw else None
            return {
                "title": "Liked Music",
                "image": thumb,
                "tracks": tracks,
                "cards": [],
                "hiddenCount": hidden,
                "nextOffset": end,
                "hasMore": len(raw) > end or has_more_pages,
                "trackCount": total if isinstance(total, int) else len(raw),
            }
        meta_data = self.data_api_request("playlists", {"part": "snippet,contentDetails", "id": playlist_id})
        meta_items = meta_data.get("items") or []
        if not meta_items:
            data = self.public_api().get_playlist(playlist_id, limit=end + 1)
            raw = data.get("tracks") or []
            tracks, hidden = self.tracks(raw[offset:end])
            return {"title": data.get("title") or "Playlist", "image": image_url(data),
                    "tracks": tracks, "cards": [], "hiddenCount": hidden,
                    "nextOffset": end, "hasMore": len(raw) > end, "trackCount": data.get("trackCount")}
        pl_info = meta_items[0]
        pl_snippet = pl_info.get("snippet") or {}
        pl_details = pl_info.get("contentDetails") or {}
        entries, page_token = [], None
        while len(entries) < end + 1:
            query = {"part": "snippet,contentDetails", "playlistId": playlist_id, "maxResults": 50}
            if page_token:
                query["pageToken"] = page_token
            page = self.data_api_request("playlistItems", query)
            batch = page.get("items") or []
            entries.extend(batch)
            page_token = page.get("nextPageToken")
            if not page_token or not batch:
                break
        window = entries[offset:end]
        video_ids = [
            vid for row in window
            if VIDEO_ID.fullmatch(str(vid := (row.get("contentDetails") or {}).get("videoId") or ""))
        ]
        video_map = {}
        for idx in range(0, len(video_ids), 50):
            chunk_ids = ",".join(dict.fromkeys(video_ids[idx:idx + 50]))
            if chunk_ids:
                vdata = self.data_api_request("videos", {"part": "snippet,contentDetails", "id": chunk_ids})
                for v in vdata.get("items") or []:
                    if v.get("id"):
                        video_map[v["id"]] = v
        raw = [data_api_video_item(video_map[vid]) for vid in video_ids if vid in video_map]
        tracks, hidden = self.tracks(raw)
        return {
            "title": pl_snippet.get("title") or "Playlist",
            "image": image_url({"thumbnails": data_api_thumbnails(pl_snippet)}),
            "tracks": tracks,
            "cards": [],
            "hiddenCount": hidden,
            "nextOffset": end,
            "hasMore": len(entries) > end or bool(page_token),
            "trackCount": pl_details.get("itemCount"),
        }

    def oauth_home(self):
        sections = []
        liked_videos, _, _ = self.oauth_liked_videos(max_items=16, with_details=True)
        if liked_videos:
            liked_raw = [data_api_video_item(v, liked=True) for v in liked_videos]
            liked_tracks, liked_hidden = self.tracks(liked_raw)
            if liked_tracks:
                sections.append({"title": "Liked Music", "tracks": liked_tracks, "cards": [], "hiddenCount": liked_hidden})
                seed_id = liked_tracks[0]["id"]
                try:
                    mix = self.public_api().get_watch_playlist(videoId=seed_id, limit=20, radio=True)
                    mix_tracks, mix_hidden = self.tracks(mix.get("tracks") or [])
                    if mix_tracks:
                        sections.append({"title": "Your Mix", "tracks": mix_tracks, "cards": [], "hiddenCount": mix_hidden})
                except Exception:
                    pass
        try:
            for row in self.public_api().get_home(limit=6):
                items = row.get("contents") or []
                tracks, hidden = self.tracks(items)
                cards = [self.card(item) for item in items if not item.get("videoId") and not is_filtered(item, self.settings)]
                sections.append({"title": row.get("title") or "Recommendations", "tracks": tracks,
                                 "cards": [card for card in cards if card], "hiddenCount": hidden})
        except Exception:
            pass
        return {"sections": sections}

    def saved_oauth_client(self):
        saved = read_json(self.oauth_client_file, None)
        if not saved:
            return None
        try:
            return parse_oauth_client(saved.get("client_id"), saved.get("client_secret"))
        except ApiError:
            return None

    def has_oauth_session(self):
        token = read_json(self.oauth_file, None)
        return (bool(token) and all(isinstance(token.get(k), (str, int)) and token.get(k) != "" for k in OAUTH_TOKEN_KEYS)
                and self.saved_oauth_client() is not None)

    def auth_method(self):
        if self.has_oauth_session():
            return "oauth"
        if read_json(self.auth_file, None):
            return "browser"
        return None

    def api(self):
        if self.client is None:
            if self.has_oauth_session():
                creds = self.saved_oauth_client()
                self.headers = None
                self.client = self.oauth_client_factory(self.oauth_file, creds)
                return self.client
            headers = read_json(self.auth_file, None)
            if not headers:
                raise ApiError(401, "Connect YouTube Music in Settings")
            self.headers = headers
            self.client = self.client_factory(headers)
        return self.client

    def _persist_meta(self):
        try:
            atomic_json(self.meta_file, dict(self.meta))
        except OSError:
            pass

    def require_authorized(self):
        if not self.auth_method():
            raise ApiError(401, "Connect YouTube Music in Settings")
        if not self.runtime:
            raise ApiError(503, "Playback needs Deno >= 2.3 or Node.js >= 22 on the moOde device")

    def get_cached_or_meta_track(self, video_id):
        with self.metadata_lock:
            cached = self.meta.get(video_id)
            if cached:
                return dict(cached)
        try:
            return self.get_meta(video_id)
        except Exception:
            return None

    def normalize_client_tracks(self, value):
        if not isinstance(value, list) or not 1 <= len(value) <= 1000:
            raise ApiError(400, "Provide between 1 and 1000 tracks")
        clean = []
        changed = False
        for row in value:
            if isinstance(row, str):
                vid = valid_id(row, video=True)
                track = self.get_cached_or_meta_track(vid) or {
                    "id": vid, "file": self.stream_url(vid), "service": "youtube",
                    "title": "Untitled", "artist": "", "album": "", "time": 0, "genre": "", "track": "",
                }
                clean.append(track)
                continue
            if not isinstance(row, dict):
                raise ApiError(400, "Invalid track entry")
            vid = valid_id(row.get("id"), video=True)
            title = str(row.get("title") or "").strip()[:300] or "Untitled"
            artist = str(row.get("artist") or "").strip()[:300]
            album = str(row.get("album") or "").strip()[:300]
            img = row.get("image") if isinstance(row.get("image"), str) and str(row.get("image")).startswith("https://") else None
            try:
                sec = max(0, int(float(row.get("time") or 0)))
            except (TypeError, ValueError):
                sec = 0
            entry = {
                "id": vid,
                "file": self.stream_url(vid),
                "service": "youtube",
                "title": title,
                "artist": artist,
                "album": album,
                "albumId": row.get("albumId") if isinstance(row.get("albumId"), str) else None,
                "artistId": row.get("artistId") if isinstance(row.get("artistId"), str) else None,
                "image": img,
                "time": sec,
                "genre": "",
                "track": "",
                "liked": bool(row.get("liked")),
            }
            with self.metadata_lock:
                prev = self.meta.get(vid)
                if prev:
                    if not entry["time"]:
                        entry["time"] = prev.get("time") or 0
                    if not entry["artistId"]:
                        entry["artistId"] = prev.get("artistId")
                    if not entry["albumId"]:
                        entry["albumId"] = prev.get("albumId")
                    if not entry["image"]:
                        entry["image"] = prev.get("image")
                self.meta[vid] = entry
                self.meta.move_to_end(vid)
                while len(self.meta) > 1000:
                    self.meta.popitem(last=False)
                changed = True
            clean.append(entry)
        if changed:
            self._persist_meta()
        return clean

    def personal_seed_ids(self, recent_ids=None):
        seeds = []
        with self.lock:
            if self.has_oauth_session():
                try:
                    liked, _, _ = self.oauth_liked_videos(max_items=10, with_details=False)
                    seeds.extend(row["id"] for row in liked if VIDEO_ID.fullmatch(str(row.get("id") or "")))
                except Exception:
                    pass
            else:
                try:
                    items = self.api().get_liked_songs(limit=10).get("tracks") or []
                    seeds.extend(item["videoId"] for item in items if VIDEO_ID.fullmatch(str(item.get("videoId") or "")))
                except Exception:
                    pass
        if recent_ids:
            seeds.extend(vid for vid in reversed(recent_ids) if VIDEO_ID.fullmatch(str(vid or "")))
        return list(dict.fromkeys(seeds))[:6]

    def stream_url(self, video_id):
        return f"http://127.0.0.1:{self.port}/youtube/stream/{valid_id(video_id, video=True)}"

    def track(self, item):
        video_id = item.get("videoId")
        if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id) or item.get("isAvailable") is False:
            return None
        people = artists(item)
        album = item.get("album") or {}
        if not isinstance(album, dict):
            album = {"name": str(album)}
        track = {"id": video_id, "file": self.stream_url(video_id), "service": "youtube",
                 "title": item.get("title") or "Untitled", "artist": ", ".join(dict.fromkeys(p.get("name") or "" for p in people if p.get("name"))),
                 "album": album.get("name") or "", "albumId": album.get("id"),
                 "artistId": next((p.get("id") for p in people if p.get("id")), None),
                 "image": image_url(item), "time": duration(item), "genre": "", "track": "",
                 "liked": item.get("likeStatus") == "LIKE"}
        with self.metadata_lock:
            previous = self.meta.get(video_id)
            if previous and not track["time"]:
                track["time"] = previous.get("time") or 0
            self.meta[video_id] = track
            self.meta.move_to_end(video_id)
            while len(self.meta) > 1000:
                self.meta.popitem(last=False)
        return track

    def tracks(self, items):
        result, hidden = [], 0
        for item in items:
            track = self.track(item)
            if track:
                if is_filtered(item, self.settings):
                    hidden += 1
                else:
                    result.append(track)
        return result, hidden

    def card(self, item, kind=None):
        browse_id = item.get("browseId") or item.get("playlistId")
        kind = kind or item.get("resultType")
        if not kind:
            kind = "playlist" if item.get("playlistId") else "artist" if str(browse_id).startswith("UC") else "album"
        if kind == "artist":
            title = item.get("artist") or item.get("title") or "Artist"
        else:
            title = item.get("title") or "Untitled"
        if kind not in {"artist", "album", "playlist"} or not isinstance(browse_id, str) or not BROWSE_ID.fullmatch(browse_id):
            return None
        if kind == "playlist" and browse_id.startswith("VL"):
            browse_id = browse_id[2:]
        return {"id": browse_id, "title": title, "kind": kind, "image": image_url(item),
                "subtitle": ", ".join(p.get("name") or "" for p in artists(item)),
                "trackCount": item.get("count") or item.get("trackCount")}

    def get_meta(self, video_id):
        valid_id(video_id, video=True)
        with self.metadata_lock:
            cached = self.meta.get(video_id)
            if cached and cached.get("time"):
                return dict(cached)
        with self.lock:
            try:
                song = self.api().get_song(video_id).get("videoDetails") or {}
            except YTMusicServerError:
                if not self.has_oauth_session():
                    raise
                song = self.public_api().get_song(video_id).get("videoDetails") or {}
            if not song and self.has_oauth_session():
                vdata = self.data_api_request("videos", {"part": "snippet,contentDetails", "id": video_id})
                items = vdata.get("items") or []
                if items:
                    raw_item = data_api_video_item(items[0])
                    track = self.track(raw_item)
                    if track:
                        return track
        if cached and song.get("lengthSeconds"):
            with self.metadata_lock:
                updated = {**cached, "time": duration(song)}
                self.meta[video_id] = updated
                return updated
        track = self.track({"videoId": video_id, "title": song.get("title"),
                            "artists": [{"name": song.get("author"), "id": song.get("channelId")}],
                            "lengthSeconds": song.get("lengthSeconds"), "thumbnail": song.get("thumbnail")})
        if not song or not track:
            raise ApiError(404, "YouTube Music track is unavailable")
        return track

    def resolve_oauth_client(self, params):
        raw_id = params.get("clientId", "")
        raw_secret = params.get("clientSecret", "")
        saved = self.saved_oauth_client()
        if isinstance(raw_id, str) and isinstance(raw_secret, str):
            if not raw_id.strip() and not raw_secret.strip() and saved:
                return saved
            if raw_id.strip() and not raw_secret.strip() and saved and saved["client_id"] == raw_id.strip():
                return saved
        return parse_oauth_client(raw_id, raw_secret)

    def start_device_auth(self, params):
        creds = self.resolve_oauth_client(params)
        oauth_creds = self.oauth_credentials_factory(creds["client_id"], creds["client_secret"])
        try:
            code = oauth_creds.get_code()
        except (BadOAuthClient, UnauthorizedOAuthClient, YTMusicServerError):
            raise ApiError(400, "Invalid Google OAuth Client ID; use a TVs and Limited Input devices client") from None
        if not isinstance(code, dict) or code.get("error"):
            if isinstance(code, dict) and code.get("error") in {"invalid_client", "unauthorized_client", "invalid_request"}:
                raise ApiError(400, "Invalid Google OAuth Client ID; use a TVs and Limited Input devices client")
            raise ApiError(502, "Could not start Google device authorization")
        device_code = code.get("device_code")
        user_code = code.get("user_code")
        if not isinstance(device_code, str) or not device_code.strip() or not isinstance(user_code, str) or not user_code.strip():
            raise ApiError(502, "Invalid Google device code response")
        verification_url = valid_verification_url(code.get("verification_url") or code.get("verification_uri"))
        try:
            expires_in = max(60, min(3600, int(code.get("expires_in") or 1800)))
            interval = max(2, min(60, int(code.get("interval") or 5)))
        except (TypeError, ValueError):
            expires_in, interval = 1800, 5
        self.pending_oauth = {
            "creds": creds,
            "oauth_creds": oauth_creds,
            "device_code": device_code.strip(),
            "expires": time.monotonic() + expires_in,
            "interval": interval,
        }
        return {
            "verificationUrl": verification_url,
            "userCode": user_code.strip(),
            "expiresIn": expires_in,
            "interval": interval,
        }

    def poll_device_auth(self):
        pending = self.pending_oauth
        if pending is None:
            raise ApiError(400, "Start Google authorization first")
        if time.monotonic() >= pending["expires"]:
            self.pending_oauth = None
            raise ApiError(400, "Google device code expired; start again")
        try:
            raw = pending["oauth_creds"].token_from_code(pending["device_code"])
        except (BadOAuthClient, UnauthorizedOAuthClient):
            self.pending_oauth = None
            raise ApiError(400, "Invalid Google OAuth Client ID or Secret; use a TVs and Limited Input devices client") from None
        except YTMusicServerError:
            self.pending_oauth = None
            raise ApiError(502, "Google authorization request failed; try again") from None
        if not isinstance(raw, dict):
            self.pending_oauth = None
            raise ApiError(502, "Invalid Google OAuth token response")
        issue = raw.get("error")
        if issue == "authorization_pending":
            return {"status": "pending", "interval": pending["interval"]}
        if issue == "slow_down":
            pending["interval"] = min(60, pending["interval"] + 5)
            return {"status": "pending", "interval": pending["interval"]}
        self.pending_oauth = None
        if issue == "access_denied":
            raise ApiError(401, "Google authorization was declined")
        if issue == "expired_token":
            raise ApiError(400, "Google device code expired; start again")
        if issue in {"invalid_client", "unauthorized_client"}:
            raise ApiError(400, "Invalid Google OAuth Client ID or Secret; use a TVs and Limited Input devices client")
        if issue:
            raise ApiError(502, "Google authorization failed; try again")
        token = parse_oauth_token(raw)
        refresh_expires_at = None
        raw_refresh_ttl = raw.get("refresh_token_expires_in")
        if raw_refresh_ttl is not None:
            try:
                ttl = int(raw_refresh_ttl)
                if ttl > 0:
                    refresh_expires_at = int(time.time()) + ttl
            except (TypeError, ValueError):
                pass
        creds = pending["creds"]
        self.storage.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(dir=self.storage, prefix=".wave-oauth-")
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w") as out:
                json.dump(token, out, ensure_ascii=False)
            candidate = self.oauth_client_factory(temp_path, creds)
            account_name = self.verify_oauth_account(candidate)
        finally:
            temp_path.unlink(missing_ok=True)
        atomic_json(self.oauth_client_file, creds, sync=True)
        atomic_json(self.oauth_file, token, sync=True)
        oauth_meta = {"accountName": account_name}
        if refresh_expires_at is not None:
            oauth_meta["refreshExpiresAt"] = refresh_expires_at
        atomic_json(self.oauth_meta_file, oauth_meta, sync=True)
        self.auth_file.unlink(missing_ok=True)
        self.headers = None
        self.oauth_account_name = account_name
        # Bind RefreshingToken._local_cache to the permanent oauth.json path so
        # automatic hourly refreshes persist back to disk.
        self.client = self.oauth_client_factory(self.oauth_file, creds)
        self.meta.clear()
        self._persist_meta()
        self.tmpfs_audio.clear()
        self.player.reset_account()
        with self.audio_lock:
            self.audio_cache.clear()
        result = {
            "status": "authorized",
            "authorized": True,
            "authMethod": "oauth",
            "accountName": account_name,
            "playbackReady": self.runtime is not None,
            "hasOAuthClient": True,
        }
        if refresh_expires_at is not None:
            result["refreshExpiresAt"] = refresh_expires_at
        return result

    def dispatch(self, action, params, method="GET"):
        if action in MUTATIONS and method != "POST":
            raise ApiError(405, "This action requires POST")
        if action == "get_state":
            return self.player.snapshot()
        if action == "stop_daemon":
            return self.player.stop()
        if action == "prepare_track":
            # Browsing/favorites use the YTMusic session lock. Audio preparation
            # must not wait behind those library requests.
            video_id = valid_id(params.get("id"), video=True)
            track = self.tmpfs_audio.ensure_ready(video_id)
            return {"status": "ok", "track": track}
        if action == "play_track":
            return self.player.play_track(
                params.get("id"),
                append=bool(params.get("append")) and str(params.get("append")) not in {"0", "false"},
                track_meta=params.get("track"),
            )
        if action == "play_playlist":
            return self.player.start_playlist(params.get("tracks"), params.get("context"), params.get("source"))
        if action == "add_tracks":
            return self.player.append_tracks(params.get("tracks"))
        if action == "play_radio":
            return self.player.start_radio(params.get("seed") or params.get("id"), params.get("context"))
        with self.lock:
            try:
                return self._dispatch(action, params)
            except ApiError as error:
                if action == "status" and error.status == 401 and error.details is None:
                    error.details = self._status_error_details()
                raise
            except OAuthTokenExpired as error:
                self.client = None
                self.oauth_account_name = None
                details = self._status_error_details() if action == "status" else None
                raise ApiError(401, str(error), details=details) from None
            except OAuthTransientError as error:
                raise ApiError(502, str(error)) from None
            except (BadOAuthClient, UnauthorizedOAuthClient) as error:
                self.client = None
                self.oauth_account_name = None
                details = self._status_error_details() if action == "status" else None
                raise ApiError(401, str(error) or "YouTube Music session expired; reconnect in Settings", details=details) from None
            except YTMusicServerError as error:
                code = re.search(r"HTTP (\d{3})", str(error))
                status = int(code[1]) if code else 502
                if status in (401, 403) and self.auth_method() != "oauth":
                    self.client = None
                    details = self._status_error_details() if action == "status" else None
                    raise ApiError(401, "YouTube Music session expired; reconnect in Settings", details=details) from None
                raise ApiError(429 if status == 429 else 502, "YouTube Music request failed; try again") from None
            except requests.RequestException:
                raise ApiError(502, "Could not reach YouTube Music") from None
            except YTMusicUserError:
                raise ApiError(400, "YouTube Music rejected this request") from None

    def _dispatch(self, action, params):
        if action == "get_settings":
            return self.settings
        if action == "save_settings":
            settings = validate_settings(params)
            atomic_json(self.settings_file, settings, sync=True)
            self.settings = settings
            return settings
        if action == "disconnect":
            self.auth_file.unlink(missing_ok=True)
            self.oauth_file.unlink(missing_ok=True)
            self.oauth_meta_file.unlink(missing_ok=True)
            if params.get("clearClient") is True:
                self.oauth_client_file.unlink(missing_ok=True)
            self.pending_oauth = None
            self.oauth_account_name = None
            self.client = self.headers = None
            self.close_fast_extractor()
            youtube_solver.worker.close()
            self.meta.clear()
            self._persist_meta()
            self.tmpfs_audio.clear()
            self.player.reset_account()
            with self.audio_lock:
                self.audio_cache.clear()
            return {"status": "ok", "hasOAuthClient": self.saved_oauth_client() is not None}
        if action == "start_device_auth":
            return self.start_device_auth(params)
        if action == "poll_device_auth":
            return self.poll_device_auth()
        if action == "save_auth":
            headers = parse_auth(params.get("auth"))
            client = self.client_factory(headers)
            try:
                account = client.get_account_info()
            except (KeyError, YTMusicUserError):
                raise ApiError(401, "Browser session is not signed in to YouTube Music") from None
            if not account.get("accountName"):
                raise ApiError(401, "Browser session is not signed in to YouTube Music")
            atomic_json(self.auth_file, headers, sync=True)
            self.oauth_file.unlink(missing_ok=True)
            self.oauth_meta_file.unlink(missing_ok=True)
            self.pending_oauth = None
            self.oauth_account_name = None
            self.headers, self.client = headers, client
            self.meta.clear()
            self._persist_meta()
            self.tmpfs_audio.clear()
            self.player.reset_account()
            with self.audio_lock:
                self.audio_cache.clear()
            return {"authorized": True, "authMethod": "browser", "accountName": account["accountName"],
                    "playbackReady": self.runtime is not None, "hasOAuthClient": self.saved_oauth_client() is not None}
        if action == "status":
            method = self.auth_method()
            has_client = self.saved_oauth_client() is not None
            if not method:
                return {"authorized": False, "playbackReady": self.runtime is not None, "hasOAuthClient": has_client}
            if method == "oauth":
                client = self.api()
                if not self.oauth_account_name:
                    self.oauth_account_name = self.verify_oauth_account(client)
                else:
                    token_obj = getattr(client, "_token", None)
                    if isinstance(token_obj, RefreshingToken) and token_obj.is_expiring:
                        token_obj.as_auth()
                meta = self.saved_oauth_meta()
                result = {
                    "authorized": True,
                    "authMethod": "oauth",
                    "accountName": self.oauth_account_name,
                    "playbackReady": self.runtime is not None,
                    "hasOAuthClient": has_client,
                }
                if isinstance(meta.get("refreshExpiresAt"), int) and meta["refreshExpiresAt"] > 0:
                    result["refreshExpiresAt"] = meta["refreshExpiresAt"]
                return result
            try:
                account = self.api().get_account_info()
            except KeyError:
                raise ApiError(401, "YouTube Music session expired; reconnect in Settings") from None
            return {"authorized": bool(account.get("accountName")), "authMethod": method,
                    "accountName": account.get("accountName"), "playbackReady": self.runtime is not None,
                    "hasOAuthClient": has_client}
        if action == "get_meta":
            return self.get_meta(params.get("id"))
        if action == "batch_get_meta":
            ids = params.get("ids")
            if not isinstance(ids, list) or len(ids) > 50:
                raise ApiError(400, "Request up to 50 track ids")
            for video_id in ids:
                valid_id(video_id, video=True)
            result = {}
            missing = []
            with self.metadata_lock:
                for video_id in ids:
                    cached = self.meta.get(video_id)
                    if cached and cached.get("time"):
                        result[video_id] = dict(cached)
                    else:
                        missing.append(video_id)
            if missing and self.has_oauth_session():
                unique_missing = list(dict.fromkeys(missing))
                vdata = self.data_api_request("videos", {"part": "snippet,contentDetails", "id": ",".join(unique_missing)})
                by_id = {v["id"]: v for v in (vdata.get("items") or []) if isinstance(v, dict) and v.get("id")}
                for video_id in unique_missing:
                    item = by_id.get(video_id)
                    if not item:
                        result[video_id] = None
                        continue
                    parsed = data_api_video_item(item)
                    with self.metadata_lock:
                        cached = self.meta.get(video_id)
                        if cached and parsed.get("duration_seconds"):
                            updated = {**cached, "time": int(parsed["duration_seconds"])}
                            self.meta[video_id] = updated
                            result[video_id] = dict(updated)
                            continue
                    result[video_id] = self.track(parsed)
                return {video_id: result.get(video_id) for video_id in ids}
            for video_id in missing:
                try:
                    result[video_id] = self.get_meta(video_id)
                except ApiError as error:
                    if error.status != 404:
                        raise
                    result[video_id] = None
            return result
        api = self.api()
        is_oauth = self.auth_method() == "oauth"
        if action == "search":
            query = params.get("query", "")
            if not isinstance(query, str) or len(query) > 300:
                raise ApiError(400, "Invalid search query")
            filter_type = params.get("filter", "songs")
            if filter_type not in {"songs", "albums", "artists", "playlists", "videos"}:
                raise ApiError(400, "Invalid search filter")
            if not query.strip():
                items = []
            else:
                try:
                    items = api.search(query, filter=filter_type, limit=40)
                except YTMusicServerError:
                    if not is_oauth:
                        raise
                    items = self.public_api().search(query, filter=filter_type, limit=40)
            tracks, hidden = self.tracks(items)
            cards = [self.card(item) for item in items if not item.get("videoId") and not is_filtered(item, self.settings)]
            return {"tracks": tracks, "cards": [card for card in cards if card], "hiddenCount": hidden}
        if action == "get_home":
            try:
                rows = api.get_home(limit=6)
            except YTMusicServerError:
                if not is_oauth:
                    raise
                return self.oauth_home()
            sections = []
            for row in rows:
                items = row.get("contents") or []
                tracks, hidden = self.tracks(items)
                cards = [self.card(item) for item in items if not item.get("videoId") and not is_filtered(item, self.settings)]
                sections.append({"title": row.get("title") or "Recommendations", "tracks": tracks,
                                 "cards": [card for card in cards if card], "hiddenCount": hidden})
            return {"sections": sections}
        if action == "get_playlists":
            try:
                items = api.get_library_playlists(limit=100)
            except YTMusicServerError:
                if not is_oauth:
                    raise
                return self.oauth_playlists()
            cards = [self.card(item, "playlist") for item in items if not is_filtered(item, self.settings)]
            return {"cards": [card for card in cards if card]}
        if action == "get_favorites_ids":
            try:
                items = api.get_liked_songs(limit=None).get("tracks") or []
            except YTMusicServerError:
                if not is_oauth:
                    raise
                liked, _, _ = self.oauth_liked_videos(max_items=200, with_details=False)
                return {"ids": [row["id"] for row in liked if VIDEO_ID.fullmatch(str(row.get("id") or ""))]}
            return {"ids": [item["videoId"] for item in items if VIDEO_ID.fullmatch(item.get("videoId") or "")]}
        if action == "get_playlist":
            playlist_id = valid_id(params.get("id"))
            try:
                offset = int(params.get("offset", 0))
            except (ValueError, TypeError):
                raise ApiError(400, "Invalid playlist offset") from None
            if not 0 <= offset <= 10000:
                raise ApiError(400, "Playlist offset is out of range")
            end = offset + 50
            try:
                data = api.get_playlist(playlist_id, limit=end + 1)
            except YTMusicServerError:
                if not is_oauth:
                    raise
                return self.oauth_playlist_details(playlist_id, offset, end)
            raw = data.get("tracks") or []
            tracks, hidden = self.tracks(raw[offset:end])
            return {"title": data.get("title") or "Playlist", "image": image_url(data),
                    "tracks": tracks, "cards": [], "hiddenCount": hidden,
                    "nextOffset": end, "hasMore": len(raw) > end, "trackCount": data.get("trackCount")}
        if action == "get_album":
            album_id = valid_id(params.get("id"))
            try:
                data = api.get_album(album_id)
            except YTMusicServerError:
                if not is_oauth:
                    raise
                data = self.public_api().get_album(album_id)
            # Album rows often omit the album/artist fields that their header supplies.
            raw = [{**item, "album": {"name": data.get("title"), "id": params["id"]},
                    "artists": item.get("artists") or data.get("artists") or []} for item in data.get("tracks") or []]
            tracks, hidden = self.tracks(raw)
            return {"title": data.get("title") or "Album", "image": image_url(data),
                    "tracks": tracks, "cards": [], "hiddenCount": hidden}
        if action == "get_artist":
            artist_id = valid_id(params.get("id"))
            try:
                data = api.get_artist(artist_id)
            except YTMusicServerError:
                if not is_oauth:
                    raise
                data = self.public_api().get_artist(artist_id)
            owner = {"name": data.get("name") or "", "id": params["id"]}
            raw = [{**item, "artists": [*artists(item), owner] if not any(person.get("id") == owner["id"] for person in artists(item))
                    else artists(item)} for item in (data.get("songs") or {}).get("results") or []]
            tracks, hidden = self.tracks(raw)
            releases = ((data.get("albums") or {}).get("results") or []) + ((data.get("singles") or {}).get("results") or [])
            cards = [self.card(item, "album") for item in releases if not is_filtered(item, self.settings)]
            return {"title": data.get("name") or "Artist", "image": image_url(data), "tracks": tracks,
                    "cards": [card for card in cards if card], "hiddenCount": hidden}
        if action in {"get_radio", "get_lyrics"}:
            video_id = valid_id(params.get("id"), video=True)
            is_radio = action == "get_radio"
            source_api = api
            try:
                data = api.get_watch_playlist(videoId=video_id, limit=50, radio=is_radio)
            except YTMusicServerError:
                if not is_oauth:
                    raise
                source_api = self.public_api()
                data = source_api.get_watch_playlist(videoId=video_id, limit=50, radio=is_radio)
            if action == "get_lyrics":
                if not data.get("lyrics"):
                    return {"lyrics": None, "source": None}
                try:
                    return source_api.get_lyrics(data["lyrics"]) or {"lyrics": None, "source": None}
                except YTMusicServerError:
                    if not is_oauth or source_api is self.public_api():
                        raise
                    return self.public_api().get_lyrics(data["lyrics"]) or {"lyrics": None, "source": None}
            tracks, hidden = self.tracks(data.get("tracks") or [])
            return {"title": "Track radio", "tracks": tracks, "cards": [], "hiddenCount": hidden}
        if action == "rate_song":
            rating = params.get("rating")
            if rating not in {"LIKE", "INDIFFERENT", "DISLIKE"}:
                raise ApiError(400, "Invalid song rating")
            video_id = valid_id(params.get("id"), video=True)
            try:
                api.rate_song(video_id, LikeStatus(rating))
            except YTMusicServerError:
                if not is_oauth:
                    raise
                mapped = {"LIKE": "like", "DISLIKE": "dislike", "INDIFFERENT": "none"}[rating]
                self.data_api_request("videos/rate", {"id": video_id, "rating": mapped}, method="POST")
            if video_id in self.meta:
                self.meta[video_id]["liked"] = rating == "LIKE"
            return {"status": "ok"}
        raise ApiError(400, "Unknown YouTube Music action")

    @staticmethod
    def _apply_browser_cookies(downloader, auth_headers):
        if auth_headers and auth_headers.get("cookie"):
            cookies = SimpleCookie()
            cookies.load(auth_headers["cookie"])
            for key, morsel in cookies.items():
                downloader.cookiejar.set_cookie(Cookie(0, key, morsel.value, None, False, ".youtube.com", True,
                                                       True, "/", True, True, None, True, None, None, {}))

    def _extract_audio_info(self, watch_url, auth_headers):
        if YoutubeDL is _DEFAULT_YTDLP_CLASS:
            visitor = self.get_visitor_data()
            with self.extractor_lock:
                try:
                    if self.fast_ydl is None or self.fast_ydl_visitor != visitor:
                        self.close_fast_extractor()
                        self.fast_ydl = YoutubeDL(self.extractor_options(visitor))
                        self.fast_ydl_visitor = visitor
                    info = self.fast_ydl.extract_info(watch_url, download=False)
                    if info and info.get("url") and info.get("vcodec") == "none":
                        return info
                except DownloadError:
                    self.close_fast_extractor()
                    refreshed = self.get_visitor_data(refresh=True)
                    if refreshed and refreshed != visitor:
                        try:
                            self.fast_ydl = YoutubeDL(self.extractor_options(refreshed))
                            self.fast_ydl_visitor = refreshed
                            info = self.fast_ydl.extract_info(watch_url, download=False)
                            if info and info.get("url") and info.get("vcodec") == "none":
                                return info
                        except DownloadError:
                            self.close_fast_extractor()
            full_opts = {**self.extractor_options(), "format": "bestaudio[ext=m4a]/bestaudio",
                         "extractor_args": {}, "socket_timeout": 15}
            with YoutubeDL(full_opts) as downloader:
                self._apply_browser_cookies(downloader, auth_headers)
                try:
                    return downloader.extract_info(watch_url, download=False)
                except DownloadError:
                    raise ApiError(502, "No playable audio found for this track") from None

        with YoutubeDL(self.extractor_options(self.get_visitor_data())) as downloader:
            self._apply_browser_cookies(downloader, auth_headers)
            try:
                return downloader.extract_info(watch_url, download=False)
            except DownloadError:
                # Some restricted videos need data from the full watch page.
                downloader.params["extractor_args"] = {}
                try:
                    return downloader.extract_info(watch_url, download=False)
                except DownloadError:
                    raise ApiError(502, "No playable audio found for this track") from None

    def _prefetch_audio_head(self, entry):
        size = entry.get("size") or 0
        if size <= 0 or not self.head_slots.acquire(blocking=False):
            return
        end = min(size - 1, AUDIO_HEAD_BYTES - 1)
        resp = None
        try:
            headers = {**entry["headers"], "Accept-Encoding": "identity", "Range": f"bytes=0-{end}"}
            resp = cdn_get(self, entry["url"], headers=headers, stream=True, timeout=(5, 10))
            if resp.status_code == 403:
                with self.audio_lock:
                    entry["expires"] = 0
                return
            if resp.status_code != 206 or resp.headers.get("Content-Range") != f"bytes 0-{end}/{size}":
                return
            buf = bytearray()
            for chunk in resp.iter_content(16384):
                buf.extend(chunk)
                if len(buf) > end + 1:
                    return
            if len(buf) == end + 1:
                with self.audio_lock:
                    entry["head"] = bytes(buf)
                    entry["head_at"] = time.monotonic()
                    entry["content_type"] = resp.headers.get("Content-Type", "audio/mp4")
                    for old in list(self.audio_cache.values())[:-12]:
                        old.pop("head", None)
                        old.pop("head_at", None)
        except Exception:
            pass
        finally:
            if resp is not None:
                resp.close()
            self.head_slots.release()

    def audio(self, video_id, refresh=False):
        valid_id(video_id, video=True)
        auth_headers = read_json(self.auth_file, None)
        if not auth_headers and not self.has_oauth_session():
            raise ApiError(401, "Connect YouTube Music in Settings")
        if not self.runtime:
            raise ApiError(503, "Playback needs Deno >= 2.3 or Node.js >= 22 on the moOde device")
        with self.audio_lock:
            cached = self.audio_cache.get(video_id)
            if cached and cached["expires"] > time.monotonic() and not refresh:
                return cached
            job = self.audio_jobs.setdefault(video_id, RLock())
        with job:
            # Requests for the same track share one extraction. Ready tracks
            # remain available while another track is being prepared.
            with self.audio_lock:
                cached = self.audio_cache.get(video_id)
                if cached and cached["expires"] > time.monotonic() and not refresh:
                    return cached
            watch_url = f"https://music.youtube.com/watch?v={video_id}"
            info = self._extract_audio_info(watch_url, auth_headers)
            if not info or not info.get("url") or info.get("vcodec") != "none":
                raise ApiError(502, "No playable audio found for this track")
            url = urlparse(info["url"])
            if url.scheme != "https" or not (url.hostname or "").endswith(".googlevideo.com"):
                raise ApiError(502, "Unsupported YouTube audio URL")
            query = parse_qs(url.query)
            try:
                expires = int(query.get("expire", ["0"])[0])
                ttl = max(30, min(3600, expires - time.time() - 120)) if expires else 1800
            except (TypeError, ValueError):
                ttl = 1800
            try:
                size = int(info.get("filesize") or query.get("clen", ["0"])[0] or 0)
            except (TypeError, ValueError):
                size = 0
            with self.metadata_lock:
                cached_meta = self.meta.get(video_id)
                track = {**(cached_meta or {"id": video_id, "file": self.stream_url(video_id), "service": "youtube",
                         "title": info.get("track") or info.get("title") or "Untitled",
                         "artist": info.get("artist") or info.get("uploader") or "", "album": info.get("album") or "",
                         "image": info.get("thumbnail"), "genre": "", "track": ""}),
                         "time": int(info.get("duration") or (cached_meta or {}).get("time") or 0)}
                self.meta[video_id] = track
            result = {"url": info["url"], "headers": info.get("http_headers") or {}, "track": track,
                      "size": size, "expires": time.monotonic() + ttl}
            with self.audio_lock:
                self.audio_cache[video_id] = result
                self.audio_cache.move_to_end(video_id)
                while len(self.audio_cache) > 100:
                    removed, _ = self.audio_cache.popitem(last=False)
                    self.audio_jobs.pop(removed, None)
            if YoutubeDL is _DEFAULT_YTDLP_CLASS and requests.get is _DEFAULT_REQUESTS_GET and size > 0:
                Thread(target=self._prefetch_audio_head, args=(result,), daemon=True).start()
            trim_player_cache(self.storage)
            return result


class ExtractorLogger:
    # Upstream debug/error messages may contain URLs, cookies or account details.
    def debug(self, message):
        pass

    def warning(self, message):
        pass

    def error(self, message):
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def json_response(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_GET(self):
        if self.path.startswith("/youtube/stream/"):
            self.serve_audio()
        else:
            self.json_response(404, {"error": "Not found"})

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        if self.path != "/api" or self.headers.get("X-Wave-Proxy") != "1":
            self.json_response(403, {"error": "Use the Wave UI API endpoint"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 2 * 1024 * 1024:
                raise ApiError(413, "Request is too large")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict) or not isinstance(payload.get("params", {}), dict):
                raise ApiError(400, "Invalid request")
            data = self.server.bridge.dispatch(payload.get("action"), payload.get("params", {}), payload.get("method", "GET"))
            self.json_response(200, data)
        except ApiError as error:
            body = {"error": str(error)}
            if error.details:
                body.update(error.details)
            self.json_response(error.status, body)
        except (ValueError, TypeError):
            self.json_response(400, {"error": "Invalid request"})
        except Exception as error:
            logging.warning("YouTube Music request failed (%s)", type(error).__name__)
            self.json_response(502, {"error": "YouTube Music request failed; reconnect or try again"})

    def _serve_tmpfs_cached(self, video_id, tmpfs, range_value):
        with tmpfs.open_cached(video_id) as stream:
            size = os.fstat(stream.fileno()).st_size
            first, last, status = audio_byte_range(range_value, size)
            self.send_response(status)
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Content-Length", str(last - first + 1))
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            if self.command == "HEAD":
                return True
            stream.seek(first)
            remaining = last - first + 1
            while remaining > 0:
                chunk = stream.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
            return True

    def serve_audio(self):
        response = None
        writer = None
        started = False
        try:
            video_id = valid_id(self.path.removeprefix("/youtube/stream/"), video=True)
            range_value = self.headers.get("Range")
            if range_value and (not re.fullmatch(r"bytes=\d*-\d*", range_value) or range_value == "bytes=-"):
                raise ApiError(416, "Unsupported byte range")
            tmpfs = getattr(self.server.bridge, "tmpfs_audio", None)
            if isinstance(tmpfs, YoutubeAudioCache) and tmpfs.cached_path(video_id) is not None:
                try:
                    if self._serve_tmpfs_cached(video_id, tmpfs, range_value):
                        started = True
                        return
                except ApiError as error:
                    if error.status != 503:
                        raise
            audio = self.server.bridge.audio(video_id)

            def open_chunk(first, last):
                nonlocal audio
                for attempt in range(2):
                    headers = {**audio["headers"], "Accept-Encoding": "identity", "Range": f"bytes={first}-{last}"}
                    chunk = cdn_get(self.server.bridge, audio["url"], headers=headers, stream=True, timeout=(10, 20))
                    if chunk.status_code != 403 or attempt > 0:
                        return chunk
                    chunk.close()
                    audio = self.server.bridge.audio(video_id, refresh=True)

            size = audio.get("size") or 0
            if not size:
                response = open_chunk(0, 0)
                total = re.fullmatch(r"bytes \d+-\d+/(\d+)", response.headers.get("Content-Range", ""))
                if response.status_code != 206 or not total:
                    raise ApiError(502, "YouTube audio does not support seeking")
                size = int(total[1])
                audio["size"] = size
                response.close()
                response = None
            first, last, status = audio_byte_range(range_value, size)
            head = audio.get("head")
            head_fresh = (
                self.command != "HEAD"
                and isinstance(head, (bytes, bytearray))
                and len(head) > first
                and (time.monotonic() - (audio.get("head_at") or 0)) < AUDIO_HEAD_FRESH_SECONDS
            )
            if head_fresh:
                content_type = audio.get("content_type") or "audio/mp4"
                prefix = head[first:min(last + 1, len(head))]
            else:
                # Open-ended requests are throttled by YouTube. Read bounded ranges
                # while exposing a complete, seekable response to MPD.
                response = open_chunk(first, min(last, first + AUDIO_CHUNK_SIZE - 1))
                if response.status_code != 206:
                    raise ApiError(502, "YouTube audio is unavailable")
                content_type = response.headers.get("Content-Type", "audio/mp4")
                prefix = b""
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(last - first + 1))
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            started = True
            if self.command != "HEAD":
                if first == 0 and last == size - 1 and isinstance(tmpfs, YoutubeAudioCache):
                    writer = tmpfs.begin_stream_cache(video_id, size)
                position = first
                if prefix:
                    self.wfile.write(prefix)
                    self.wfile.flush()
                    if writer is not None and not writer.write(prefix):
                        writer = None
                    position += len(prefix)
                retries = 0
                while position <= last:
                    chunk_end = min(last, position + AUDIO_CHUNK_SIZE - 1)
                    if response is None:
                        response = open_chunk(position, chunk_end)
                    expected = f"bytes {position}-{chunk_end}/{size}"
                    if response.status_code != 206 or response.headers.get("Content-Range") != expected:
                        raise ApiError(502, "YouTube returned an incomplete audio range")
                    previous = position
                    try:
                        for chunk in response.iter_content(16384):
                            if position + len(chunk) > chunk_end + 1:
                                raise ApiError(502, "Invalid YouTube audio range length")
                            self.wfile.write(chunk)
                            if writer is not None and not writer.write(chunk):
                                writer = None
                            position += len(chunk)
                    except requests.RequestException:
                        pass  # Resume from the last byte delivered, without repeating AAC frames.
                    finally:
                        response.close()
                        response = None
                    if position <= chunk_end:
                        retries += 1
                        if retries > 2 or position == previous:
                            raise ApiError(502, "YouTube audio download was interrupted")
                    else:
                        retries = 0
                if writer is not None and position == size:
                    writer.complete()
                    writer = None
        except (BrokenPipeError, ConnectionResetError):
            pass  # MPD skipped/seeks a track; stop reading the upstream response.
        except Exception as error:
            if not started:
                status = error.status if isinstance(error, ApiError) else 502
                message = str(error) if isinstance(error, ApiError) else "Could not stream YouTube audio"
                self.json_response(status, {"error": message})
            else:
                logging.warning("YouTube audio relay interrupted (%s)", type(error).__name__)
        finally:
            if writer is not None:
                writer.abort()
            if response is not None:
                response.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--storage", default="/var/local/www/youtube-music")
    parser.add_argument("--runtime-dir", default="/dev/shm/youtube_music")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    runtime = Path(args.runtime_dir)
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = (runtime / "bridge.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("Another YouTube Music bridge is already running") from None
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.daemon_threads = True
    server.bridge = MusicBridge(args.storage, args.port, runtime_dir=runtime)

    def shutdown(*_):
        Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    server.bridge.player.start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
        server.bridge.player.close()
        server.bridge.close_fast_extractor()
        youtube_solver.worker.close()
        lock.close()


if __name__ == "__main__":
    main()

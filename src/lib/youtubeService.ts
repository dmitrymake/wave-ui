// SPDX-License-Identifier: MIT
// Copyright (c) 2026 dmitrymake
import { get } from "svelte/store";
import { YoutubeApi, YoutubeApiError, isYoutubeAuthError } from "./youtube";
import {
  youtubeFavorites,
  youtubeStatus,
  youtubeMeta,
  youtubeSettingsVersion,
  youtubeState,
  isYoutubeEnabled,
} from "./stores/youtube";
import { trimStreamCache } from "./sources/streamCache";
import { listTrackSources } from "./sources/trackSource";
import { showToast } from "./store";
import { MSG } from "./messages";
import type {
  YoutubeStatus,
  YoutubeTrack,
  YoutubeDeviceAuthStart,
  YoutubeDeviceAuthPoll,
  YoutubePlaylistSource,
} from "./types/youtube";

export function rememberYoutubeTracks(tracks: YoutubeTrack[]): void {
  youtubeMeta.update((cache) =>
    trimStreamCache({
      ...cache,
      ...Object.fromEntries(
        tracks.map((track) => [
          track.id,
          { ...track, time: track.time || cache[track.id]?.time || 0 },
        ]),
      ),
    }),
  );
  youtubeFavorites.update((ids) => {
    const next = new Set(ids);
    for (const track of tracks) if (track.liked) next.add(track.id);
    return next;
  });
}

async function stopOtherDaemons(): Promise<void> {
  for (const source of listTrackSources()) {
    if (source.id !== "youtube" && source.daemon && get(source.daemon.state).active) {
      await source.daemon.stop();
      if (get(source.daemon.state).active) {
        throw new Error("Could not stop the current radio session; try again");
      }
    }
  }
}

export const YoutubeService = {
  async checkAuth(retryOnTransient = false): Promise<boolean> {
    try {
      const status = await YoutubeApi.status();
      youtubeStatus.set(status);
      return status.authorized;
    } catch (error) {
      if (isYoutubeAuthError(error)) {
        const details = error instanceof YoutubeApiError ? error.details : undefined;
        youtubeStatus.update((prev) => ({
          authorized: false,
          playbackReady: typeof details?.playbackReady === "boolean" ? details.playbackReady : prev.playbackReady,
          hasOAuthClient: typeof details?.hasOAuthClient === "boolean" ? details.hasOAuthClient : prev.hasOAuthClient,
        }));
        return false;
      }
      if (retryOnTransient) {
        await new Promise((resolve) => setTimeout(resolve, 5000));
        return this.checkAuth(false);
      }
      return false;
    }
  },
  async saveAuth(auth: string): Promise<boolean> {
    try {
      const status = await YoutubeApi.request<YoutubeStatus>("save_auth", { auth }, "POST");
      youtubeMeta.set({});
      youtubeFavorites.set(new Set());
      youtubeState.set({ active: false });
      youtubeStatus.set(status);
      youtubeSettingsVersion.update((n) => n + 1);
      showToast("YouTube Music connected", "success");
      void this.syncFavorites();
      return true;
    } catch (error) {
      // A failed replacement must not discard a previously valid saved session.
      showToast(error instanceof Error ? error.message : "YouTube Music connection failed", "error");
      return false;
    }
  },
  async startDeviceAuth(clientId: string, clientSecret: string): Promise<YoutubeDeviceAuthStart> {
    return YoutubeApi.startDeviceAuth(clientId, clientSecret);
  },
  async pollDeviceAuth(): Promise<YoutubeDeviceAuthPoll> {
    const result = await YoutubeApi.pollDeviceAuth();
    if (result.status === "authorized") {
      youtubeMeta.set({});
      youtubeFavorites.set(new Set());
      youtubeState.set({ active: false });
      youtubeStatus.update((prev) => ({
        authorized: true,
        authMethod: result.authMethod ?? "oauth",
        accountName: result.accountName,
        playbackReady: result.playbackReady ?? prev.playbackReady,
        hasOAuthClient: result.hasOAuthClient ?? true,
        refreshExpiresAt: result.refreshExpiresAt,
      }));
      youtubeSettingsVersion.update((n) => n + 1);
      void this.syncFavorites();
    }
    return result;
  },
  async disconnect(clearClient = false): Promise<void> {
    const res = await YoutubeApi.request<{ hasOAuthClient?: boolean }>(
      "disconnect",
      clearClient ? { clearClient: true } : {},
      "POST",
    );
    youtubeStatus.update((prev) => ({
      authorized: false,
      playbackReady: prev.playbackReady,
      hasOAuthClient: res.hasOAuthClient === true,
    }));
    youtubeFavorites.set(new Set());
    youtubeMeta.set({});
    youtubeState.set({ active: false });
  },
  async syncFavorites(): Promise<void> {
    if (!get(youtubeStatus).authorized) return;
    try {
      const response = await YoutubeApi.request<{ ids: string[] }>("get_favorites_ids");
      if (Array.isArray(response.ids)) youtubeFavorites.set(new Set(response.ids));
    } catch (error) {
      if (isYoutubeAuthError(error)) youtubeStatus.update((s) => ({ ...s, authorized: false }));
    }
  },
  async refreshDaemonState(): Promise<void> {
    if (!get(isYoutubeEnabled) && !get(youtubeStatus).authorized) return;
    try {
      const state = await YoutubeApi.getState();
      youtubeState.set(state);
    } catch {
      // Keep last known daemon banner state across transient network hiccups.
    }
  },
  async stopDaemon(): Promise<void> {
    try {
      await YoutubeApi.stopDaemon();
      youtubeState.set({ active: false });
      showToast(MSG.QUEUE_DAEMON_STOPPED, "info");
    } catch {
      showToast(MSG.QUEUE_FAILED_STOP_DAEMON, "error");
    }
  },
  async playTracks(
    tracks: YoutubeTrack[],
    contextName = "YouTube Playlist",
    source: YoutubePlaylistSource | null = null,
  ): Promise<void> {
    if (!tracks.length) return;
    rememberYoutubeTracks(tracks);
    await stopOtherDaemons();
    showToast(MSG.startingContext(contextName), "info");
    await YoutubeApi.playPlaylist(tracks, contextName, source);
    youtubeState.set({ active: true, context_name: contextName, mode: "static" });
    showToast(MSG.PLAY_PLAYING, "success");
  },
  async addTracks(tracks: YoutubeTrack[]): Promise<void> {
    if (!tracks.length) return;
    rememberYoutubeTracks(tracks);
    await YoutubeApi.addTracks(tracks);
    showToast(MSG.PLAY_ADDED_TO_QUEUE, "success");
  },
  async startRadio(seed = "my_mix", contextName?: string): Promise<void> {
    await stopOtherDaemons();
    const res = await YoutubeApi.playRadio(seed, contextName);
    const label = res.context || contextName || "YouTube Mix";
    youtubeState.set({ active: true, context_name: label, mode: "station" });
    showToast(MSG.PLAY_PLAYING, "success");
  },
};

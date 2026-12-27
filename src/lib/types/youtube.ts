// SPDX-License-Identifier: MIT
// Copyright (c) 2026 dmitrymake
import type { Track } from "../types";

export type YoutubeSearchFilter = "songs" | "albums" | "artists" | "playlists" | "videos";
export type YoutubeCardKind = "album" | "artist" | "playlist";

export interface YoutubeTrack extends Track {
  id: string;
  service: "youtube";
  artistId?: string;
  albumId?: string;
  liked?: boolean;
}

export interface YoutubeCard {
  id: string;
  title: string;
  kind: YoutubeCardKind;
  image?: string;
  subtitle?: string;
  trackCount?: number | string;
}

export interface YoutubeResults {
  tracks: YoutubeTrack[];
  cards: YoutubeCard[];
  hiddenCount: number;
}

export interface YoutubeDetails extends YoutubeResults {
  title: string;
  image?: string;
  nextOffset?: number;
  hasMore?: boolean;
  trackCount?: number;
}

export interface YoutubeSection extends YoutubeResults {
  title: string;
}

export interface YoutubeSettings {
  hideAiKeywords: boolean;
  aiKeywords: string[];
  blockedArtists: string[];
}

export type YoutubeAuthMethod = "oauth" | "browser";

export interface YoutubeStatus {
  authorized: boolean;
  authMethod?: YoutubeAuthMethod;
  accountName?: string;
  playbackReady: boolean;
  hasOAuthClient?: boolean;
  refreshExpiresAt?: number;
}

export interface YoutubeDeviceAuthStart {
  verificationUrl: string;
  userCode: string;
  expiresIn: number;
  interval: number;
}

export interface YoutubeDeviceAuthPoll {
  status: "pending" | "authorized";
  interval?: number;
  authorized?: boolean;
  authMethod?: YoutubeAuthMethod;
  accountName?: string;
  playbackReady?: boolean;
  hasOAuthClient?: boolean;
  refreshExpiresAt?: number;
}

export interface YoutubePlaylistSource {
  id: string;
  offset: number;
}

export interface YoutubeDaemonState {
  active: boolean;
  context_name?: string;
  mode?: string;
  preparing?: boolean;
  buffered?: number;
  history_count?: number;
  last_error?: string | null;
}

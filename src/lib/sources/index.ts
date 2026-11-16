// SPDX-License-Identifier: MIT
// Copyright (c) 2025 dmitrymake
// Importing this module registers every available track source. Import it once
// from the composition root so the registry is populated before playback starts.
// To add a new streaming service (e.g. YouTube Music): create
// `./<service>Source.ts` exporting a TrackSource with `id`, `matches()`,
// `routes` (SourceRoute[]) and optional `daemon`, then import it below for its
// side-effect `registerTrackSource(...)` call. No router/player changes needed.
import { derived, get } from "svelte/store";
import type { DaemonBanner, SourceRoute } from "./trackSource";
import { listTrackSources } from "./trackSource";
export * from "./trackSource";
export * from "./streamCache";
import "./yandexSource";
import "./youtubeSource";

/**
 * All daemons exposed by registered sources, in registration order.
 */
export function listActiveDaemons(): DaemonBanner[] {
  return listTrackSources()
    .map((s) => s.daemon)
    .filter((d): d is DaemonBanner => !!d);
}

/**
 * Combined daemon banner across all streaming sources (Yandex Vibe, YouTube Mix, etc.).
 * Surfaces whichever source daemon is currently active and stops the active one(s).
 */
export function getActiveDaemon(): DaemonBanner | undefined {
  const daemons = listActiveDaemons();
  if (daemons.length === 0) return undefined;
  if (daemons.length === 1) return daemons[0];
  return {
    state: derived(
      daemons.map((d) => d.state),
      (states) => states.find((s) => s.active) ?? { active: false, label: null },
    ),
    startPolling(): () => void {
      const stops = daemons.map((d) => d.startPolling());
      return () => {
        for (const stop of stops) stop();
      };
    },
    async stop(): Promise<void> {
      for (const d of daemons) {
        if (get(d.state).active) await d.stop();
      }
    },
  };
}

/** Every route declared by every registered source, in registration order. */
function listSourceRoutes(): SourceRoute[] {
  return listTrackSources().flatMap((s) => s.routes ?? []);
}

/** The source route owning the given first hash segment, if any (parse side). */
export function matchRouteByPrefix(prefix: string): SourceRoute | undefined {
  return listSourceRoutes().find((r) => r.routePrefix === prefix);
}

/** The source route mapping to the given navigation view, if any (serialize side). */
export function matchRouteByView(viewName: string): SourceRoute | undefined {
  return listSourceRoutes().find((r) => r.viewName === viewName);
}

/**
 * The menu tab a bare segment owns as its source's tab root (e.g. "yandex"). Lets
 * the router treat a source's tab segment generically: activate the tab and reset
 * the stack to root, without naming any concrete service.
 */
export function matchTabRoot(segment: string): SourceRoute | undefined {
  return listSourceRoutes().find((r) => r.menuTab === segment);
}

<!-- SPDX-License-Identifier: MIT -->
<!-- Copyright (c) 2026 dmitrymake -->
<script lang="ts">
  import { onDestroy } from "svelte";
  import Card from "../../ui/Card.svelte";
  import Toggle from "../../ui/Toggle.svelte";
  import Input from "../../ui/Input.svelte";
  import Button from "../../ui/Button.svelte";
  import { YoutubeApi, YoutubeApiError } from "../../../lib/youtube";
  import { YoutubeService } from "../../../lib/youtubeService";
  import { isYoutubeEnabled, youtubeStatus, youtubeSettingsVersion } from "../../../lib/stores/youtube";
  import { showToast } from "../../../lib/store";
  import type { YoutubeDeviceAuthStart } from "../../../lib/types/youtube";

  let clientId = $state("");
  let clientSecret = $state("");
  let deviceBusy = $state(false);
  let deviceAuth = $state<YoutubeDeviceAuthStart | null>(null);
  let deviceStatus = $state<"idle" | "waiting" | "authorized" | "expired">("idle");
  let deviceTimer: ReturnType<typeof setTimeout> | null = null;

  let auth = $state("");
  let busy = $state(false);
  let loading = $state(false);
  let settingsLoaded = $state(false);
  let error = $state("");
  let hideAiKeywords = $state(false);
  let keywords = $state("");
  let blockedArtists = $state("");
  let savingFilters = $state(false);
  let loadSequence = 0;

  const canStartOAuth = $derived(
    !deviceBusy && deviceStatus !== "waiting" && !busy && (
      Boolean($youtubeStatus.hasOAuthClient && !clientId.trim() && !clientSecret.trim())
      || (Boolean(clientId.trim()) && Boolean(clientSecret.trim()))
    ),
  );

  function stopDevicePolling() {
    if (deviceTimer) clearTimeout(deviceTimer);
    deviceTimer = null;
  }

  function cancelDeviceAuth() {
    stopDevicePolling();
    deviceAuth = null;
    deviceStatus = "idle";
  }

  function scheduleDevicePoll(deadline: number, intervalSec?: number) {
    stopDevicePolling();
    const interval = Math.max(2, intervalSec ?? deviceAuth?.interval ?? 5) * 1000;
    deviceTimer = setTimeout(async () => {
      if (deviceStatus !== "waiting") return;
      if (Date.now() >= deadline) {
        deviceStatus = "expired";
        deviceAuth = null;
        deviceTimer = null;
        return;
      }
      try {
        const result = await YoutubeService.pollDeviceAuth();
        if (result.status === "authorized") {
          deviceStatus = "authorized";
          deviceAuth = null;
          clientId = "";
          clientSecret = "";
          error = "";
          showToast("YouTube Music connected", "success");
          stopDevicePolling();
          return;
        }
        scheduleDevicePoll(deadline, result.interval);
      } catch (e) {
        deviceStatus = "expired";
        deviceAuth = null;
        showToast(e instanceof Error ? e.message : "Google authorization failed", "error");
        stopDevicePolling();
      }
    }, interval);
  }

  async function startDeviceAuth() {
    if (!canStartOAuth) return;
    deviceBusy = true;
    deviceStatus = "idle";
    try {
      const result = await YoutubeService.startDeviceAuth(clientId, clientSecret);
      deviceAuth = result;
      deviceStatus = "waiting";
      scheduleDevicePoll(Date.now() + result.expiresIn * 1000, result.interval);
    } catch (e) {
      showToast(e instanceof Error ? e.message : "Could not start Google authorization", "error");
    } finally {
      deviceBusy = false;
    }
  }

  onDestroy(stopDevicePolling);

  $effect(() => {
    const enabled = $isYoutubeEnabled;
    if (enabled) void loadConnection();
    else cancelDeviceAuth();
    return () => {
      loadSequence++;
      stopDevicePolling();
    };
  });

  async function loadConnection() {
    const seq = ++loadSequence;
    loading = true;
    error = "";
    settingsLoaded = false;
    const [status, settings] = await Promise.allSettled([YoutubeApi.status(), YoutubeApi.settings()]);
    if (seq !== loadSequence) return;
    if (status.status === "fulfilled") youtubeStatus.set(status.value);
    else {
      const details = status.reason instanceof YoutubeApiError ? status.reason.details : undefined;
      youtubeStatus.update((prev) => ({
        authorized: false,
        playbackReady: typeof details?.playbackReady === "boolean" ? details.playbackReady : prev.playbackReady,
        hasOAuthClient: typeof details?.hasOAuthClient === "boolean" ? details.hasOAuthClient : prev.hasOAuthClient,
      }));
      error = status.reason instanceof Error ? status.reason.message : "YouTube Music bridge is unavailable";
    }
    if (settings.status === "fulfilled") {
      hideAiKeywords = settings.value.hideAiKeywords;
      keywords = settings.value.aiKeywords.join("\n");
      blockedArtists = settings.value.blockedArtists.join("\n");
      settingsLoaded = true;
    } else if (!error) {
      error = "Could not load YouTube Music filter settings";
    }
    loading = false;
  }

  async function connect() {
    if (!auth.trim() || busy) return;
    busy = true;
    cancelDeviceAuth();
    try {
      if (await YoutubeService.saveAuth(auth)) { auth = ""; error = ""; }
    } finally { busy = false; }
  }

  async function disconnect() {
    busy = true;
    cancelDeviceAuth();
    try {
      await YoutubeService.disconnect();
      auth = "";
      showToast("YouTube Music disconnected", "info");
    } catch (e) {
      showToast(e instanceof Error ? e.message : "Could not disconnect YouTube Music", "error");
    } finally { busy = false; }
  }

  function entries(value: string): string[] {
    return [...new Set(value.split("\n").map((line) => line.trim()).filter(Boolean))];
  }

  async function saveFilters() {
    savingFilters = true;
    try {
      await YoutubeApi.saveSettings({ hideAiKeywords, aiKeywords: entries(keywords), blockedArtists: entries(blockedArtists) });
      youtubeSettingsVersion.update((value) => value + 1);
      showToast("YouTube Music filters saved", "success");
    } catch (e) {
      showToast(e instanceof Error ? e.message : "Could not save filters", "error");
    } finally { savingFilters = false; }
  }
</script>

<div class="youtube-settings">
  <Card>
    <div class="row space-between">
      <span class="row-label">Enable YouTube Music (Beta)</span>
      <Toggle checked={$isYoutubeEnabled} ariaLabel="Enable YouTube Music" onchange={(value) => isYoutubeEnabled.set(value)} />
    </div>
    {#if $isYoutubeEnabled}
      <div class="separator"></div>
      <div class="row space-between">
        <span class="row-label">Connection Status</span>
        <span class="badge" class:badge--success={$youtubeStatus.authorized} class:badge--danger={!$youtubeStatus.authorized}>
          {loading ? "Checking…" : $youtubeStatus.authorized ? "Connected" : "Not Connected"}
        </span>
      </div>
      {#if $youtubeStatus.accountName}
        <p class="hint">
          {$youtubeStatus.accountName}{$youtubeStatus.authMethod === "oauth"
            ? " · Google OAuth"
            : $youtubeStatus.authMethod === "browser"
              ? " · Browser session"
              : ""}
        </p>
      {/if}
      {#if $youtubeStatus.authorized && $youtubeStatus.authMethod === "oauth" && $youtubeStatus.refreshExpiresAt}
        <p class="error" role="status">
          Testing-mode Google token expires on {new Date($youtubeStatus.refreshExpiresAt * 1000).toLocaleDateString()}.
          Publish your app to <strong>In production</strong> in Google Cloud Console → OAuth consent screen → Audience, then reconnect to prevent 7-day disconnects.
        </p>
      {/if}
      {#if error}
        <p class="error" role="alert">{error}</p>
        <Button variant="secondary" size="sm" disabled={loading} onclick={loadConnection}>Retry connection</Button>
      {/if}

      <div class="separator"></div>
      <span class="row-label">Quick Connect (Google OAuth)</span>
      <div class="row">
        <span class="row-label">Client ID</span>
        <div class="input-group">
          <Input
            bind:value={clientId}
            placeholder={$youtubeStatus.hasOAuthClient ? "Saved on device (leave empty to reuse)" : "Google OAuth Client ID…"}
            ariaLabel="Google OAuth Client ID"
            autocomplete="off"
            disabled={deviceBusy || deviceStatus === "waiting"}
          />
        </div>
      </div>
      <div class="row">
        <span class="row-label">Client Secret</span>
        <div class="input-group">
          <Input
            type="password"
            bind:value={clientSecret}
            placeholder={$youtubeStatus.hasOAuthClient ? "Saved on device (leave empty to reuse)" : "Google OAuth Client Secret…"}
            ariaLabel="Google OAuth Client Secret"
            autocomplete="off"
            disabled={deviceBusy || deviceStatus === "waiting"}
          />
        </div>
      </div>
      <div class="row-gap">
        <Button variant="primary" size="sm" disabled={!canStartOAuth} onclick={startDeviceAuth}>
          {deviceBusy ? "Starting…" : deviceStatus === "waiting" ? "Waiting…" : "Connect with Google"}
        </Button>
        {#if deviceStatus === "waiting"}
          <Button variant="secondary" size="sm" onclick={cancelDeviceAuth}>Cancel</Button>
        {/if}
        {#if $youtubeStatus.authorized}
          <Button variant="secondary" size="sm" disabled={busy} onclick={disconnect}>Disconnect</Button>
        {/if}
      </div>
      {#if deviceStatus === "waiting" && deviceAuth}
        <p class="hint" role="status">
          Open <a href={deviceAuth.verificationUrl} target="_blank" rel="noreferrer">{deviceAuth.verificationUrl}</a>
          and enter code <strong class="oauth-code">{deviceAuth.userCode}</strong>. This page checks automatically.
        </p>
      {:else if deviceStatus === "authorized"}
        <p class="hint" role="status">Connected with Google. The refresh token is stored on the moOde device.</p>
      {:else if deviceStatus === "expired"}
        <p class="hint" role="status">Authorization expired or was cancelled. Try again.</p>
      {/if}
      <p class="hint">
        In <a href="https://console.cloud.google.com/apis/credentials" target="_blank" rel="noreferrer">Google Cloud Console</a>,
        enable <strong>YouTube Data API v3</strong>, set the OAuth consent screen to <strong>In production</strong>
        (otherwise Google expires refresh tokens every 7 days), and create an OAuth client ID of type
        <strong>TVs and Limited Input devices</strong>. Tokens refresh automatically on the device.
      </p>

      <div class="separator"></div>
      <label class="row-label" for="youtube-auth">Browser session (optional fallback)</label>
      <textarea id="youtube-auth" bind:value={auth} rows="3" spellcheck="false" autocomplete="off"
        placeholder="Paste browser.json or authenticated request headers…" disabled={busy}></textarea>
      <div class="row-gap">
        <Button variant="secondary" size="sm" disabled={busy || !auth.trim()} onclick={connect}>
          {busy ? "Checking…" : "Connect session"}
        </Button>
      </div>
      <p class="hint">
        Use signed-in headers from music.youtube.com if age-restricted or cookie-gated tracks fail without cookies.
        <a href="https://ytmusicapi.readthedocs.io/en/stable/setup/browser.html" target="_blank" rel="noreferrer">Browser session instructions</a>
      </p>
      {#if $youtubeStatus.authorized && !$youtubeStatus.playbackReady}
        <p class="error" role="status">Browsing is connected. Playback needs Deno 2.3+ or Node.js 22+ installed on moOde.</p>
      {/if}

      <div class="separator"></div>
      <div class="row space-between">
        <span class="row-label">Hide tracks by AI keywords</span>
        <Toggle checked={hideAiKeywords} ariaLabel="Hide tracks by AI keywords" disabled={!settingsLoaded}
          onchange={(value) => hideAiKeywords = value} />
      </div>
      <p class="hint">Matches text in titles, descriptions and artist names. This cannot reliably identify all AI music and may hide human-made tracks.</p>
      {#if hideAiKeywords}
        <label class="row-label" for="youtube-keywords">AI keywords — one per line</label>
        <textarea id="youtube-keywords" bind:value={keywords} rows="4" spellcheck="false" disabled={!settingsLoaded}></textarea>
      {/if}
      <label class="row-label" for="youtube-blocked-artists">Blocked artists — one name or channel ID per line</label>
      <textarea id="youtube-blocked-artists" bind:value={blockedArtists} rows="3" spellcheck="false" disabled={!settingsLoaded}
        placeholder="Exact artist name or YouTube channel ID"></textarea>
      <p class="hint">Blocks apply to search, recommendations, playlists and track radio. Existing queue items stay in the queue.</p>
      <Button variant="secondary" size="sm" disabled={!settingsLoaded || savingFilters} onclick={saveFilters}>
        {savingFilters ? "Saving…" : "Save filters"}
      </Button>
    {/if}
  </Card>
</div>

<style>
  .youtube-settings { margin-top: var(--space-4); }
  textarea {
    box-sizing: border-box;
    width: 100%;
    min-width: 0;
    resize: vertical;
    background: var(--c-surface-input);
    color: var(--c-text-primary);
    border: var(--border-default);
    border-radius: var(--radius-md);
    padding: var(--space-3);
    font: var(--text-sm) var(--font-mono);
  }
  textarea:focus-visible { outline: var(--border-width-thin) solid var(--c-accent); outline-offset: var(--space-1); }
  textarea:disabled { opacity: var(--opacity-muted); }
  .oauth-code { font-family: var(--font-mono); color: var(--c-text-primary); }
  .error { color: var(--c-error); font-size: var(--text-sm); margin: 0; }
  a { color: var(--c-accent-btn); }
</style>

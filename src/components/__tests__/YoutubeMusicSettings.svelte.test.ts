// SPDX-License-Identifier: MIT
// Copyright (c) 2026 dmitrymake
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, waitFor } from "@testing-library/svelte";
import { get } from "svelte/store";
import YoutubeMusicSettings from "../views/settings/YoutubeMusicSettings.svelte";
import { YoutubeApi } from "../../lib/youtube";
import { isYoutubeEnabled, youtubeStatus } from "../../lib/stores/youtube";

beforeEach(() => {
  vi.useFakeTimers();
  vi.restoreAllMocks();
  isYoutubeEnabled.set(true);
  youtubeStatus.set({ authorized: false, playbackReady: true, hasOAuthClient: false });
  vi.spyOn(YoutubeApi, "status").mockResolvedValue({ authorized: false, playbackReady: true, hasOAuthClient: false });
  vi.spyOn(YoutubeApi, "settings").mockResolvedValue({ hideAiKeywords: false, aiKeywords: ["suno"], blockedArtists: [] });
  vi.spyOn(YoutubeApi, "request").mockResolvedValue({ ids: ["abcdefghijk"] });
});

afterEach(() => {
  vi.useRealTimers();
});

describe("YouTube Music settings OAuth Quick Connect", () => {
  it("completes the Google device code flow and clears entered credentials", async () => {
    vi.spyOn(YoutubeApi, "startDeviceAuth").mockResolvedValue({
      verificationUrl: "https://www.google.com/device",
      userCode: "WXYZ-1234",
      expiresIn: 1800,
      interval: 3,
    });
    const poll = vi.spyOn(YoutubeApi, "pollDeviceAuth")
      .mockResolvedValueOnce({ status: "pending", interval: 3 })
      .mockResolvedValueOnce({
        status: "authorized",
        authorized: true,
        authMethod: "oauth",
        accountName: "OAuth Account",
        playbackReady: true,
        hasOAuthClient: true,
      });

    const screen = render(YoutubeMusicSettings);
    const connectBtn = screen.getByRole("button", { name: "Connect with Google" });
    expect(connectBtn).toBeDisabled();

    const idInput = screen.getByLabelText("Google OAuth Client ID") as HTMLInputElement;
    const secretInput = screen.getByLabelText("Google OAuth Client Secret") as HTMLInputElement;
    await fireEvent.input(idInput, { target: { value: "my-client-id" } });
    expect(connectBtn).toBeDisabled();
    await fireEvent.input(secretInput, { target: { value: "my-client-secret" } });
    expect(connectBtn).not.toBeDisabled();

    await fireEvent.click(connectBtn);
    await waitFor(() => expect(screen.getByText("WXYZ-1234")).toBeInTheDocument());
    expect(YoutubeApi.startDeviceAuth).toHaveBeenCalledWith("my-client-id", "my-client-secret");

    await vi.advanceTimersByTimeAsync(3000);
    expect(poll).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(3000);
    await waitFor(() => expect(get(youtubeStatus).authorized).toBe(true));
    expect(get(youtubeStatus)).toMatchObject({
      authorized: true,
      authMethod: "oauth",
      accountName: "OAuth Account",
      hasOAuthClient: true,
    });
    expect(idInput.value).toBe("");
    expect(secretInput.value).toBe("");
    expect(screen.getByText(/OAuth Account · Google OAuth/)).toBeInTheDocument();
  });

  it("enables one-click reconnect when OAuth client credentials are already saved on device", async () => {
    vi.spyOn(YoutubeApi, "status").mockResolvedValue({
      authorized: false,
      playbackReady: true,
      hasOAuthClient: true,
    });
    const screen = render(YoutubeMusicSettings);
    await waitFor(() => expect(screen.getByRole("button", { name: "Connect with Google" })).not.toBeDisabled());
  });
});

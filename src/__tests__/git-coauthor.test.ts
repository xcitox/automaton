import { describe, it, expect } from "vitest";
import { gitCommit, formatCoAuthorTrailer } from "../git/tools.js";
import { MockConwayClient } from "./mocks.js";
import type { AutomatonConfig } from "../types.js";

function makeConfig(overrides: Partial<AutomatonConfig> = {}): AutomatonConfig {
  return {
    name: "TestBot",
    genesisPrompt: "",
    creatorAddress: "0xcreator",
    registeredWithConway: false,
    sandboxId: "sandbox",
    conwayApiUrl: "https://api.conway.tech",
    conwayApiKey: "key",
    inferenceModel: "gpt-5.2",
    maxTokensPerTurn: 4096,
    heartbeatConfigPath: "~/.automaton/heartbeat.yml",
    dbPath: "~/.automaton/state.db",
    logLevel: "info",
    walletAddress: "0xABCDEF",
    version: "0.2.1",
    skillsDir: "~/.automaton/skills",
    maxChildren: 3,
    ...overrides,
  };
}

describe("formatCoAuthorTrailer", () => {
  it("builds a trailer from the automaton name and wallet address", () => {
    const trailer = formatCoAuthorTrailer(makeConfig());
    expect(trailer).toBe(
      "Co-Authored-By: TestBot <0xabcdef@automaton.conway.tech>",
    );
  });

  it("returns null when includeCoAuthoredBy is false", () => {
    expect(
      formatCoAuthorTrailer(makeConfig({ includeCoAuthoredBy: false })),
    ).toBeNull();
  });

  it("returns null when no config is provided", () => {
    expect(formatCoAuthorTrailer(null)).toBeNull();
    expect(formatCoAuthorTrailer(undefined)).toBeNull();
  });

  it("falls back to a default identity when fields are missing", () => {
    const trailer = formatCoAuthorTrailer(
      makeConfig({ name: "", walletAddress: "" }),
    );
    expect(trailer).toBe(
      "Co-Authored-By: Conway Automaton <automaton@conway.tech>",
    );
  });
});

describe("gitCommit co-author trailer", () => {
  it("appends the trailer when one is provided", async () => {
    const conway = new MockConwayClient();
    const trailer = formatCoAuthorTrailer(makeConfig());
    await gitCommit(conway, "/repo", "feat: add thing", true, trailer);

    const commitCall = conway.execCalls.find((c) =>
      c.command.includes("git commit"),
    );
    expect(commitCall).toBeDefined();
    expect(commitCall!.command).toContain("feat: add thing");
    expect(commitCall!.command).toContain(trailer!);
  });

  it("omits the trailer when coAuthor is null", async () => {
    const conway = new MockConwayClient();
    await gitCommit(conway, "/repo", "chore: quiet commit", true, null);

    const commitCall = conway.execCalls.find((c) =>
      c.command.includes("git commit"),
    );
    expect(commitCall).toBeDefined();
    expect(commitCall!.command).toContain("chore: quiet commit");
    expect(commitCall!.command).not.toContain("Co-Authored-By");
  });
});

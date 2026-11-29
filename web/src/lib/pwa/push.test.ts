import { describe, expect, it } from "vitest";
import { keyBytes, pushState, type PushFacts } from "./push";

const facts: PushFacts = { serverEnabled: true, supported: true, ios: false, standalone: false, permission: "default", subscribed: false };

describe("pushState", () => {
  it("is on only with permission and a subscription of this person's", () => {
    expect(pushState(facts)).toBe("off");
    expect(pushState({ ...facts, permission: "granted" })).toBe("off");
    expect(pushState({ ...facts, permission: "granted", subscribed: true })).toBe("on");
  });

  it("says when the browser blocks it", () => {
    expect(pushState({ ...facts, permission: "denied", subscribed: true })).toBe("blocked");
  });

  it("asks iPhone users to install first, then behaves like any browser", () => {
    expect(pushState({ ...facts, ios: true, supported: false })).toBe("ios-install");
    expect(pushState({ ...facts, ios: true, standalone: true })).toBe("off");
  });

  it("is unavailable without server keys, and unsupported without the browser features", () => {
    expect(pushState({ ...facts, serverEnabled: false })).toBe("unavailable");
    expect(pushState({ ...facts, supported: false })).toBe("unsupported");
  });
});

describe("keyBytes", () => {
  it("reads the unpadded base64url the API sends", () => {
    expect([...keyBytes("-_8")]).toEqual([251, 255]);
  });
});

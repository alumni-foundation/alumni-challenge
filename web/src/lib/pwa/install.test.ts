import { describe, expect, it } from "vitest";
import { installMode, isIos } from "./install";

const iphone = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1";
const mac = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15";
const android = "Mozilla/5.0 (Linux; Android 15; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Mobile Safari/537.36";
const facts = { standalone: false, canPrompt: false, userAgent: android, maxTouchPoints: 5 };

describe("installMode", () => {
  it("offers the browser's dialog only once the browser has offered it", () => {
    expect(installMode(facts)).toBe("hidden");
    expect(installMode({ ...facts, canPrompt: true })).toBe("prompt");
  });

  it("explains the Share menu on iPhone and iPad", () => {
    expect(installMode({ ...facts, userAgent: iphone })).toBe("ios");
    expect(installMode({ ...facts, userAgent: mac })).toBe("ios");
  });

  it("is hidden inside the installed app", () => {
    expect(installMode({ ...facts, userAgent: iphone, standalone: true })).toBe("hidden");
    expect(installMode({ ...facts, canPrompt: true, standalone: true })).toBe("hidden");
  });

  it("does not mistake a Mac without a touch screen for an iPad", () => {
    expect(isIos(mac, 0)).toBe(false);
  });
});

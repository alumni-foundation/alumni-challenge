import { readFileSync } from "node:fs";
import { afterEach, describe, expect, it, vi } from "vitest";
import { GET } from "@/app/.well-known/assetlinks.json/route";
import { ANDROID_PACKAGE, assetLinks } from "./asset-links";

const upload = Array(32).fill("AB").join(":");
const play = Array(32).fill("0F").join(":");

afterEach(() => vi.unstubAllEnvs());

describe("assetlinks.json", () => {
  it("is an empty list when nothing is set", () => {
    expect(assetLinks(undefined)).toEqual([]);
    expect(assetLinks("")).toEqual([]);
    expect(assetLinks(" , ")).toEqual([]);
  });

  it("holds both keys, however they were pasted", () => {
    const [statement] = assetLinks(` ${upload.toLowerCase()} , ${play},${play} `);
    expect(statement.relation).toEqual(["delegate_permission/common.handle_all_urls"]);
    expect(statement.target).toEqual({ namespace: "android_app", package_name: ANDROID_PACKAGE, sha256_cert_fingerprints: [upload, play] });
  });

  it("leaves out anything that is not a fingerprint", () => {
    expect(assetLinks("not-a-fingerprint")).toEqual([]);
    expect(assetLinks(`AB:CD,${upload}`)[0].target.sha256_cert_fingerprints).toEqual([upload]);
  });

  it("is served as JSON from the setting at the time of asking", async () => {
    expect(await GET().json()).toEqual([]);
    vi.stubEnv("ANDROID_CERT_SHA256", play);
    const response = GET();
    expect(response.headers.get("content-type")).toContain("application/json");
    expect((await response.json())[0].target.sha256_cert_fingerprints).toEqual([play]);
  });

  it("names the same app as the Android project", () => {
    const twa = JSON.parse(readFileSync(new URL("../../../../android/twa-manifest.json", import.meta.url), "utf8"));
    expect(twa.packageId).toBe(ANDROID_PACKAGE);
  });
});

/**
 * Digital Asset Links: tells Android that the app signed with these keys belongs to this site, which
 * is what removes the browser bar from the app. The package name matches `android/twa-manifest.json`
 * (the test checks it).
 */
export const ANDROID_PACKAGE = "foundation.alumnichallenge.app";

/** A SHA-256 certificate fingerprint as Play Console and keytool print it: 32 pairs, colons between. */
const FINGERPRINT = /^([0-9A-F]{2}:){31}[0-9A-F]{2}$/;

/** `value` is a comma-separated list (upload key and Play's app-signing key). Anything malformed is left out. */
export function assetLinks(value: string | undefined) {
  const fingerprints = [...new Set((value ?? "").split(",").map((f) => f.trim().toUpperCase()))].filter((f) => FINGERPRINT.test(f));
  if (fingerprints.length === 0) return [];
  return [
    {
      relation: ["delegate_permission/common.handle_all_urls"],
      target: { namespace: "android_app", package_name: ANDROID_PACKAGE, sha256_cert_fingerprints: fingerprints },
    },
  ];
}

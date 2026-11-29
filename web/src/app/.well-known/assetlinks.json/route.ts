import { assetLinks } from "@/lib/android/asset-links";

// Read when asked, not when the image is built: the fingerprints are only known after Play is set up.
export const dynamic = "force-dynamic";

export function GET() {
  return Response.json(assetLinks(process.env.ANDROID_CERT_SHA256), {
    headers: { "cache-control": "public, max-age=300" },
  });
}

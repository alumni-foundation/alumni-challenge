import type { NextConfig } from "next";
import { PHASE_DEVELOPMENT_SERVER } from "next/constants";

// New on every build, so each deploy registers a new service worker and drops the old caches. Kept in the
// environment because a build loads this file in several processes, which must all agree.
process.env.NEXT_PUBLIC_BUILD_ID ||= Date.now().toString(36);

// Files named page.dev.tsx are routes only in `next dev` (the design-check page). `next build` does
// not know the "dev.tsx" extension, so those pages are not compiled or shipped.
const nextConfig = (phase: string): NextConfig => ({
  output: "standalone",
  pageExtensions: phase === PHASE_DEVELOPMENT_SERVER ? ["tsx", "ts", "jsx", "js", "dev.tsx"] : ["tsx", "ts", "jsx", "js"],
  poweredByHeader: false,
  // Event posters come from the API through our own file proxy, so they can be resized like any other picture.
  images: { formats: ["image/avif", "image/webp"], qualities: [60, 75], localPatterns: [{ pathname: "/api/v1/files/**" }, { pathname: "/brand/**" }, { pathname: "/images/site/**" }] },
  async redirects() {
    // The directory moved from /alumni to /directory. Profiles stay at /alumni/:profileId.
    return [{ source: "/alumni", destination: "/directory", permanent: true }];
  },
  async headers() {
    return [
      // Always revalidated, also by a CDN in front, so a new deploy is seen at once.
      { source: "/sw.js", headers: [{ key: "Cache-Control", value: "no-cache" }] },
      // A plain file the proxy never sees, so it gets its own policy: its own styles and icon, nothing else.
      {
        source: "/offline.html",
        headers: [
          { key: "Cache-Control", value: "no-cache" },
          { key: "Content-Security-Policy", value: "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'" },
        ],
      },
      {
        source: "/:path*",
        headers: [
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "X-Frame-Options", value: "DENY" },
          { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
          { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
        ],
      },
    ];
  },
});

export default nextConfig;

import type { MetadataRoute } from "next";

/** What makes the site installable. The Android app is built from this too. */
export default function manifest(): MetadataRoute.Manifest {
  return {
    // /start sends a signed-in person to the home page for their roles, and everyone else to sign-in.
    id: "/start",
    start_url: "/start",
    scope: "/",
    name: "Alumni Challenge",
    // Home screens cut names off at about twelve characters.
    short_name: "Alumni",
    description: "Where alumni of Kenyan schools meet, connect and belong.",
    lang: "en",
    display: "standalone",
    // The ivory canvas: it matches the top of every page and the viewport's theme-color.
    background_color: "#faf6ee",
    theme_color: "#faf6ee",
    icons: [
      { src: "/icons/icon-192.png", sizes: "192x192", type: "image/png", purpose: "any" },
      { src: "/icons/icon-512.png", sizes: "512x512", type: "image/png", purpose: "any" },
      { src: "/icons/maskable-512.png", sizes: "512x512", type: "image/png", purpose: "maskable" },
    ],
  };
}

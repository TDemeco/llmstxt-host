import type { NextConfig } from "next";

// Read when the config loads. next dev picks it up at startup, a
// production build bakes it into the image.
const apiOrigin = process.env.API_ORIGIN ?? "http://localhost:8000";

const nextConfig: NextConfig = {
  output: "standalone",
  async rewrites() {
    return [
      { source: "/api/:path*", destination: `${apiOrigin}/api/:path*` },
      // The hosted file link points at /{host}/llms.txt, which production Caddy
      // routes to the API. Mirror that here so the same link resolves under
      // next dev and the dev compose stack. :host is a single segment, so this
      // only matches a two segment /{host}/llms.txt and cannot shadow /removal,
      // /site/{domain}, or /api/*.
      { source: "/:host/llms.txt", destination: `${apiOrigin}/:host/llms.txt` },
    ];
  },
};

export default nextConfig;

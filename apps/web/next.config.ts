import type { NextConfig } from "next";

import { securityHeaders } from "./lib/security-headers";

const config: NextConfig = {
  output: "standalone",
  poweredByHeader: false,
  reactStrictMode: true,
  transpilePackages: ["@dcs/ui", "@dcs/api-client", "@dcs/auth", "@dcs/cbm"],
  outputFileTracingRoot: new URL("../../", import.meta.url).pathname.replace(/^\/([A-Za-z]:)/, "$1"),
  // vega-canvas reaches for the optional node-canvas package; charts are drawn as SVG (ADR-0090), so it never loads.
  webpack(webpackConfig) {
    webpackConfig.resolve.alias = { ...webpackConfig.resolve.alias, canvas: false };
    return webpackConfig;
  },
  async headers() {
    return [{ source: "/:path*", headers: securityHeaders(process.env) }];
  },
};

export default config;

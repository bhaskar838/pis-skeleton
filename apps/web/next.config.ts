import type { NextConfig } from "next";

import { DRIVE_PICKER_PAGE, securityHeaders } from "./lib/security-headers";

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
    // A later rule's header replaces an earlier one's for the paths both match: S-08 alone may open drive pickers.
    return [
      { source: "/:path*", headers: securityHeaders(process.env) },
      { source: DRIVE_PICKER_PAGE, headers: securityHeaders(process.env, { drivePicker: true }) },
    ];
  },
};

export default config;

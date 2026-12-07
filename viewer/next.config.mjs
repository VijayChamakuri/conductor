/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  // Production: Caddy sends /playground/api/* straight to the API. In
  // development the viewer forwards them to a local API instead.
  async rewrites() {
    const api = process.env.CONDUCTOR_API_INTERNAL_URL || "http://127.0.0.1:8787";
    return [{ source: "/playground/api/:path*", destination: `${api}/playground/api/:path*` }];
  },
};

export default nextConfig;

const ORIGIN_HOST = "dns-origin.example.com";
const SECRET_PATH = "/dns-query/YOUR-SECRET-PATH";
const FALLBACK_DOH = "https://family.cloudflare-dns.com/dns-query";
const ORIGIN_TIMEOUT_MS = 2500;

export default {
  async fetch(request) {
    const url = new URL(request.url);

    // Keep everything except our exact secret DoH path hidden (404)
    if (url.pathname !== SECRET_PATH) {
      return new Response("Not Found", { status: 404 });
    }

    if (request.method !== "GET" && request.method !== "POST") {
      return new Response("Method Not Allowed", { status: 405 });
    }

    const bodyBytes = request.method === "POST" ? await request.arrayBuffer() : null;

    // 1. Primary: home AdGuard Home behind Cloudflare Tunnel
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), ORIGIN_TIMEOUT_MS);

      const originUrl = new URL(request.url);
      originUrl.hostname = ORIGIN_HOST;
      const originReq = new Request(originUrl.toString(), {
        method: request.method,
        headers: new Headers(request.headers),
        body: bodyBytes ? bodyBytes.slice(0) : undefined,
        signal: controller.signal,
      });

      const originResp = await fetch(originReq);
      clearTimeout(timer);

      if (originResp.status < 500) {
        const respHeaders = new Headers(originResp.headers);
        respHeaders.set("X-DNS-Backend", "home-adguard");
        return new Response(originResp.body, {
          status: originResp.status,
          headers: respHeaders,
        });
      }
    } catch (_) {
      // Origin timed out or unreachable -> fall through to fallback
    }

    // 2. Automatic failover: Cloudflare for Families DoH (adult + malware block, YouTube normal)
    const fallbackUrl = new URL(FALLBACK_DOH);
    if (request.method === "GET") {
      fallbackUrl.search = url.search;
    }

    const fbHeaders = new Headers();
    fbHeaders.set("Accept", "application/dns-message");
    if (request.method === "POST") {
      fbHeaders.set("Content-Type", "application/dns-message");
    }

    const fbResp = await fetch(fallbackUrl.toString(), {
      method: request.method,
      headers: fbHeaders,
      body: bodyBytes ? bodyBytes.slice(0) : undefined,
    });

    const outHeaders = new Headers(fbResp.headers);
    outHeaders.set("X-DNS-Backend", "fallback-cloudflare-family");
    return new Response(fbResp.body, {
      status: fbResp.status,
      headers: outHeaders,
    });
  },
};

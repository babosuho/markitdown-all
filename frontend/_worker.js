const BACKEND = "https://ksr.tail99f381.ts.net/markitdown";
const POST_ROUTES = new Set([
  "/api/convert",
  "/api/convert/zip",
  "/api/convert/url",
  "/api/convert/url-batch",
  "/api/crawl/discover",
  "/api/gdrive/upload",
]);

function errorResponse(detail, status) {
  return Response.json({ detail }, {
    status,
    headers: { "Cache-Control": "no-store" },
  });
}

export default {
  async fetch(request, env) {
    const { pathname } = new URL(request.url);
    if (!pathname.startsWith("/api/")) {
      return env.ASSETS.fetch(request);
    }

    const isHealth = request.method === "GET" && pathname === "/api/health";
    const isConversion = request.method === "POST" && POST_ROUTES.has(pathname);
    if (!isHealth && !isConversion) {
      return errorResponse("변환 API 경로를 찾을 수 없습니다.", 404);
    }

    const headers = new Headers();
    for (const name of ["Content-Type", "X-Gemini-API-Key"]) {
      const value = request.headers.get(name);
      if (value) headers.set(name, value);
    }

    try {
      const upstream = await fetch(BACKEND + pathname, {
        method: request.method,
        headers,
        body: isConversion ? request.body : undefined,
        redirect: "manual",
        signal: AbortSignal.timeout(55000),
      });
      const contentType = upstream.headers.get("Content-Type") || "";
      if (!/^(application\/json|application\/zip)\b/i.test(contentType)) {
        return errorResponse("변환 서버에 연결하지 못했습니다. 잠시 후 다시 시도해 주세요.", 502);
      }
      const responseHeaders = new Headers({
        "Content-Type": contentType,
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
      });
      const disposition = upstream.headers.get("Content-Disposition");
      if (disposition) responseHeaders.set("Content-Disposition", disposition);
      return new Response(upstream.body, { status: upstream.status, headers: responseHeaders });
    } catch {
      return errorResponse("변환 서버에 연결하지 못했습니다. 잠시 후 다시 시도해 주세요.", 502);
    }
  },
};

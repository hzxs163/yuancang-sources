// Password protection for the viewer (HTTP Basic Auth).
// Configure SITE_USER (default "admin") and SITE_PASS in the Pages project
// settings. Without SITE_PASS the site refuses to serve, so it never runs
// unprotected by accident.

function timingSafeEqual(a, b) {
  const ea = new TextEncoder().encode(a);
  const eb = new TextEncoder().encode(b);
  if (ea.length !== eb.length) return false;
  let diff = 0;
  for (let i = 0; i < ea.length; i++) diff |= ea[i] ^ eb[i];
  return diff === 0;
}

export async function onRequest({ request, env, next }) {
  // Import links (/entry/..., /multi/..., /all/... and /coll/...) are fetched by the
  // reader app, which cannot send a password; the data itself is public in
  // the repository.
  const path = new URL(request.url).pathname;
  if (path.startsWith("/entry/") || path.startsWith("/multi/") || path.startsWith("/all/") || path.startsWith("/coll/")) {
    return next();
  }

  const expectedPass = env.SITE_PASS;
  if (!expectedPass) {
    return new Response("SITE_PASS 未配置：请在 Pages 项目设置里添加环境变量。", {
      status: 503,
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    });
  }

  const header = request.headers.get("Authorization") || "";
  const [scheme, encoded] = header.split(" ");
  if (scheme === "Basic" && encoded) {
    let decoded = "";
    try {
      // atob yields a byte string; decode it as UTF-8 so non-ASCII passwords work
      const bytes = Uint8Array.from(atob(encoded), (c) => c.charCodeAt(0));
      decoded = new TextDecoder().decode(bytes);
    } catch {}
    const sep = decoded.indexOf(":");
    const user = sep >= 0 ? decoded.slice(0, sep) : "";
    const pass = sep >= 0 ? decoded.slice(sep + 1) : "";
    if (timingSafeEqual(user, env.SITE_USER || "admin") && timingSafeEqual(pass, expectedPass)) {
      return next();
    }
  }

  return new Response("需要登录", {
    status: 401,
    headers: {
      "WWW-Authenticate": 'Basic realm="yuancang", charset="UTF-8"',
      "Content-Type": "text/plain; charset=utf-8",
    },
  });
}

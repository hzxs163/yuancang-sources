// Merged import endpoint for Legado:
//   /all/booksource.json            -> all sites' book sources
//   /all/booksource.json?site=yck   -> one site only
//   /all/subscribe.json             -> all subscription sources
// Public on purpose: the reader app cannot send the site password, and the
// data is public in the repository anyway.

const FILES = { booksource: "book", subscribe: "sub" };

export async function onRequestGet({ params, env, request }) {
  const kind = FILES[String(params.kind).replace(/\.json$/, "")];
  if (!kind) return new Response("bad request", { status: 400 });
  const site = new URL(request.url).searchParams.get("site");

  const indexRes = await env.ASSETS.fetch(new URL("/data/index.json", request.url));
  if (!indexRes.ok) return new Response("data not built yet", { status: 404 });
  const index = await indexRes.json();

  const merged = [];
  for (const item of index[kind] || []) {
    if (site && item.site !== site) continue;
    const res = await env.ASSETS.fetch(new URL(`/data/${item.file}`, request.url));
    if (!res.ok) continue;
    const chunk = await res.json();
    if (Array.isArray(chunk)) merged.push(...chunk);
  }
  return new Response(JSON.stringify(merged), {
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}

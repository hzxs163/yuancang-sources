// Serves one entry as a Legado-importable JSON array:
//   /entry/book-yck-00.json/123  ->  [ <123rd entry of that chunk file> ]
// The viewer builds these links, so single-source import works without
// downloading the whole list. Public on purpose: Legado cannot send the
// site password. The data is public in the repository anyway.

// chunk files are named <kind>-<site>-<part>.json
const CHUNK_RE = /^(book|sub)-[a-z0-9]+-\d{2}\.json$/;

export async function onRequestGet({ params, env, request }) {
  const chunk = String(params.chunk || "");
  const pos = Number(params.pos);
  if (!CHUNK_RE.test(chunk) || !Number.isInteger(pos) || pos < 0) {
    return new Response("bad request", { status: 400 });
  }
  const res = await env.ASSETS.fetch(new URL(`/data/${chunk}`, request.url));
  if (!res.ok) return new Response("chunk not found", { status: 404 });
  const list = await res.json();
  if (!Array.isArray(list) || pos >= list.length) {
    return new Response("entry not found", { status: 404 });
  }
  return new Response(JSON.stringify([list[pos]]), {
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}

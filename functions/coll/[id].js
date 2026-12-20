// Serves one curated collection as a Legado-importable JSON array:
//   /coll/ace3adf2-1c01-....json  ->  [ ...the collection's entries... ]
// collections.json (written by the crawler next to the chunk files) maps the
// id to its chunk files; their bytes stream straight through inside brackets
// exactly like /all/, so a 20k-entry collection never sits in Worker memory.
// Public on purpose: Legado cannot send the site password (same as /entry/,
// /multi/ and /all/), and the data is public in the repository anyway.

const JSON_HEADERS = { "Content-Type": "application/json; charset=utf-8" };

// collection ids are UUIDs
const ID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

export async function onRequestGet({ params, env, request }) {
  const id = String(params.id || "").replace(/\.json$/, "");
  if (!ID_RE.test(id)) return new Response("bad request", { status: 400 });
  const indexRes = await env.ASSETS.fetch(new URL("/data/collections.json", request.url));
  if (!indexRes.ok) return new Response("collections not built yet", { status: 404 });
  const coll = (await indexRes.json()).find((c) => c.id === id);
  if (!coll) return new Response("collection not found", { status: 404 });

  const { readable, writable } = new TransformStream();
  (async () => {
    const writer = writable.getWriter();
    try {
      const enc = new TextEncoder();
      const write = (s) => writer.write(enc.encode(s));
      await write("[");
      let first = true;
      for (const file of coll.files) {
        const res = await env.ASSETS.fetch(new URL(`/data/${file}`, request.url));
        if (!res.ok || !res.body) throw new Error(`chunk missing: ${file}`);
        if (!first) await write(",");
        first = false;
        const reader = res.body.getReader();
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          await writer.write(value);
        }
      }
      await write("]");
      writer.close();
    } catch (err) {
      await writer.abort(err);
    }
  })();
  return new Response(readable, { headers: JSON_HEADERS });
}

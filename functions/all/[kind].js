// Merged import endpoint for Legado:
//   /all/booksource.json            -> all sites' book sources
//   /all/booksource.json?site=yck   -> one site only
//   /all/subscribe.json             -> all subscription sources
// Public on purpose: the reader app cannot send the site password, and the
// data is public in the repository anyway.
//
// Chunk files store entries as JSON Lines whose lines are separated by ",\n",
// so a merged list is just "[" + chunk + "," + chunk + ... + "]" — the bytes
// stream straight through with no per-byte rewriting, keeping CPU use near
// zero even with hundreds of MB of sources. The merged list also never exists
// in Worker memory, which a plain JSON.parse/stringify of tens of thousands
// of entries would blow past the 128 MiB limit.

const FILES = { booksource: "book", subscribe: "sub" };

const JSON_HEADERS = { "Content-Type": "application/json; charset=utf-8" };

export async function onRequestGet({ params, env, request }) {
  const kind = FILES[String(params.kind).replace(/\.json$/, "")];
  if (!kind) return new Response("bad request", { status: 400 });
  const site = new URL(request.url).searchParams.get("site");

  const indexRes = await env.ASSETS.fetch(new URL("/data/index.json", request.url));
  if (!indexRes.ok) return new Response("data not built yet", { status: 404 });
  const index = await indexRes.json();
  const files = (index[kind] || []).filter((i) => !site || i.site === site);
  if (!files.length) return new Response("[]", { headers: JSON_HEADERS });

  const { readable, writable } = new TransformStream();
  (async () => {
    const writer = writable.getWriter();
    try {
      const enc = new TextEncoder();
      const write = (s) => writer.write(enc.encode(s));
      await write("[");
      let first = true;
      for (const item of files) {
        const res = await env.ASSETS.fetch(new URL(`/data/${item.file}`, request.url));
        if (!res.ok || !res.body) throw new Error(`chunk missing: ${item.file}`);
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

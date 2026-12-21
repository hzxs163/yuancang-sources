// Serves one entry as a Legado-importable JSON array:
//   /entry/book-yck-00.json/123  ->  [ <123rd line of that chunk file> ]
// The viewer builds these links, so single-source import works without
// downloading the whole list. Public on purpose: Legado cannot send the
// site password. The data is public in the repository anyway.
//
// Chunk files are JSON Lines, so this counts line boundaries in the byte
// stream (native indexOf, no decoding) and decodes only the requested line —
// a chunk can be 20 MiB and the Worker never materializes it as a string.

// chunk files are named <kind>-<site>-<part>.json
const CHUNK_RE = /^(book|sub)-[a-z0-9]+-\d{2,}\.json$/;

async function entryAt(res, pos) {
  const reader = res.body.getReader();
  let carry = new Uint8Array(0); // trailing bytes of an unfinished line
  let count = -1; // complete non-empty lines seen so far
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    let buf = value;
    if (carry.length) {
      buf = new Uint8Array(carry.length + value.length);
      buf.set(carry, 0);
      buf.set(value, carry.length);
    }
    let start = 0;
    let nl;
    while ((nl = buf.indexOf(10, start)) >= 0) {
      if (nl > start) {
        count++;
        if (count === pos) return new TextDecoder().decode(buf.subarray(start, nl));
      }
      start = nl + 1;
    }
    carry = buf.subarray(start);
  }
  // a file that ends without a newline leaves its last line in carry
  if (carry.length && ++count === pos) return new TextDecoder().decode(carry);
  return null;
}

export async function onRequestGet({ params, env, request }) {
  const chunk = String(params.chunk || "");
  const pos = Number(params.pos);
  if (!CHUNK_RE.test(chunk) || !Number.isInteger(pos) || pos < 0) {
    return new Response("bad request", { status: 400 });
  }
  const res = await env.ASSETS.fetch(new URL(`/data/${chunk}`, request.url));
  if (!res.ok || !res.body) return new Response("chunk not found", { status: 404 });
  let line = await entryAt(res, pos);
  if (line === null) return new Response("entry not found", { status: 404 });
  // tolerate CRLF, then drop the comma separating this line from the next
  line = line.replace(/\r$/, "");
  if (line.endsWith(",")) line = line.slice(0, -1);
  return new Response(`[${line}]`, {
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
}

// Serves exactly the selected entries as one Legado-importable JSON array:
//   /multi/booksource.json?refs=book-yck-00.json:3,7;book-yck-01.json:2
// The viewer builds these links for the "导入选中源" button. Public on
// purpose: Legado cannot send the site password (same as /entry/ and /all/).
//
// Chunk files are JSON Lines, so each chunk is streamed once, counting line
// boundaries in the byte stream (native indexOf, no decoding), and only the
// requested lines are decoded and written to the response - a selection never
// has to fit in Worker memory as a whole.

const JSON_HEADERS = { "Content-Type": "application/json; charset=utf-8" };

// chunk files are named <kind>-<site>-<part>.json
const CHUNK_RE = /^(book|sub)-[a-z0-9]+-\d{2,}\.json$/;

// refs is a few bytes per entry, but the request line has a size limit
const MAX_ENTRIES = 5000;

function parseRefs(refs) {
  // "chunk:pos,pos;chunk:pos" -> Map(chunk -> Set(pos)), in first-seen order
  const byChunk = new Map();
  let count = 0;
  for (const group of refs.split(";")) {
    if (!group) continue;
    const sep = group.indexOf(":");
    if (sep < 0) return null;
    const chunk = group.slice(0, sep);
    if (!CHUNK_RE.test(chunk)) return null;
    for (const part of group.slice(sep + 1).split(",")) {
      if (!part) continue;
      const pos = Number(part);
      if (!Number.isInteger(pos) || pos < 0) return null;
      if (!byChunk.has(chunk)) byChunk.set(chunk, new Set());
      byChunk.get(chunk).add(pos);
      count++;
    }
  }
  return count && count <= MAX_ENTRIES ? byChunk : null;
}

// yields the requested lines of one chunk, in file order
async function* linesAt(body, positions) {
  const reader = body.getReader();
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
        if (positions.has(count)) yield new TextDecoder().decode(buf.subarray(start, nl));
      }
      start = nl + 1;
    }
    carry = buf.subarray(start);
  }
  // a file that ends without a newline leaves its last line in carry
  if (carry.length && positions.has(++count)) yield new TextDecoder().decode(carry);
}

export async function onRequestGet({ params, env, request }) {
  const kind = String(params.kind).replace(/\.json$/, "");
  const prefix = { booksource: "book-", subscribe: "sub-" }[kind];
  if (!prefix) return new Response("bad request", { status: 400 });
  const refs = new URL(request.url).searchParams.get("refs") || "";
  const byChunk = parseRefs(refs);
  if (!byChunk) return new Response("bad refs", { status: 400 });
  for (const chunk of byChunk.keys()) {
    if (!chunk.startsWith(prefix)) return new Response("bad refs", { status: 400 });
  }

  const { readable, writable } = new TransformStream();
  (async () => {
    const writer = writable.getWriter();
    const enc = new TextEncoder();
    try {
      await writer.write(enc.encode("["));
      let first = true;
      for (const [chunk, positions] of byChunk) {
        const res = await env.ASSETS.fetch(new URL(`/data/${chunk}`, request.url));
        if (!res.ok || !res.body) throw new Error(`chunk missing: ${chunk}`);
        for await (const line of linesAt(res.body, positions)) {
          // tolerate CRLF, then drop the comma separating this line from the next
          const clean = line.replace(/\r$/, "");
          const entry = clean.endsWith(",") ? clean.slice(0, -1) : clean;
          await writer.write(enc.encode((first ? "" : ",") + entry));
          first = false;
        }
      }
      await writer.write(enc.encode("]"));
      writer.close();
    } catch (err) {
      await writer.abort(err);
    }
  })();
  return new Response(readable, { headers: JSON_HEADERS });
}

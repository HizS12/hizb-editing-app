// The laptop's current address. The editing itself runs on the laptop (GPU + the owner's Claude
// plan); its public tunnel URL changes on every restart, so the laptop reports it here and the
// phone app asks here first.
//   GET  -> { url, updated }  (public: the URL alone grants nothing, every laptop API needs the key)
//   POST -> { url }  with header x-register-secret (only the laptop has it)
import { get, put } from "@vercel/blob";
import { timingSafeEqual } from "node:crypto";

const PATH = "backend/current.json";
const ALLOWED = /^https:\/\/[a-z0-9-]+\.(trycloudflare\.com|ts\.net)$/;
const NO_STORE = { "cache-control": "no-store" };

function sameSecret(given) {
  const want = process.env.REGISTER_SECRET || "";
  if (!want || !given || given.length !== want.length) return false;
  return timingSafeEqual(Buffer.from(given), Buffer.from(want));
}

export async function GET() {
  try {
    const r = await get(PATH, { access: "private", useCache: false });
    if (!r || r.statusCode !== 200) return Response.json({ url: null }, { headers: NO_STORE });
    const data = JSON.parse(await new Response(r.stream).text());
    return Response.json({ url: data.url, updated: data.updated }, { headers: NO_STORE });
  } catch {
    return Response.json({ url: null }, { headers: NO_STORE });
  }
}

export async function POST(request) {
  if (!sameSecret(request.headers.get("x-register-secret"))) {
    return new Response("forbidden", { status: 403 });
  }
  const { url } = await request.json().catch(() => ({}));
  if (!ALLOWED.test(url || "")) return new Response("bad url", { status: 400 });
  await put(PATH, JSON.stringify({ url, updated: Date.now() }), {
    access: "private", allowOverwrite: true, addRandomSuffix: false, contentType: "application/json",
  });
  return Response.json({ ok: true });
}

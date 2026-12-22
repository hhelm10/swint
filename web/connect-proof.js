// The page's half of `swint login`: PROTOCOL.md, section 1.6. No dependencies, and served by the console exactly as it stands here,
// so that anybody can compare the two.

const text = new TextEncoder();
export const b64u = (bytes) => btoa(String.fromCharCode(...bytes)).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
export const unb64u = (s) => Uint8Array.from(atob(s.replaceAll('-', '+').replaceAll('_', '/')), (c) => c.charCodeAt(0));

/** Each field with its length in front, 4 bytes, the highest first. So no two lists of fields give the same message. */
export function message(...fields) {
  const parts = fields.map((x) => (typeof x === 'string' ? text.encode(x) : x));
  const out = new Uint8Array(parts.reduce((n, x) => n + 4 + x.length, 0)), view = new DataView(out.buffer);
  let at = 0;
  for (const x of parts) { view.setUint32(at, x.length); out.set(x, at + 4); at += 4 + x.length; }
  return out;
}

const keyOf = (secret) => crypto.subtle.importKey('raw', secret, { name: 'HMAC', hash: 'SHA-256' }, false, ['sign', 'verify']);

/** What stands after # in the link: the code that the person compares, and the secret that swint never gets. Null if it is no such link. */
export function link(hash) {
  const m = /^#([2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4})\.([A-Za-z0-9_-]{22})$/.exec(hash);
  return m && { code: m[1], secret: unb64u(m[2]) };
}

/** Whether the terminal that made this link also said what swint says it did. */
export async function fromTerminal({ code, secret }, { prefix, sha256, machine, user, proof }) {
  if (!/^[A-Za-z0-9_-]{43}$/.test(proof)) return false;
  return crypto.subtle.verify('HMAC', await keyOf(secret), unb64u(proof), message('swint-connect-v1 terminal', code, prefix, sha256, machine, user));
}

/** The page's answer to that terminal. */
export async function answer({ code, secret }, { prefix, sha256 }, { account, project, pins }) {
  const said = text.encode(JSON.stringify({ v: 1, account, project, pins }));
  const mac = await crypto.subtle.sign('HMAC', await keyOf(secret), message('swint-connect-v1 page', code, prefix, sha256, said));
  return { said: b64u(said), proof: b64u(new Uint8Array(mac)) };
}

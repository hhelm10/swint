// node --test web/
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { answer, b64u, fromTerminal, link, message, unb64u } from './connect-proof.js';

const v = JSON.parse(readFileSync(new URL('../client/tests/vectors/connect.json', import.meta.url), 'utf8'));
const at = link(new URL(v.link).hash), asked = { prefix: v.prefix, sha256: v.sha256, machine: v.terminal.machine, user: v.terminal.user, proof: v.terminal.proof };
const hex = (x) => Buffer.from(x).toString('hex');

test('the shared example', async () => {
  assert.equal(at.code, v.code);
  assert.equal(b64u(at.secret), v.K);
  assert.equal(hex(message('swint-connect-v1 terminal', v.code, v.prefix, v.sha256, v.terminal.machine, v.terminal.user)), v.terminal.message);
  assert.equal(hex(message('swint-connect-v1 page', v.code, v.prefix, v.sha256, unb64u(v.page.said))), v.page.message);
  assert.ok(await fromTerminal(at, asked));
});

test('one thing changed, and the terminal did not say it', async () => {
  for (const change of [{ machine: 'ada-lapto' }, { user: 'x' }, { prefix: 'm0123456789abcdee' }, { sha256: '0'.repeat(64) }, { proof: v.page.proof }, { proof: '' }]) assert.equal(await fromTerminal(at, { ...asked, ...change }), false);
  assert.equal(await fromTerminal({ ...at, code: 'AAAA-AAAA' }, asked), false);
  assert.equal(await fromTerminal({ ...at, secret: new Uint8Array(16) }, asked), false);
  assert.equal(await fromTerminal(at, { ...asked, machine: 'ada-laptopa', user: 'da ü' }), false);      // moved from one field to the next
});

test('the answer', async () => {
  const said = JSON.parse(Buffer.from(unb64u(v.page.said)).toString()), a = await answer(at, v, said);
  assert.deepEqual(JSON.parse(Buffer.from(unb64u(a.said)).toString()), said);
  const { createHmac } = await import('node:crypto');
  assert.equal(a.proof, createHmac('sha256', at.secret).update(message('swint-connect-v1 page', v.code, v.prefix, v.sha256, unb64u(a.said))).digest('base64url'));
});

test('what is no link', () => {
  for (const x of ['', '#', '#KQXT-7M2P', '#KQXT-7M2P.', `#KQXT-7M20.${v.K}`, `#kqxt-7m2p.${v.K}`, `#KQXT-7M2P.${v.K}x`, `#KQXT-7M2P.${v.K}\n`]) assert.equal(link(x), null);
});

// Sandbox entrypoint for the Crescent Theta Desk entry (make.fun program/v1, Node 22, stdlib only).
// The grader stages the bind file at /bot/PREDICTED.json and runs this offline twice; both runs
// must leave a byte-identical /output/PREDICTED.json. Live option trading runs in bot/trader.py
// on the operator's own host - it never runs inside this sandbox.

import { copyFileSync, mkdirSync, readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';

const botDir = process.env.MAKEFUN_BOT_DIR ?? '/bot';
const outDir = process.env.MAKEFUN_OUTPUT_DIR ?? '/output';
const source = join(botDir, 'PREDICTED.json');
const target = join(outDir, 'PREDICTED.json');

mkdirSync(outDir, { recursive: true });

// Refuse to stage anything that is not a well-formed bind receipt: the grader reads the
// mf1 nonce and the signature from /output/PREDICTED.json, so a mangled copy is worse
// than a loud failure here.
const raw = readFileSync(source, 'utf8');
const bind = JSON.parse(raw);
if (typeof bind.handle !== 'string' || bind.handle.length === 0) {
  throw new Error('PREDICTED.json names no agent handle');
}
const order = bind.order;
if (!order || typeof order !== 'object' || typeof order.client_order_id !== 'string') {
  throw new Error('PREDICTED.json holds no bind order');
}
if (!/^mf1:[a-z2-7]{40}$/.test(order.client_order_id)) {
  throw new Error('bind order client_order_id is not an mf1:<40 base32> nonce');
}
const receipt = bind.receipt;
if (!receipt || typeof receipt !== 'object' || typeof receipt.signature !== 'string' || receipt.signature.length === 0) {
  throw new Error('PREDICTED.json holds no signed receipt');
}

copyFileSync(source, target);
const copied = statSync(target).size;
if (copied !== Buffer.byteLength(raw, 'utf8')) {
  throw new Error('PREDICTED.json copy was not byte-whole');
}
console.log(`staged PREDICTED.json for @${bind.handle} (${copied} bytes)`);

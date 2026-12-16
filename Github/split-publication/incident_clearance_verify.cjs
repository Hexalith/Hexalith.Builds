'use strict';

const {createPublicKey, verify} = require('node:crypto');
const {readFileSync} = require('node:fs');

const input = JSON.parse(readFileSync(0, 'utf8'));
const rawKey = Buffer.from(input.public_key, 'base64');
const signature = Buffer.from(input.signature, 'base64');
if (rawKey.length !== 32 || signature.length !== 64) process.exit(1);

// RFC 8410 SubjectPublicKeyInfo prefix for one raw Ed25519 public key.
const prefix = Buffer.from('302a300506032b6570032100', 'hex');
const publicKey = createPublicKey({key: Buffer.concat([prefix, rawKey]), format: 'der', type: 'spki'});
process.exitCode = verify(null, Buffer.from(input.message, 'base64'), publicKey, signature) ? 0 : 1;

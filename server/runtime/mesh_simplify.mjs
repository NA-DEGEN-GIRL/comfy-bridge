// Private binary pipe for the worker. meshoptimizer 1.1.1 (see meshopt-LICENSE.md).
import fs from 'node:fs';
import { MeshoptSimplifier } from './meshopt_simplifier.mjs';
const bytes = fs.readFileSync(0);
const [n, count, target] = new Uint32Array(bytes.buffer, bytes.byteOffset, 3);
if (bytes.byteLength !== 12 + 20 * n + 4 * count) throw Error('Bad simplification request');
const positions = new Float32Array(bytes.buffer, bytes.byteOffset + 12, 3 * n);
const uv = new Float32Array(bytes.buffer, bytes.byteOffset + 12 + 12 * n, 2 * n);
const indices = new Uint32Array(bytes.buffer, bytes.byteOffset + 12 + 20 * n, count);
await MeshoptSimplifier.ready;
// Preserve borders and UV discontinuities. Only existing vertices can survive.
const [result] = MeshoptSimplifier.simplifyWithAttributes(
    indices, positions, 3, uv, 2, [0.5, 0.5], null, target, 1, ['LockBorder']);
fs.writeFileSync(1, Buffer.from(result.buffer, result.byteOffset, result.byteLength));

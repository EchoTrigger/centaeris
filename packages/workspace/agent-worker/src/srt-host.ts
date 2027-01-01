import { Socket } from 'node:net';
import { SrtBackend } from './srt.js';

const peer = new Socket({ fd: 0, readable: true, writable: true, allowHalfOpen: true });
peer.on('error', () => peer.destroy());
await SrtBackend.serve(peer).catch(() => peer.destroy());

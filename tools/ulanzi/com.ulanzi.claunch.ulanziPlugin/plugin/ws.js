// A WebSocket client with no dependencies (claunch-h2fou).
//
// Ulanzi Studio runs plugins on its own node (20.12 on the machine this was
// written on), which has no global WebSocket, and the plugin carries no
// node_modules. This is the client side of RFC 6455 for text frames: the
// handshake, masked writes, fragmented reads, ping/pong and close.
"use strict";

const net = require("net");
const crypto = require("crypto");
const EventEmitter = require("events");

const GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

function encodeFrame(opcode, payload) {
  const body = Buffer.isBuffer(payload) ? payload : Buffer.from(String(payload), "utf8");
  const len = body.length;
  let head;
  if (len < 126) {
    head = Buffer.alloc(2);
    head[1] = 0x80 | len;
  } else if (len < 65536) {
    head = Buffer.alloc(4);
    head[1] = 0x80 | 126;
    head.writeUInt16BE(len, 2);
  } else {
    head = Buffer.alloc(10);
    head[1] = 0x80 | 127;
    head.writeBigUInt64BE(BigInt(len), 2);
  }
  head[0] = 0x80 | opcode;
  const mask = crypto.randomBytes(4);
  const out = Buffer.alloc(len);
  for (let i = 0; i < len; i++) out[i] = body[i] ^ mask[i & 3];
  return Buffer.concat([head, mask, out]);
}

/* Frames out of `buf`: [{fin, opcode, payload}], and the bytes left over. */
function decodeFrames(buf) {
  const frames = [];
  let at = 0;
  for (;;) {
    if (buf.length - at < 2) break;
    const b0 = buf[at];
    const b1 = buf[at + 1];
    let len = b1 & 0x7f;
    let off = at + 2;
    if (len === 126) {
      if (buf.length - off < 2) break;
      len = buf.readUInt16BE(off);
      off += 2;
    } else if (len === 127) {
      if (buf.length - off < 8) break;
      len = Number(buf.readBigUInt64BE(off));
      off += 8;
    }
    const masked = (b1 & 0x80) !== 0;
    let mask = null;
    if (masked) {
      if (buf.length - off < 4) break;
      mask = buf.subarray(off, off + 4);
      off += 4;
    }
    if (buf.length - off < len) break;
    let payload = Buffer.from(buf.subarray(off, off + len));
    if (mask) for (let i = 0; i < len; i++) payload[i] ^= mask[i & 3];
    frames.push({ fin: (b0 & 0x80) !== 0, opcode: b0 & 0x0f, payload });
    at = off + len;
  }
  return { frames, rest: buf.subarray(at) };
}

class WsClient extends EventEmitter {
  constructor(url) {
    super();
    const u = new URL(url);
    this.host = u.hostname;
    this.port = Number(u.port || 80);
    this.path = (u.pathname || "/") + (u.search || "");
    this.socket = null;
    this.open = false;
    this._buf = Buffer.alloc(0);
    this._parts = [];
    this._partOp = 0;
  }

  connect() {
    const key = crypto.randomBytes(16).toString("base64");
    const expect = crypto.createHash("sha1").update(key + GUID).digest("base64");
    let shaken = false;
    const sock = net.connect(this.port, this.host);
    this.socket = sock;
    sock.on("connect", () => {
      sock.write(
        `GET ${this.path} HTTP/1.1\r\nHost: ${this.host}:${this.port}\r\n` +
        "Upgrade: websocket\r\nConnection: Upgrade\r\n" +
        `Sec-WebSocket-Key: ${key}\r\nSec-WebSocket-Version: 13\r\n\r\n`);
    });
    sock.on("data", (chunk) => {
      this._buf = Buffer.concat([this._buf, chunk]);
      if (!shaken) {
        const end = this._buf.indexOf("\r\n\r\n");
        if (end < 0) return;
        const head = this._buf.subarray(0, end).toString("latin1");
        this._buf = this._buf.subarray(end + 4);
        const ok = /^HTTP\/1\.1 101/.test(head) &&
          new RegExp(`^sec-websocket-accept:\\s*${expect.replace(/[+/=]/g, "\\$&")}\\s*$`, "im").test(head);
        if (!ok) {
          this.emit("error", new Error("handshake refused: " + head.split("\r\n")[0]));
          sock.destroy();
          return;
        }
        shaken = true;
        this.open = true;
        this.emit("open");
      }
      this._read();
    });
    sock.on("error", (err) => this.emit("error", err));
    sock.on("close", () => {
      const was = this.open || shaken;
      this.open = false;
      this.emit("close", was);
    });
    return this;
  }

  _read() {
    const { frames, rest } = decodeFrames(this._buf);
    this._buf = rest;
    for (const f of frames) {
      if (f.opcode === 0x9) { this._write(0xa, f.payload); continue; }
      if (f.opcode === 0xa) continue;
      if (f.opcode === 0x8) { this._write(0x8, f.payload.subarray(0, 2)); this.socket.end(); continue; }
      if (f.opcode === 0x1 || f.opcode === 0x2) { this._partOp = f.opcode; this._parts = []; }
      this._parts.push(f.payload);
      if (f.fin) {
        const whole = Buffer.concat(this._parts);
        this._parts = [];
        if (this._partOp === 0x1) this.emit("message", whole.toString("utf8"));
      }
    }
  }

  _write(opcode, payload) {
    if (!this.socket || this.socket.destroyed) return false;
    this.socket.write(encodeFrame(opcode, payload));
    return true;
  }

  send(text) {
    return this.open ? this._write(0x1, text) : false;
  }

  close() {
    if (this.open) this._write(0x8, Buffer.from([0x03, 0xe8]));
    this.open = false;
    if (this.socket) this.socket.end();
  }
}

module.exports = { WsClient, encodeFrame, decodeFrames };

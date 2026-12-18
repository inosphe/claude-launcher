/* A key's text drawn into a 144x144 PNG (claunch-h2fou).

   Ulanzi Studio 3.4.16 showed none of the text the plugin sent as a state's
   textData, so the plugin draws the text itself and sends the image (state
   type 1, a data: URL). No dependencies: a 5x8 bitmap font for printable
   ASCII, scaled by whole pixels, and a PNG writer on node's zlib. */
"use strict";
const zlib = require("zlib");

const SIZE = 144;

// Columns of each glyph, least significant bit at the top (8 rows).
const FONT = {};
const ASCII = [
  "0000000000", "00005f0000", "0007000700", "147f147f14", "242a7f2a12", "2313086462",
  "3649562050", "0008070300", "001c224100", "0041221c00", "2a1c7f1c2a", "08083e0808",
  "0080703000", "0808080808", "0000606000", "2010080402", "3e5149453e", "00427f4000",
  "7249494946", "2141494d33", "1814127f10", "2745454539", "3c4a494931", "4121110907",
  "3649494936", "464949291e", "0000140000", "0040340000", "0008142241", "1414141414",
  "0041221408", "0201590906", "3e415d594e", "7c1211127c", "7f49494936", "3e41414122",
  "7f4141413e", "7f49494941", "7f09090901", "3e41415173", "7f0808087f", "00417f4100",
  "2040413f01", "7f08142241", "7f40404040", "7f021c027f", "7f0408107f", "3e4141413e",
  "7f09090906", "3e4151215e", "7f09192946", "2649494932", "03017f0103", "3f4040403f",
  "1f2040201f", "3f4038403f", "6314081463", "0304780403", "6159494d43",
  "007f414141", "0204081020", "004141417f", "0402010204", "4040404040", "0003070800",
  "2054547840", "7f28444438", "3844444428", "384444287f", "3854545418", "00087e0902",
  "18a4a49c78", "7f08040478", "00447d4000", "2040403d00", "7f10284400", "00417f4000",
  "7c04780478", "7c08040478", "3844444438", "fc18242418", "18242418fc", "7c08040408",
  "4854545424", "04043f4424", "3c4040207c", "1c2040201c", "3c4030403c", "4428102844",
  "4c9090907c", "4464544c44", "0008364100", "0000770000", "0041360800", "0201020402",
];
ASCII.forEach((hex, i) => {
  FONT[String.fromCharCode(32 + i)] = [0, 2, 4, 6, 8].map((j) => parseInt(hex.slice(j, j + 2), 16));
});
FONT["\u25c0"] = [0x08, 0x1c, 0x3e, 0x7f, 0x00];   // ◀
FONT["\u25b6"] = [0x7f, 0x3e, 0x1c, 0x08, 0x00];   // ▶
FONT["\u2026"] = [0x40, 0x00, 0x40, 0x00, 0x40];   // …
FONT["\u00b7"] = [0x00, 0x00, 0x08, 0x00, 0x00];   // ·

function glyph(ch) { return FONT[ch] || FONT["?"]; }

function rgba(hex) {
  const h = String(hex || "").replace("#", "");
  return [0, 2, 4].map((i) => parseInt(h.slice(i, i + 2), 16) || 0).concat(255);
}

class Canvas {
  constructor(bg) {
    this.px = Buffer.alloc(SIZE * SIZE * 4);
    const c = rgba(bg);
    const r = 20;
    for (let y = 0; y < SIZE; y++) {
      for (let x = 0; x < SIZE; x++) {
        const cx = Math.min(Math.max(x, r), SIZE - 1 - r);
        const cy = Math.min(Math.max(y, r), SIZE - 1 - r);
        if ((x - cx) ** 2 + (y - cy) ** 2 <= r * r) this.set(x, y, c);
      }
    }
  }
  set(x, y, c) {
    if (x < 0 || y < 0 || x >= SIZE || y >= SIZE) return;
    const o = (y * SIZE + x) * 4;
    this.px[o] = c[0]; this.px[o + 1] = c[1]; this.px[o + 2] = c[2]; this.px[o + 3] = c[3];
  }
  /* One line centred at row `top`, `scale` pixels per font pixel. */
  text(line, top, scale, color) {
    const c = rgba(color);
    const chars = Array.from(line);
    const width = chars.length * 6 * scale - scale;
    let x0 = Math.floor((SIZE - width) / 2);
    for (const ch of chars) {
      const cols = glyph(ch);
      cols.forEach((bits, cx) => {
        for (let cy = 0; cy < 8; cy++) {
          if (!(bits & (1 << cy))) continue;
          for (let dy = 0; dy < scale; dy++) {
            for (let dx = 0; dx < scale; dx++) this.set(x0 + cx * scale + dx, top + cy * scale + dy, c);
          }
        }
      });
      x0 += 6 * scale;
    }
  }
  png() {
    const rows = [];
    for (let y = 0; y < SIZE; y++) {
      rows.push(Buffer.from([0]), this.px.subarray(y * SIZE * 4, (y + 1) * SIZE * 4));
    }
    const chunk = (kind, data) => {
      const len = Buffer.alloc(4); len.writeUInt32BE(data.length);
      const body = Buffer.concat([Buffer.from(kind), data]);
      const crc = Buffer.alloc(4); crc.writeUInt32BE(crc32(body));
      return Buffer.concat([len, body, crc]);
    };
    const ihdr = Buffer.alloc(13);
    ihdr.writeUInt32BE(SIZE, 0); ihdr.writeUInt32BE(SIZE, 4);
    ihdr[8] = 8; ihdr[9] = 6;
    return Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
      chunk("IHDR", ihdr), chunk("IDAT", zlib.deflateSync(Buffer.concat(rows))), chunk("IEND", Buffer.alloc(0))]);
  }
}

let CRC_TABLE = null;
function crc32(buf) {
  if (!CRC_TABLE) {
    CRC_TABLE = new Int32Array(256);
    for (let n = 0; n < 256; n++) {
      let c = n;
      for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
      CRC_TABLE[n] = c;
    }
  }
  let c = -1;
  for (const b of buf) c = CRC_TABLE[(c ^ b) & 0xff] ^ (c >>> 8);
  return (c ^ -1) >>> 0;
}

/* The largest whole scale (2..max) at which `line` fits the key; a line
   that does not fit at 2 is cut with an ellipsis. */
function fit(line, max) {
  const room = SIZE - 12;
  for (let s = max; s >= 2; s--) if (Array.from(line).length * 6 * s - s <= room) return { line, scale: s };
  const n = Math.floor((room + 2) / 12) - 1;
  return { line: Array.from(line).slice(0, n).join("") + "\u2026", scale: 2 };
}

/* The key image for `text` (lines separated by \n): the first line is the
   key's name, the second its value, large; a third line, small. */
function keyImage(text, bg) {
  const lines = String(text || "").split("\n").slice(0, 3);
  const cv = new Canvas(bg);
  const head = fit(lines[0] || "", 3);
  cv.text(head.line, 14, head.scale, "#9fb4ff");
  if (lines[1] !== undefined) {
    const v = fit(lines[1], lines.length > 2 ? 3 : 5);
    cv.text(v.line, lines.length > 2 ? 56 : 72 - v.scale * 4 + 10, v.scale, "#ffffff");
  }
  if (lines[2] !== undefined) {
    const w = fit(lines[2], 2);
    cv.text(w.line, 104, w.scale, "#c8c8c8");
  }
  return "data:image/png;base64," + cv.png().toString("base64");
}

module.exports = { keyImage, Canvas, fit, crc32, SIZE };

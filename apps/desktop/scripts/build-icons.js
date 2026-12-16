#!/usr/bin/env node
// Build the desktop app icons from the Zof mark in web/public/favicon.svg.
//
//   node scripts/build-icons.js          write icons/ (icon.png/.ico/.icns/.svg,
//                                        zof-mark.svg, zof-mark-dark.svg)
//   node scripts/build-icons.js --check  exit 1 if a checked-in icon is stale
//
// Pure Node (zlib only): it rasterizes the mark's polygons itself and writes
// PNG, ICO (PNG entries) and ICNS (PNG entries), so no image tools or
// downloads are needed on any OS.

"use strict";

const fs = require("node:fs");
const path = require("node:path");
const zlib = require("node:zlib");

const SOURCE_SVG = path.join(__dirname, "..", "..", "web", "public", "favicon.svg");
const ICONS_DIR = path.join(__dirname, "..", "icons");

const PLATE = [15, 15, 15]; // #0f0f0f, the mark colour in light mode
const MARK = [255, 255, 255];
const PLATE_LIGHT_FILL = "#0f0f0f";

// ---------------------------------------------------------------------------
// Source: the mark's polygons (the eyes are the mascot, not the mark).
// ---------------------------------------------------------------------------

/** @returns {{ viewBox: number, polygons: number[][][] }} */
function readMark(svgText) {
  const viewBox = Number(/viewBox="0 0 (\d+(?:\.\d+)?) \1"/.exec(svgText)?.[1]);
  if (!Number.isFinite(viewBox)) throw new Error("favicon.svg needs a square viewBox");
  const polygons = [];
  for (const m of svgText.matchAll(/<polygon\s+class="mark"\s+points="([^"]+)"/g)) {
    const nums = m[1]
      .trim()
      .split(/[\s,]+/)
      .map(Number);
    const pts = [];
    for (let i = 0; i + 1 < nums.length; i += 2) pts.push([nums[i], nums[i + 1]]);
    polygons.push(pts);
  }
  if (polygons.length === 0) throw new Error('favicon.svg has no <polygon class="mark">');
  return { viewBox, polygons };
}

/** Bounding box of the mark polygons. */
function bounds(polygons) {
  let x0 = Infinity,
    y0 = Infinity,
    x1 = -Infinity,
    y1 = -Infinity;
  for (const poly of polygons)
    for (const [x, y] of poly) {
      x0 = Math.min(x0, x);
      y0 = Math.min(y0, y);
      x1 = Math.max(x1, x);
      y1 = Math.max(y1, y);
    }
  return { x0, y0, x1, y1 };
}

// ---------------------------------------------------------------------------
// Layout (in a unit square): a dark rounded plate with the white mark.
// macOS keeps Apple's grid margin (824/1024 plate); Windows/Linux fill more.
// ---------------------------------------------------------------------------

function roundedRect(x, y, w, h, r, steps = 24) {
  const pts = [];
  const corners = [
    [x + w - r, y + r, -Math.PI / 2],
    [x + w - r, y + h - r, 0],
    [x + r, y + h - r, Math.PI / 2],
    [x + r, y + r, Math.PI],
  ];
  for (const [cx, cy, start] of corners)
    for (let i = 0; i <= steps; i++) {
      const a = start + (i / steps) * (Math.PI / 2);
      pts.push([cx + r * Math.cos(a), cy + r * Math.sin(a)]);
    }
  return pts;
}

/**
 * @param {{ polygons: number[][][] }} mark
 * @param {"mac" | "square"} variant
 * @returns {{ plate: number[][], marks: number[][][] }} shapes in [0,1] units
 */
function layout(mark, variant) {
  const inset = variant === "mac" ? 100 / 1024 : 32 / 1024;
  const size = 1 - 2 * inset;
  const radius = size * 0.225;
  const plate = roundedRect(inset, inset, size, size, radius);
  const b = bounds(mark.polygons);
  const markWidth = size * 0.62;
  const scale = markWidth / (b.x1 - b.x0);
  const ox = 0.5 - ((b.x0 + b.x1) / 2) * scale;
  const oy = 0.5 - ((b.y0 + b.y1) / 2) * scale;
  const marks = mark.polygons.map((poly) => poly.map(([x, y]) => [ox + x * scale, oy + y * scale]));
  return { plate, marks };
}

// ---------------------------------------------------------------------------
// Rasterizer: even-odd scanline fill with 4x4 supersampling.
// ---------------------------------------------------------------------------

const SS = 4;

/** Coverage in [0,1] per pixel for a set of polygons (union via even-odd per polygon). */
function coverage(polygons, px) {
  const sub = px * SS;
  const cov = new Float32Array(px * px);
  const w = 1 / (SS * SS);
  for (let sy = 0; sy < sub; sy++) {
    const y = (sy + 0.5) / sub;
    const row = Math.floor(sy / SS) * px;
    for (const poly of polygons) {
      const xs = [];
      for (let i = 0, j = poly.length - 1; i < poly.length; j = i++) {
        const [xi, yi] = poly[i];
        const [xj, yj] = poly[j];
        if (yi > y !== yj > y) xs.push(xi + ((y - yi) / (yj - yi)) * (xj - xi));
      }
      xs.sort((a, b) => a - b);
      for (let k = 0; k + 1 < xs.length; k += 2) {
        const a = Math.max(0, Math.ceil(xs[k] * sub - 0.5));
        const b = Math.min(sub - 1, Math.floor(xs[k + 1] * sub - 0.5));
        for (let sx = a; sx <= b; sx++) cov[row + Math.floor(sx / SS)] += w;
      }
    }
  }
  for (let i = 0; i < cov.length; i++) cov[i] = Math.min(1, cov[i]);
  return cov;
}

/** RGBA pixels (straight alpha) for one icon size. */
function render(shapes, px) {
  const plate = coverage([shapes.plate], px);
  const mark = coverage(shapes.marks, px);
  const out = Buffer.alloc(px * px * 4);
  for (let i = 0; i < px * px; i++) {
    const a = plate[i];
    const m = Math.min(mark[i], a);
    // Mark composited over the plate; the plate's own edge sets alpha.
    for (let c = 0; c < 3; c++) {
      const v = a === 0 ? 0 : (PLATE[c] * (a - m) + MARK[c] * m) / a;
      out[i * 4 + c] = Math.round(v);
    }
    out[i * 4 + 3] = Math.round(a * 255);
  }
  return out;
}

// ---------------------------------------------------------------------------
// Encoders
// ---------------------------------------------------------------------------

const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    t[n] = c >>> 0;
  }
  return t;
})();

function crc32(buf) {
  let c = 0xffffffff;
  for (const b of buf) c = CRC_TABLE[(c ^ b) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

function chunk(type, data) {
  const len = Buffer.alloc(4);
  len.writeUInt32BE(data.length);
  const td = Buffer.concat([Buffer.from(type, "ascii"), data]);
  const crc = Buffer.alloc(4);
  crc.writeUInt32BE(crc32(td));
  return Buffer.concat([len, td, crc]);
}

/** Encode RGBA pixels as an 8-bit RGBA PNG. */
function encodePng(rgba, width, height) {
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0);
  ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; // bit depth
  ihdr[9] = 6; // RGBA
  const raw = Buffer.alloc((width * 4 + 1) * height);
  for (let y = 0; y < height; y++) {
    raw[y * (width * 4 + 1)] = 0; // filter: none
    rgba.copy(raw, y * (width * 4 + 1) + 1, y * width * 4, (y + 1) * width * 4);
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk("IHDR", ihdr),
    chunk("IDAT", zlib.deflateSync(raw, { level: 9 })),
    chunk("IEND", Buffer.alloc(0)),
  ]);
}

/** ICO with PNG-compressed entries (Windows Vista and later). */
function encodeIco(entries) {
  const header = Buffer.alloc(6);
  header.writeUInt16LE(0, 0);
  header.writeUInt16LE(1, 2); // icon
  header.writeUInt16LE(entries.length, 4);
  const dir = Buffer.alloc(16 * entries.length);
  let offset = 6 + dir.length;
  entries.forEach(({ size, png }, i) => {
    const o = i * 16;
    dir[o] = size >= 256 ? 0 : size;
    dir[o + 1] = size >= 256 ? 0 : size;
    dir[o + 2] = 0;
    dir[o + 3] = 0;
    dir.writeUInt16LE(1, o + 4); // planes
    dir.writeUInt16LE(32, o + 6); // bpp
    dir.writeUInt32LE(png.length, o + 8);
    dir.writeUInt32LE(offset, o + 12);
    offset += png.length;
  });
  return Buffer.concat([header, dir, ...entries.map((e) => e.png)]);
}

/** ICNS with PNG entries. */
function encodeIcns(entries) {
  const blocks = entries.map(({ type, png }) => {
    const h = Buffer.alloc(8);
    h.write(type, 0, "ascii");
    h.writeUInt32BE(8 + png.length, 4);
    return Buffer.concat([h, png]);
  });
  const body = Buffer.concat(blocks);
  const h = Buffer.alloc(8);
  h.write("icns", 0, "ascii");
  h.writeUInt32BE(8 + body.length, 4);
  return Buffer.concat([h, body]);
}

// ---------------------------------------------------------------------------
// SVG outputs
// ---------------------------------------------------------------------------

function fmt(n) {
  return Number(n.toFixed(2)).toString();
}

function pathOf(poly, scale) {
  return `M${poly.map(([x, y]) => `${fmt(x * scale)} ${fmt(y * scale)}`).join("L")}Z`;
}

function appIconSvg(shapes) {
  const s = 1024;
  return (
    `<svg xmlns="http://www.w3.org/2000/svg" width="${s}" height="${s}" viewBox="0 0 ${s} ${s}">\n` +
    `  <path fill="${PLATE_LIGHT_FILL}" d="${pathOf(shapes.plate, s)}"/>\n` +
    `  <path fill="#ffffff" d="${shapes.marks.map((p) => pathOf(p, s)).join("")}"/>\n` +
    `</svg>\n`
  );
}

function markSvg(mark, fill) {
  const b = bounds(mark.polygons);
  const w = b.x1 - b.x0;
  const h = b.y1 - b.y0;
  const d = mark.polygons
    .map((p) => `M${p.map(([x, y]) => `${fmt(x - b.x0)} ${fmt(y - b.y0)}`).join("L")}Z`)
    .join("");
  return (
    `<svg xmlns="http://www.w3.org/2000/svg" width="${fmt(w)}" height="${fmt(h)}" viewBox="0 0 ${fmt(w)} ${fmt(h)}">\n` +
    `  <path fill="${fill}" d="${d}"/>\n` +
    `</svg>\n`
  );
}

// ---------------------------------------------------------------------------
// Build
// ---------------------------------------------------------------------------

const ICO_SIZES = [16, 24, 32, 48, 64, 128, 256];
// PNG-capable ICNS types: [type, pixel size].
const ICNS_TYPES = [
  ["ic11", 32],
  ["ic12", 64],
  ["ic07", 128],
  ["ic13", 256],
  ["ic08", 256],
  ["ic14", 512],
  ["ic09", 512],
  ["ic10", 1024],
];

/** @returns {Record<string, Buffer>} file name -> contents */
function buildIcons(svgText) {
  const mark = readMark(svgText);
  const mac = layout(mark, "mac");
  const square = layout(mark, "square");
  const pngCache = new Map();
  const png = (shapes, key, px) => {
    const k = `${key}:${px}`;
    if (!pngCache.has(k)) pngCache.set(k, encodePng(render(shapes, px), px, px));
    return pngCache.get(k);
  };
  return {
    "icon.png": png(square, "square", 1024),
    "icon.ico": encodeIco(ICO_SIZES.map((size) => ({ size, png: png(square, "square", size) }))),
    "icon.icns": encodeIcns(ICNS_TYPES.map(([type, px]) => ({ type, png: png(mac, "mac", px) }))),
    "icon.svg": Buffer.from(appIconSvg(square)),
    "zof-mark.svg": Buffer.from(markSvg(mark, "#0f0f0f")),
    "zof-mark-dark.svg": Buffer.from(markSvg(mark, "#ffffff")),
  };
}

function main(argv) {
  const check = argv.includes("--check");
  const files = buildIcons(fs.readFileSync(SOURCE_SVG, "utf8"));
  const stale = [];
  for (const [name, data] of Object.entries(files)) {
    const target = path.join(ICONS_DIR, name);
    if (check) {
      if (!fs.existsSync(target) || !fs.readFileSync(target).equals(data)) stale.push(name);
    } else {
      fs.writeFileSync(target, data);
      console.log(`wrote icons/${name} (${data.length} bytes)`);
    }
  }
  if (check && stale.length > 0) {
    console.error(`Stale icons: ${stale.join(", ")}. Run: node scripts/build-icons.js`);
    return 1;
  }
  return 0;
}

if (require.main === module) process.exitCode = main(process.argv.slice(2));

module.exports = {
  SOURCE_SVG,
  ICONS_DIR,
  ICO_SIZES,
  ICNS_TYPES,
  readMark,
  layout,
  render,
  encodePng,
  encodeIco,
  encodeIcns,
  buildIcons,
};

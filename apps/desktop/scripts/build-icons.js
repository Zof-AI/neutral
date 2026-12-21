#!/usr/bin/env node
// Generate the desktop and web icons from Zip's original head and small tab mark.
// Use --check in CI. Both renderers use local WASM so no OS image tools are required.
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { initWasm, Resvg } = require("@resvg/resvg-wasm");

const ICONS_DIR = path.join(__dirname, "..", "icons");
const WEB = path.join(__dirname, "../../web");
const AZURE = path.join(__dirname, "../../../deploy/azure/branding-assets");

const zlib = require("node:zlib");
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

let init;
async function headPng() {
  const { default: decode, init: initDecoder } = await import("@jsquash/webp/decode.js");
  init ??= Promise.all([
    initWasm(fs.readFileSync(require.resolve("@resvg/resvg-wasm/index_bg.wasm"))),
    initDecoder(
      new WebAssembly.Module(
        fs.readFileSync(require.resolve("@jsquash/webp/codec/dec/webp_dec.wasm")),
      ),
    ),
  ]);
  await init;
  const head = await decode(fs.readFileSync(path.join(WEB, "src/components/zip/art/head.webp")));
  return encodePng(Buffer.from(head.data), head.width, head.height);
}

function raster(svg, width) {
  const renderer = new Resvg(svg, { fitTo: { mode: "width", value: width } });
  const image = renderer.render();
  try {
    return Buffer.from(image.asPng());
  } finally {
    image.free();
    renderer.free();
  }
}

async function buildIcons() {
  const head = await headPng();
  const template = fs.readFileSync(path.join(__dirname, "zip-icon.svg"), "utf8");
  const artwork = template.replace("ZIP_HEAD", head.toString("base64"));
  const tab = fs.readFileSync(path.join(WEB, "public/favicon.svg"), "utf8");
  const cache = new Map();
  function app(size, mac = false) {
    const key = size + (mac ? "-mac" : "");
    if (!cache.has(key)) {
      // Reserve Apple's 100px grid margin. Leave a smaller margin on other desktops.
      const inset = mac ? 100 : 32;
      const scale = (1024 - inset * 2) / 1024;
      const svg = artwork
        .replace("APP_GRID", `translate(${inset} ${inset}) scale(${scale})`)
        .replace("PLATE_RADIUS", "230");
      cache.set(key, raster(svg, size));
    }
    return cache.get(key);
  }
  const favicon = raster(tab, 64);
  return new Map([
    [path.join(ICONS_DIR, "icon.png"), app(1024)],
    [
      path.join(ICONS_DIR, "icon.ico"),
      encodeIco(ICO_SIZES.map((size) => ({ size, png: app(size) }))),
    ],
    [
      path.join(ICONS_DIR, "icon.icns"),
      encodeIcns(ICNS_TYPES.map(([type, px]) => ({ type, png: app(px, true) }))),
    ],
    [
      path.join(WEB, "public/apple-touch-icon.png"),
      raster(artwork.replace("APP_GRID", "scale(1)").replace("PLATE_RADIUS", "0"), 180),
    ],
    [path.join(WEB, "public/zip-tab.png"), favicon],
    [path.join(AZURE, "zip-tab.png"), favicon],
  ]);
}

async function main() {
  const check = process.argv.includes("--check");
  for (const [target, data] of await buildIcons()) {
    const name = path.relative(process.cwd(), target);
    if (check) {
      if (!fs.existsSync(target) || !fs.readFileSync(target).equals(data)) {
        console.error("Stale icon: " + name + ". Run node scripts/build-icons.js");
        process.exitCode = 1;
      }
    } else {
      fs.writeFileSync(target, data);
      console.log("Wrote " + name + " (" + data.length + " bytes)");
    }
  }
}

if (require.main === module) void main();
module.exports = { ICO_SIZES, ICNS_TYPES, buildIcons, encodePng };

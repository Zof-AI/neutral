// The app icons are generated from the Zof mark in web/public/favicon.svg by
// scripts/build-icons.js (pure Node). These tests pin the file formats and
// keep the checked-in icons in step with the source mark.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const zlib = require("node:zlib");

const icons = require("../scripts/build-icons");

const SVG = `<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10" viewBox="0 0 10 10">
  <polygon class="mark" points="0,0 10,0 10,5" />
  <circle class="eye" cx="5" cy="5" r="1" />
</svg>`;

function pngSize(png) {
  assert.deepEqual([...png.subarray(0, 8)], [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  assert.equal(png.subarray(12, 16).toString("ascii"), "IHDR");
  return [png.readUInt32BE(16), png.readUInt32BE(20)];
}

describe("build-icons", () => {
  it("reads only the mark polygons, not the mascot's eyes", () => {
    const mark = icons.readMark(SVG);
    assert.equal(mark.viewBox, 10);
    assert.deepEqual(mark.polygons, [
      [
        [0, 0],
        [10, 0],
        [10, 5],
      ],
    ]);
  });

  it("refuses a source without the mark", () => {
    assert.throws(() => icons.readMark('<svg viewBox="0 0 10 10"></svg>'), /class="mark"/);
  });

  it("encodes a PNG that inflates back to the same pixels", () => {
    const rgba = Buffer.from([255, 0, 0, 255, 0, 255, 0, 128]);
    const png = icons.encodePng(rgba, 2, 1);
    assert.deepEqual(pngSize(png), [2, 1]);
    const idatLen = png.readUInt32BE(33);
    assert.equal(png.subarray(37, 41).toString("ascii"), "IDAT");
    const raw = zlib.inflateSync(png.subarray(41, 41 + idatLen));
    assert.deepEqual([...raw], [0, ...rgba]);
  });

  it("writes every ICO size, 256 as 0 in the directory", () => {
    const ico = icons.buildIcons(fs.readFileSync(icons.SOURCE_SVG, "utf8"))["icon.ico"];
    assert.equal(ico.readUInt16LE(2), 1);
    assert.equal(ico.readUInt16LE(4), icons.ICO_SIZES.length);
    icons.ICO_SIZES.forEach((size, i) => {
      const o = 6 + i * 16;
      assert.equal(ico[o], size >= 256 ? 0 : size);
      const len = ico.readUInt32LE(o + 8);
      const at = ico.readUInt32LE(o + 12);
      assert.deepEqual(pngSize(ico.subarray(at, at + len)), [size, size]);
    });
  });

  it("writes a well-formed ICNS whose entries match their types", () => {
    const icns = icons.buildIcons(fs.readFileSync(icons.SOURCE_SVG, "utf8"))["icon.icns"];
    assert.equal(icns.subarray(0, 4).toString("ascii"), "icns");
    assert.equal(icns.readUInt32BE(4), icns.length);
    let o = 8;
    const seen = [];
    while (o < icns.length) {
      const type = icns.subarray(o, o + 4).toString("ascii");
      const len = icns.readUInt32BE(o + 4);
      const [w, h] = pngSize(icns.subarray(o + 8, o + len));
      seen.push([type, w]);
      assert.equal(w, h);
      o += len;
    }
    assert.equal(o, icns.length);
    assert.deepEqual(seen, icons.ICNS_TYPES);
  });

  it("draws the white mark on a dark plate with transparent corners", () => {
    const mark = icons.readMark(fs.readFileSync(icons.SOURCE_SVG, "utf8"));
    const px = 64;
    const rgba = icons.render(icons.layout(mark, "square"), px);
    const at = (x, y) => [...rgba.subarray((y * px + x) * 4, (y * px + x) * 4 + 4)];
    assert.equal(at(0, 0)[3], 0, "corner is transparent");
    assert.deepEqual(at(32, 4), [15, 15, 15, 255], "plate is #0f0f0f");
    // Inside the top bar of the mark (right half, upper third).
    assert.deepEqual(at(44, 24), [255, 255, 255, 255], "mark is white");
  });

  it("checked-in icons are up to date with apps/web/public/favicon.svg", () => {
    const built = icons.buildIcons(fs.readFileSync(icons.SOURCE_SVG, "utf8"));
    for (const [name, data] of Object.entries(built)) {
      const onDisk = fs.readFileSync(path.join(icons.ICONS_DIR, name));
      assert.ok(onDisk.equals(data), `icons/${name} is stale; run node scripts/build-icons.js`);
    }
  });
});

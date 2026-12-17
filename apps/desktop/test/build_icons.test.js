// Desktop and browser assets must stay in sync with Zip's artwork.
const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const zlib = require("node:zlib");

const icons = require("../scripts/build-icons");

const desktop = path.join(__dirname, "..");
const web = path.join(desktop, "../web");
const azure = path.join(desktop, "../../deploy/azure");
const generated = icons.buildIcons();

function pngSize(png) {
  assert.deepEqual([...png.subarray(0, 8)], [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
  assert.equal(png.subarray(12, 16).toString("ascii"), "IHDR");
  return [png.readUInt32BE(16), png.readUInt32BE(20)];
}

describe("build-icons", () => {
  it("encodes a PNG that inflates back to the same pixels", () => {
    const rgba = Buffer.from([255, 0, 0, 255, 0, 255, 0, 128]);
    const png = icons.encodePng(rgba, 2, 1);
    assert.deepEqual(pngSize(png), [2, 1]);
    const idatLen = png.readUInt32BE(33);
    assert.equal(png.subarray(37, 41).toString("ascii"), "IDAT");
    const raw = zlib.inflateSync(png.subarray(41, 41 + idatLen));
    assert.deepEqual([...raw], [0, ...rgba]);
  });

  it("writes every ICO size, 256 as 0 in the directory", async () => {
    const ico = (await generated).get(path.join(desktop, "icons", "icon.ico"));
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

  it("writes a well-formed ICNS whose entries match their types", async () => {
    const icns = (await generated).get(path.join(desktop, "icons", "icon.icns"));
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

  it("packages Zip for every desktop platform", async () => {
    const { build } = require("../package.json");
    const built = await generated;
    for (const target of [build.mac, build.win, build.linux]) {
      assert.ok(built.has(path.join(desktop, target.icon)), target.icon);
    }
    assert.deepEqual(pngSize(built.get(path.join(desktop, build.linux.icon))), [1024, 1024]);
  });

  it("uses the same favicon for local web and the hosted branding override", async () => {
    const html = fs.readFileSync(path.join(web, "index.html"), "utf8");
    const config = require("js-yaml").load(
      fs.readFileSync(path.join(azure, "config.yaml"), "utf8"),
    );
    const built = await generated;
    const favicon = built.get(path.join(web, "public/zip-tab.png"));
    assert.equal(html.match(/rel="icon"/g)?.length, 1);
    assert.ok(html.includes('href="%BASE_URL%zip-tab.png"'));
    assert.deepEqual(pngSize(favicon), [64, 64]);
    assert.deepEqual(
      built.get(path.join(azure, "branding-assets", config.branding.logo.favicon)),
      favicon,
    );
    assert.ok(html.includes('href="%BASE_URL%apple-touch-icon.png"'));
    assert.deepEqual(pngSize(built.get(path.join(web, "public/apple-touch-icon.png"))), [180, 180]);
  });

  it("keeps every checked-in icon in sync with Zip", async () => {
    for (const [name, data] of await generated) {
      assert.ok(
        fs.readFileSync(name).equals(data),
        name + " is stale; run node scripts/build-icons.js",
      );
    }
  });
});

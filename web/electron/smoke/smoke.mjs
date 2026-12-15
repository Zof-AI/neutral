// node smoke.mjs <exe> <feedDir|-> <expectNew|-> <userDataDir>
import http from "node:http"; import fs from "node:fs"; import path from "node:path"; import { spawn, execFileSync } from "node:child_process";
import { createRequire } from "node:module"; const require = createRequire(import.meta.url);
const { chromium } = require("playwright");
const [exe, feedDir, expectNew, userData] = process.argv.slice(2);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = (...a) => console.log("SMOKE", ...a);
let served = [];
if (feedDir !== "-") http.createServer((q, s) => { const f = path.join(feedDir, path.basename(decodeURIComponent(new URL(q.url, "http://x").pathname)));
  served.push(q.url); if (!fs.existsSync(f)) return s.writeHead(404).end(); const size = fs.statSync(f).size; const m = /bytes=(\d+)-(\d*)$/.exec(q.headers.range || "");
  if (m) { const a = +m[1], b = m[2] ? +m[2] : size - 1; s.writeHead(206, { "content-range": `bytes ${a}-${b}/${size}`, "content-length": b - a + 1 }); fs.createReadStream(f, { start: a, end: b }).pipe(s); }
  else { s.writeHead(200, { "content-length": size }); fs.createReadStream(f).pipe(s); } }).listen(8123, "127.0.0.1");
fs.mkdirSync(userData, { recursive: true });
const settings = path.join(userData, "settings.json");
if (!fs.existsSync(settings)) fs.writeFileSync(settings, JSON.stringify({ recent_servers: [], smoke_marker: "keep-me" }));
const run = () => { const p = spawn(exe, ["--remote-debugging-port=9333"], { stdio: ["ignore", "pipe", "pipe"], env: process.env }); let out = ""; p.stdout.on("data", (d) => (out += d)); p.stderr.on("data", (d) => (out += d)); p.on("exit", (c, s) => log("process exit", c, s)); p.on("error", (e) => log("spawn error", e.message)); p.out = () => out; return p; };
const p = run(); let b;
for (let i = 0; i < 60 && !b; i++) { await sleep(1000); b = await chromium.connectOverCDP("http://127.0.0.1:9333").catch(() => null); }
if (!b) { log("FAIL no window", p.out().slice(0, 3000)); process.exit(1); }
const pages = () => b.contexts().flatMap((c) => c.pages());
const find = async (re, n = 40) => { for (let i = 0; i < n; i++) { const x = pages().find((q) => re.test(q.url())); if (x) return x; await sleep(1000); } return null; };
const main = await find(/setup\/index|server-selector/);
log("windows", JSON.stringify(pages().map((x) => x.url().split("/").slice(-2).join("/"))));
if (!main) { log("FAIL first screen missing"); process.exit(1); }
await main.waitForLoadState(); log("first screen:", (await main.innerText("body")).replace(/\s+/g, " ").slice(0, 500));
await main.screenshot({ path: "first.png" }).catch(() => {});
let ok = true;
if (feedDir !== "-") {
  const ov = await find(/update-overlay|overlay\//); if (!ov) { log("FAIL no overlay"); process.exit(1); }
  let text = ""; for (let i = 0; i < 40; i++) { text = (await ov.innerText("body")).replace(/\s+/g, " "); if (/available/.test(text)) break; await sleep(1000); }
  log("overlay:", text); if (!/available/.test(text)) { log("FAIL update not offered", served.join(" "), p.out().slice(-1500)); process.exit(1); }
  if (/Open downloads page/.test(text)) { log("manual update text shown"); if (expectNew !== "-") ok = false; }
  else {
    await ov.evaluate(() => [...document.querySelectorAll("button")].find((x) => /Update now/.test(x.textContent)).click());
    const about = await find(/about\/index/); let at = "";
    for (let i = 0; i < 120; i++) { at = await about.innerText("body").catch(() => ""); if (/ready to install|Unable/.test(at)) break; await sleep(1000); }
    log("about:", at.replace(/\s+/g, " ").slice(0, 400));
    const gone = new Promise((r) => p.on("exit", r));
    await about.evaluate(() => document.getElementById("desktop-restart").click()).catch(() => {});
    await Promise.race([gone, sleep(90000)]); await sleep(45000);
  }
}
log("settings kept:", fs.readFileSync(settings, "utf8").includes("keep-me"));
await b.close().catch(() => {}); if (p.exitCode === null) p.kill(); fs.writeFileSync("served.txt", served.join("\n")); log(ok ? "OK" : "FAIL"); process.exit(ok ? 0 : 1);

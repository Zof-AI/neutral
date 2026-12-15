// prints the packaged app's version from its asar, without running it
import { createRequire } from "node:module"; const require = createRequire(import.meta.url);
const asar = require(require.resolve("@electron/asar", { paths: [require.resolve("app-builder-lib/package.json", { paths: [require.resolve("electron-builder/package.json")] })] }));
console.log("INSTALLED VERSION", JSON.parse(asar.extractFile(process.argv[2], "package.json")).version);

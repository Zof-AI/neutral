import { resolve } from "node:path";

export default {
  resolve: {
    alias: {
      "@zof-neutral/extension-sdk": resolve(
        __dirname,
        "../../../../packages/web-extension/src/index.ts",
      ),
    },
  },
  build: {
    outDir: resolve(__dirname, "../src/zof_neutral_hello_extension/dist"),
    emptyOutDir: true,
    lib: {
      entry: resolve(__dirname, "src/main.ts"),
      name: "ZofNeutralHelloExtension",
      formats: ["iife"],
      fileName: () => "extension.js",
    },
    rollupOptions: {
      output: {
        assetFileNames: (asset) =>
          asset.names.some((name) => name.endsWith(".css"))
            ? "extension.css"
            : "[name][extname]",
      },
    },
  },
};

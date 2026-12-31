import esbuild from "esbuild";
import fs from "node:fs/promises";
await fs.mkdir("build", { recursive: true });
await esbuild.build({
  entryPoints: ["ui/pill.jsx", "ui/overlay.jsx"],
  bundle: true,
  outdir: "build",
  platform: "browser",
  format: "iife",
  target: "chrome136",
  minify: true,
  define: { "process.env.NODE_ENV": '"production"' },
  legalComments: "none",
});
for (const role of ["pill", "overlay"])
  await fs.writeFile(
    `build/${role}.html`,
    `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'self'; style-src 'self'; img-src 'none'; connect-src 'none'; base-uri 'none'; form-action 'none'; frame-src 'none'"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Hermes Remote</title><link rel="stylesheet" href="${role}.css"></head><body><div id="root"></div><script defer src="${role}.js"></script></body></html>`,
  );

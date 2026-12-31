import { execFileSync } from "node:child_process";
import { mkdirSync } from "node:fs";
import { createRequire } from "node:module";
const require = createRequire(import.meta.url);
mkdirSync("build-native", { recursive: true });
execFileSync(
  "/usr/bin/xcrun",
  [
    "clang",
    "-O2",
    "-Wall",
    "-Werror",
    "-bundle",
    "-undefined",
    "dynamic_lookup",
    "-I" + require("node-api-headers").include_dir,
    "bridge/progress.c",
    "bridge/window-policy.m",
    "-framework",
    "AppKit",
    "-o",
    "build-native/progress.node",
  ],
  { stdio: "inherit" },
);

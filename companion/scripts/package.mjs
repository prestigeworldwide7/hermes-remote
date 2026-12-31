import { packager } from "@electron/packager";
import { flipFuses, FuseVersion, FuseV1Options as F } from "@electron/fuses";
import { execFileSync } from "node:child_process";
import fs from "node:fs/promises";
import path from "node:path";
import { createRequire } from "node:module";
const require = createRequire(import.meta.url);
const version = require("electron/package.json").version,
  manifest = JSON.parse(await fs.readFile("package.json"));
const stage = path.resolve(".artifact"),
  name = "Hermes Remote",
  helper = path.resolve("../native/build/input-monitor");
await fs.access(helper, 1);
await fs.rm(stage, { recursive: true, force: true });
await fs.mkdir(stage);
await Promise.all(
  ["app", "build"].map((d) =>
    fs.cp(d, path.join(stage, d), { recursive: true }),
  ),
);
await fs.writeFile(
  path.join(stage, "package.json"),
  JSON.stringify({
    name: manifest.name,
    productName: name,
    version: manifest.version,
    main: manifest.main,
  }),
);
const [dir] = await packager({
  dir: stage,
  icon: path.resolve("assets/companion.icns"),
  name,
  appBundleId: "com.hermes.remote.companion",
  appCategoryType: "public.app-category.productivity",
  extendInfo: {
    LSUIElement: true,
    CFBundleName: name,
    CFBundleDisplayName: name,
  },
  platform: "darwin",
  arch: "arm64",
  asar: true,
  download: {
    cacheRoot: path.resolve(".cache/electron"),
    checksums: require("./../node_modules/electron/checksums.json"),
  },
  electronVersion: version,
  out: path.resolve("out"),
  overwrite: true,
  prune: false,
  extraResource: [helper, path.resolve("build-native/progress.node")],
  tmpdir: path.resolve(".cache"),
  quiet: true,
});
const bundle = path.join(dir, name + ".app");
await flipFuses(bundle, {
  version: FuseVersion.V1,
  resetAdHocDarwinSignature: true,
  [F.RunAsNode]: false,
  [F.EnableNodeOptionsEnvironmentVariable]: false,
  [F.EnableNodeCliInspectArguments]: false,
  [F.EnableEmbeddedAsarIntegrityValidation]: true,
  [F.OnlyLoadAppFromAsar]: true,
  [F.GrantFileProtocolExtraPrivileges]: false,
});
execFileSync(
  "/usr/bin/codesign",
  ["--force", "--deep", "--sign", "-", "--timestamp=none", bundle],
  { stdio: "inherit" },
);
execFileSync("/usr/bin/codesign", ["--verify", "--strict", "--deep", bundle], {
  stdio: "inherit",
});
console.log(bundle);

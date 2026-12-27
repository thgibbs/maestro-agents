import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const webDir = path.resolve(scriptDir, "..");
const lockPath = path.join(webDir, "package-lock.json");
const localModules = path.join(webDir, "node_modules");
const installedLockPath = path.join(localModules, ".package-lock.json");
const SKIP_TOP_DIRS = new Set([".vite", ".vite-temp", ".vitest", ".vitest-cache"]);

if (!fs.existsSync(lockPath)) {
  console.error(`cache:sync failed: ${lockPath} not found`);
  process.exit(1);
}
if (!fs.existsSync(localModules)) {
  console.error(`cache:sync failed: ${localModules} not found; run 'npm --prefix skills/maestro/ui/web ci' first`);
  process.exit(1);
}

function installedMatchesLock() {
  if (!fs.existsSync(installedLockPath)) return false;
  let lock;
  let installed;
  try {
    lock = JSON.parse(fs.readFileSync(lockPath, "utf8"));
    installed = JSON.parse(fs.readFileSync(installedLockPath, "utf8"));
  } catch {
    return false;
  }
  const lockPkgs = lock && typeof lock === "object" ? lock.packages : null;
  const instPkgs = installed && typeof installed === "object" ? installed.packages : null;
  if (!lockPkgs || typeof lockPkgs !== "object" || !instPkgs || typeof instPkgs !== "object") {
    return false;
  }
  for (const [name, meta] of Object.entries(lockPkgs)) {
    if (name === "" || !meta || typeof meta !== "object") continue;
    const got = instPkgs[name];
    if (!got) {
      if (meta.optional) continue;
      return false;
    }
    if (typeof got !== "object" || got.version !== meta.version || got.integrity !== meta.integrity) {
      return false;
    }
  }
  for (const [name, got] of Object.entries(instPkgs)) {
    if (name === "" || !got || typeof got !== "object") continue;
    const meta = lockPkgs[name];
    if (!meta || typeof meta !== "object" || got.version !== meta.version || got.integrity !== meta.integrity) {
      return false;
    }
  }
  return true;
}

if (!installedMatchesLock()) {
  console.error(
    `cache:sync failed: ${localModules} does not match ${lockPath}; run 'npm --prefix skills/maestro/ui/web ci' first`,
  );
  process.exit(1);
}

const fullHash = crypto.createHash("sha256").update(fs.readFileSync(lockPath)).digest("hex");
const key = fullHash.slice(0, 16);
const cacheRoot = process.env.MAESTRO_UI_WEB_CACHE
  ? path.resolve(process.env.MAESTRO_UI_WEB_CACHE)
  : path.join(os.homedir(), ".cache", "maestro-ui-web");
const entryDir = path.join(cacheRoot, key);
const targetModules = path.join(entryDir, "node_modules");
const readyFile = path.join(entryDir, ".ready");

if (fs.existsSync(readyFile) && fs.readFileSync(readyFile, "utf8").trim() === fullHash && fs.existsSync(targetModules)) {
  console.log(`cache:sync: already populated at ${entryDir}`);
  process.exit(0);
}

fs.mkdirSync(cacheRoot, { recursive: true });
const stagingDir = fs.mkdtempSync(path.join(cacheRoot, `.staging-${key}-`));
try {
  fs.cpSync(localModules, path.join(stagingDir, "node_modules"), {
    recursive: true,
    verbatimSymlinks: true,
    filter: (src) => {
      const rel = path.relative(localModules, src);
      if (!rel) return true;
      const top = rel.split(path.sep)[0];
      return !SKIP_TOP_DIRS.has(top);
    },
  });
  fs.writeFileSync(path.join(stagingDir, ".ready"), `${fullHash}\n`, "utf8");
  fs.rmSync(entryDir, { recursive: true, force: true });
  fs.renameSync(stagingDir, entryDir);
  console.log(`cache:sync: populated ${entryDir}`);
} catch (error) {
  fs.rmSync(stagingDir, { recursive: true, force: true });
  console.error(`cache:sync failed: ${error instanceof Error ? error.message : String(error)}`);
  process.exit(1);
}

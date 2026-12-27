import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
export const webDir = path.resolve(scriptDir, "..");
export const defaultStaticDir = process.env.MAESTRO_UI_STATIC
  ? path.resolve(process.env.MAESTRO_UI_STATIC)
  : path.resolve(webDir, "../static");

function listWebFiles(dir) {
  try {
    const raw = execFileSync("git", ["ls-files", "-cz", "--others", "--exclude-standard"], {
      cwd: dir,
      stdio: ["ignore", "pipe", "pipe"],
    });
    return raw.toString("utf8").split("\0").filter(Boolean);
  } catch {
    // Fallback for non-git scratch copies (e.g. pin-tests staging web/ outside a worktree).
    const out = [];
    const skip = new Set(["node_modules", ".vite-temp", ".git"]);
    const walk = (rel) => {
      const full = rel ? path.join(dir, rel) : dir;
      for (const entry of fs.readdirSync(full, { withFileTypes: true })) {
        if (skip.has(entry.name)) continue;
        const childRel = rel ? path.posix.join(rel, entry.name) : entry.name;
        if (entry.isDirectory()) walk(childRel);
        else if (entry.isFile()) out.push(childRel);
      }
    };
    walk("");
    return out.sort();
  }
}

/**
 * Compute the Git tree ID of skills/maestro/ui/web matching project/ui_build.py's stage().
 * Uses a private bare Git repo in scratch so the caller's index and object store are untouched.
 */
export function computeWebTreeId(dir = webDir) {
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "maestro-ui-tree-"));
  try {
    const staged = path.join(scratch, "web");
    fs.mkdirSync(staged, { recursive: true });
    for (const name of listWebFiles(dir)) {
      if (!name) continue;
      const src = path.join(dir, name);
      if (!fs.existsSync(src)) continue;
      const stat = fs.lstatSync(src);
      if (stat.isSymbolicLink() || !stat.isFile()) {
        throw new Error(`expected a regular web source: ${src}`);
      }
      const dest = path.join(staged, name);
      fs.mkdirSync(path.dirname(dest), { recursive: true });
      fs.copyFileSync(src, dest);
    }
    const repo = path.join(scratch, "objects.git");
    const env = { PATH: process.env.PATH || "", HOME: scratch, GIT_CONFIG_NOSYSTEM: "1" };
    execFileSync("git", ["init", "--bare", "-q", repo], { env, stdio: ["ignore", "pipe", "pipe"] });
    const gitArgs = [`--git-dir=${repo}`, `--work-tree=${staged}`];
    execFileSync("git", [...gitArgs, "add", "--force", "."], { cwd: staged, env, stdio: ["ignore", "pipe", "pipe"] });
    return execFileSync("git", [...gitArgs, "write-tree"], { cwd: staged, env, stdio: ["ignore", "pipe", "pipe"] })
      .toString("utf8")
      .trim();
  } finally {
    fs.rmSync(scratch, { recursive: true, force: true });
  }
}

export function buildAnnotatedBundle(dir = webDir) {
  const viteBin = path.join(dir, "node_modules", "vite", "bin", "vite.js");
  if (!fs.existsSync(viteBin)) {
    throw new Error(`Vite binary not found at ${viteBin}`);
  }
  const tree = computeWebTreeId(dir);
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "maestro-ui-build-"));
  try {
    execFileSync(process.execPath, [viteBin, "build", "--outDir", tmpDir, "--logLevel", "error"], {
      cwd: dir,
      stdio: ["ignore", "pipe", "pipe"],
    });
    const builtPath = path.join(tmpDir, "app.js");
    if (!fs.existsSync(builtPath)) {
      throw new Error(`build did not produce ${builtPath}`);
    }
    const raw = fs.readFileSync(builtPath);
    return Buffer.concat([Buffer.from(`/* Maestro UI inputs ${tree} */\n`, "utf8"), raw]);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
}

if (process.argv[1] && fs.realpathSync(process.argv[1]) === fs.realpathSync(fileURLToPath(import.meta.url))) {
  const outPath = process.env.MAESTRO_UI_BUNDLE
    ? path.resolve(process.env.MAESTRO_UI_BUNDLE)
    : path.join(defaultStaticDir, "app.js");
  fs.mkdirSync(path.dirname(outPath), { recursive: true });
  const bundle = buildAnnotatedBundle(webDir);
  fs.writeFileSync(outPath, bundle);
}

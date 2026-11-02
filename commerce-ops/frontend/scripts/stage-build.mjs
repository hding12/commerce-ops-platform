import { cp, lstat, mkdir, readdir, realpath } from "node:fs/promises";
import path from "node:path";
import os from "node:os";
import { fileURLToPath } from "node:url";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const distRoot = path.join(frontendRoot, "dist");
const targetArgument = process.argv[2];

if (!targetArgument || !path.isAbsolute(targetArgument)) {
  throw new Error("请提供一个已创建的绝对 staging 目录，例如 /private/tmp/react-stage");
}

const targetInfo = await lstat(targetArgument).catch(() => null);
if (!targetInfo?.isDirectory() || targetInfo.isSymbolicLink()) {
  throw new Error("staging 目标必须是已存在的普通目录，不能是符号链接");
}
const target = await realpath(targetArgument);
const inside = (parent, candidate) => candidate === parent || candidate.startsWith(`${parent}${path.sep}`);
const tempRoots = await Promise.all([os.tmpdir(), "/private/tmp"].map((root) => realpath(root).catch(() => null)));
const isDedicatedTempChild = tempRoots.some((root) => root && target !== root && inside(root, target));
if (!isDedicatedTempChild) {
  throw new Error("staging 目标必须位于临时目录下的专用子目录，不能是系统、源码或运行态目录");
}
if (inside(target, frontendRoot) || inside(frontendRoot, target)) {
  throw new Error("staging 目标不能覆盖或位于前端源码目录中");
}

const manifestSource = path.join(distRoot, ".vite", "manifest.json");
const manifestInfo = await lstat(manifestSource).catch(() => null);
if (!manifestInfo?.isFile() || manifestInfo.isSymbolicLink()) {
  throw new Error("找不到 dist/.vite/manifest.json，请先运行 npm run build");
}
const assetsSource = path.join(distRoot, "assets");
const inspectTree = async (directory) => {
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const entryPath = path.join(directory, entry.name);
    if (entry.isSymbolicLink()) throw new Error(`构建目录包含不安全的符号链接：${entry.name}`);
    if (entry.isDirectory()) await inspectTree(entryPath);
    else if (!entry.isFile()) throw new Error(`构建目录包含非普通文件：${entry.name}`);
  }
};
await inspectTree(assetsSource);

const destinationManifest = path.join(target, "manifest.json");
const destinationAssets = path.join(target, "assets");
const manifestDestinationInfo = await lstat(destinationManifest).catch(() => null);
if (manifestDestinationInfo && (!manifestDestinationInfo.isFile() || manifestDestinationInfo.isSymbolicLink())) {
  throw new Error("staging 目标的 manifest.json 必须是普通文件");
}
const assetsDestinationInfo = await lstat(destinationAssets).catch(() => null);
if (assetsDestinationInfo && (!assetsDestinationInfo.isDirectory() || assetsDestinationInfo.isSymbolicLink())) {
  throw new Error("staging 目标的 assets 必须是普通目录");
}
if (assetsDestinationInfo) await inspectTree(destinationAssets);

await mkdir(destinationAssets, { recursive: true });
await cp(manifestSource, destinationManifest, { force: true });
await cp(assetsSource, destinationAssets, { recursive: true, force: true, errorOnExist: false });
console.log(`Staged manifest.json and assets/ in ${target}`);

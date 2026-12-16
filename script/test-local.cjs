// Local developer checks only. Never contacts a Tapo device.
const { spawnSync } = require("node:child_process");
const { join } = require("node:path");
const { homedir } = require("node:os");

function run(command, args) {
  const result = spawnSync(command, args, { stdio: "inherit" });
  if (result.error) {
    console.error(result.error.message);
    process.exit(1);
  }
  if (result.status !== 0) process.exit(result.status ?? 1);
}

function findUv() {
  const candidates = ["uv", join(homedir(), ".local", "bin", "uv")];
  if (process.platform === "win32") {
    candidates.push(join(homedir(), ".local", "bin", "uv.exe"));
    if (process.env.LOCALAPPDATA) {
      candidates.push(join(process.env.LOCALAPPDATA, "Microsoft", "WinGet", "Links", "uv.exe"));
    }
    const refreshed = spawnSync("powershell.exe", [
      "-NoProfile", "-Command",
      "[Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')"
    ], { encoding: "utf8" });
    if (refreshed.status === 0 && refreshed.stdout.trim()) {
      process.env.PATH += ";" + refreshed.stdout.trim();
    }
  }
  return candidates.find(candidate =>
    spawnSync(candidate, ["--version"], { stdio: "ignore" }).status === 0
  );
}

let uv = findUv();
if (!uv && process.platform === "win32") {
  console.log("Installing uv from the official WinGet package...");
  const install = spawnSync("winget", [
    "install", "--id", "astral-sh.uv", "--exact", "--source", "winget",
    "--accept-package-agreements", "--accept-source-agreements"
  ], { stdio: "inherit" });
  uv = findUv();
  if (!uv && install.error) console.error(install.error.message);
}
if (!uv) {
  console.error("uv not found. See https://docs.astral.sh/uv/getting-started/installation/");
  process.exit(1);
}

const base = ["run", "--no-project", "--python", "3.14.2"];
run(uv, [...base, "--with", "plugp100==6.0.2", "--with", "aiohttp",
  "--with", "cryptography", "python", "-m", "unittest", "discover",
  "-s", "tools", "-p", "test_s200b_push_trial.py", "-v"]);
run(uv, [...base, "--with", "ruff==0.15.8", "ruff", "format", ".", "--check"]);
run(uv, [...base, "--with", "ruff==0.15.8", "ruff", "check", "."]);
console.log("All local safety and lint checks passed.");

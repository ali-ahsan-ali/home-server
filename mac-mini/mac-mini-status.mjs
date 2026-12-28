#!/usr/bin/env node
import fs from "node:fs";
import os from "node:os";
import { execFile } from "node:child_process";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);
const PUSH_URL = "http://YOUR_SERVER_TAILSCALE_IP:11437/mac-push";
const TOKEN = fs.readFileSync("/Users/user/.local/bin/mac-status.token", "utf8").trim();

async function sh(cmd, args = [], timeout = 4000) {
  try {
    const { stdout } = await execFileAsync(cmd, args, { encoding: "utf8", timeout });
    return stdout.trim();
  } catch {
    return "";
  }
}

function formatUptime(sec) {
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  const m = Math.floor((sec % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  return `${m}m`;
}

async function getDisk() {
  const out = await sh("/bin/df", ["-h", "/System/Volumes/Data"]);
  const lines = out.split("\n");
  if (lines.length < 2) return { free: "?", pct: "?" };
  const cols = lines[1].trim().split(/\s+/);
  return { free: cols[3] || "?", pct: cols[4] || "?" };
}

async function getRamFree() {
  const out = await sh("/usr/bin/memory_pressure", [], 5000);
  const m = out.match(/System-wide memory free percentage:\s*(\d+%)/);
  if (m) return m[1];
  const pct = Math.round((os.freemem() / os.totalmem()) * 100);
  return `${pct}%`;
}

async function getLaunchAgents() {
  const out = await sh("/bin/launchctl", ["list"]);
  const lines = out.split("\n");
  const agents = {};
  for (const line of lines) {
    const parts = line.split("\t");
    if (parts.length < 3) continue;
    const [pid, exitCode, label] = parts;
    if (label.startsWith("com.user.") || label.startsWith("local.")) {
      agents[label] = pid && pid !== "-" ? `Running (${pid})` : (exitCode === "0" ? "Idle" : `Error (${exitCode})`);
    }
  }
  const total = Object.keys(agents).length;
  const running = Object.values(agents).filter((v) => v.startsWith("Running")).length;
  const errored = Object.entries(agents).filter(([, v]) => v.startsWith("Error")).map(([k]) => k);
  return {
    summary: errored.length ? `Err: ${errored.join(", ")}` : `${running}/${total} running`,
  };
}

async function getAgentApps() {
  const ps = await sh("/bin/ps", ["-eo", "comm,args"]);
  const lines = ps.split("\n");
  const agyRunning = lines.some((l) => l.includes("Antigravity.app/Contents/"));
  const claudeRc = lines.some((l) => l.includes("claude remote-control"));
  const claudeSessions = lines.filter((l) => l.includes("--sdk-url https://api.anthropic.com/v1/code/sessions")).length;
  return {
    antigravity: agyRunning ? "Running" : "Stopped",
    claudeRc: claudeRc ? `Online (${claudeSessions} sess)` : "Idle",
  };
}

async function pushStatus() {
  try {
    const [disk, ramFree, agents, launchd] = await Promise.all([
      getDisk(),
      getRamFree(),
      getAgentApps(),
      getLaunchAgents(),
    ]);
    const payload = {
      ok: true,
      host: "Mac mini M2 (16GB)",
      diskFree: disk.free,
      diskUsedPct: disk.pct,
      ramFree,
      uptime: formatUptime(os.uptime()),
      agents,
      services: {
        transport: "Tailscale Push",
        launchAgents: launchd.summary,
      },
    };
    await fetch(PUSH_URL, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Authorization": `Bearer ${TOKEN}`,
      },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(4000),
    });
  } catch {
    // Silent retry on next interval
  }
}

console.log(`mac-mini-status pusher started -> ${PUSH_URL}`);
pushStatus();
setInterval(pushStatus, 15000);

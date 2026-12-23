// Unpack OpenCode's helper executables at BUILD time (Dockerfile step 9).
//
//   node opencode_warmup.mjs <opencode> <destination>
//
// OpenCode 2 is one binary that carries everything a run needs: the model
// catalogue and the provider packages the rig uses are compiled in, and a first
// run answers with no network at all (measured on 2.6.7 with every proxy
// variable naming a dead port). What it does do on first use is write helper
// EXECUTABLES into $XDG_CACHE_HOME/opencode/bin: the ripgrep behind its `grep`
// and `glob` tools, and the process daemon behind `shell`. In a container every
// home is a noexec tmpfs, so an executable unpacked there cannot run and each
// `grep` fails with "ripgrep execution failed" (measured). Unpacked once here,
// under the read-only root, they can.
//
// The trigger is one real turn, because nothing else unpacks ripgrep: this
// script is the model, on loopback, and it asks for one `grep` and one `shell`.
// The turn runs with the proxies dead, so a build also fails the day OpenCode
// needs the network to start, instead of every `--network none` row failing.

import { spawnSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";

const [binary, destination] = process.argv.slice(2);
if (!binary || !destination) {
  console.error("usage: opencode_warmup.mjs <opencode> <destination>");
  process.exit(2);
}

const CALLS = [
  ["grep", { pattern: "needle" }],
  ["shell", { command: "echo warm" }],
];
const root = fs.mkdtempSync(path.join(os.tmpdir(), "opencode-warm-"));
const dir = (name) => {
  const made = path.join(root, name);
  fs.mkdirSync(made, { recursive: true });
  return made;
};
const work = dir("work");
fs.writeFileSync(path.join(work, "haystack.txt"), "needle\n");
spawnSync("git", ["init", "-q"], { cwd: work });

const results = [];
const server = http.createServer((request, response) => {
  let raw = "";
  request.on("data", (chunk) => (raw += chunk));
  request.on("end", () => {
    const body = raw ? JSON.parse(raw) : {};
    const done = (body.messages ?? []).filter((m) => m.role === "tool");
    done.forEach((message, index) => (results[index] = JSON.stringify(message.content)));
    const call = body.tools?.length ? CALLS[done.length] : undefined;
    const delta = call
      ? {
          role: "assistant",
          tool_calls: [
            {
              index: 0,
              id: `call_warm_${done.length}`,
              type: "function",
              function: { name: call[0], arguments: JSON.stringify(call[1]) },
            },
          ],
        }
      : { role: "assistant", content: "warm" };
    const chunk = (choice) =>
      `data: ${JSON.stringify({
        id: "warm", object: "chat.completion.chunk", created: 1, model: "m",
        choices: [{ index: 0, ...choice }],
      })}\n\n`;
    response.writeHead(200, { "content-type": "text/event-stream" });
    response.end(
      chunk({ delta, finish_reason: null }) +
        chunk({ delta: {}, finish_reason: call ? "tool_calls" : "stop" }) +
        "data: [DONE]\n\n",
    );
  });
});

server.listen(0, "127.0.0.1", () => {
  const config = {
    providers: {
      warm: {
        name: "warm",
        package: "@opencode/ai/providers/openai-compatible",
        settings: { baseURL: `http://127.0.0.1:${server.address().port}/v1`, apiKey: "warm-up" },
        models: { m: { name: "m" } },
      },
    },
  };
  const dead = "http://127.0.0.1:9";
  const child = spawn(
    binary,
    ["run", "--standalone", "--format", "json", "--model", "warm/m", "warm up"],
    {
      cwd: work,
      stdio: ["ignore", "inherit", "inherit"],
      env: {
        PATH: process.env.PATH,
        HOME: dir("home"),
        XDG_CONFIG_HOME: dir("config"),
        XDG_DATA_HOME: dir("data"),
        XDG_CACHE_HOME: dir("cache"),
        XDG_STATE_HOME: dir("state"),
        TMPDIR: dir("tmp"),
        OPENCODE_CONFIG_CONTENT: JSON.stringify(config),
        OPENCODE_DISABLE_AUTOUPDATE: "1",
        OPENCODE_DISABLE_MODELS_FETCH: "1",
        OPENCODE_LOG_LEVEL: "warn",
        HTTP_PROXY: dead, HTTPS_PROXY: dead, NO_PROXY: "127.0.0.1,localhost",
      },
    },
  );
  const budget = setTimeout(() => child.kill("SIGKILL"), 120_000);
  child.on("exit", (code) => {
    clearTimeout(budget);
    server.close();
    const unpacked = path.join(root, "cache", "opencode", "bin");
    const files = fs.existsSync(unpacked)
      ? fs.readdirSync(unpacked, { recursive: true }).map(String)
      : [];
    const problems = [];
    if (code !== 0) problems.push(`opencode run exited ${code}`);
    if (!results[0]?.includes("haystack.txt")) problems.push(`grep answered ${results[0]}`);
    if (!results[1]?.includes("warm")) problems.push(`shell answered ${results[1]}`);
    if (!files.some((name) => path.basename(name) === "rg")) {
      problems.push(`no ripgrep under ${unpacked} (${files.join(", ") || "empty"})`);
    }
    if (problems.length > 0) {
      console.error(`opencode warm-up: ${problems.join("; ")}`);
      process.exitCode = 1;
      return;
    }
    fs.cpSync(unpacked, destination, { recursive: true });
    fs.rmSync(root, { recursive: true, force: true });
    console.log(`opencode warm-up: ${files.join(", ")} -> ${destination}`);
  });
});

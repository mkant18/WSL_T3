// Managed by wsl-t3 install: Prompt Best-Practices Shim extension for Pi.
// Subscribes to `before_agent_start`, runs the shared Python engine (fail-open),
// and injects matched best practices into the turn before the model starts.
import { execFileSync } from "node:child_process";
import { existsSync, realpathSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(realpathSync(fileURLToPath(import.meta.url)));
const REPO_ROOT = process.env.WSL_T3_HOME || resolve(HERE, "..", "..", "..");
const VENV_PY = resolve(REPO_ROOT, ".venv", "bin", "python");

export default function promptShimExtension(pi) {
  pi.on("before_agent_start", (event) => {
    try {
      if (!event || event.messageType !== "user" || !event.prompt) return;
      if (!existsSync(VENV_PY)) return;
      const sessionId = event.sessionId || event.session_id || (pi && (pi.sessionId || pi.session_id)) || "";
      const cwd = event.cwd || (pi && pi.cwd) || process.cwd();
      const stdout = execFileSync(
        VENV_PY,
        ["-I", "-m", "wsl_t3.prompt_shim", "--host", "pi"],
        {
          input: JSON.stringify({ prompt: event.prompt, session_id: sessionId, cwd }),
          encoding: "utf8",
          timeout: 3000,
          stdio: ["pipe", "pipe", "ignore"],
        },
      );
      if (!stdout || !stdout.trim()) return;
      const parsed = JSON.parse(stdout);
      if (parsed && typeof parsed.text === "string" && parsed.text.trim()) {
        return {
          message: {
            customType: "wsl-t3-prompt-shim",
            content: parsed.text,
            display: false,
          },
        };
      }
    } catch {
      // Fail-open: never block a Pi turn if the shim errors or times out.
    }
  });
}

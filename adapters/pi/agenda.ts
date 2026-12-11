// Agenda, Pi adapter: the `agenda` tool and the per-turn due list, both from the shared core via bin/agenda.
// Load it with `pi install git:github.com/zzzubair/hermes-agenda` or `pi -e adapters/pi/agenda.ts`.
import { execFile, execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const BIN = process.env.AGENDA_BIN || fileURLToPath(new URL("../../bin/agenda", import.meta.url));

// Closing an item may wait for the store lock and a `hermes` cancel (up to 30s), so allow more than that.
// AGENDA_PROJECT tells the core which project's list this session works on.
function run(args: string[], cwd?: string): Promise<string> {
  const env = { ...process.env, AGENDA_PROJECT: cwd || process.cwd() };
  return new Promise((resolve, reject) =>
    execFile(BIN, args, { encoding: "utf8", timeout: 60000, env }, (err, out) =>
      err ? reject(new Error(out?.trim() || err.message)) : resolve(out.trim()),
    ),
  );
}

export default function (pi: any) {
  // The description names the project Pi was started in, so it's asked the same way run() is.
  const env = { ...process.env, AGENDA_PROJECT: process.cwd() };
  const schema = JSON.parse(execFileSync(BIN, ["schema"], { encoding: "utf8", env }));

  pi.registerTool({
    name: "agenda",
    label: "Agenda",
    description: schema.description,
    parameters: schema.parameters,
    // `call` exits non-zero on a failed action; run() then throws, and Pi reports a tool error.
    async execute(_id: string, params: Record<string, unknown>, _signal?: unknown, _update?: unknown, ctx?: any) {
      const text = await run(["call", JSON.stringify(params)], ctx?.cwd);
      return { content: [{ type: "text", text }], details: {} };
    },
  });

  // The injected message is kept in the session, so the core only returns a new or changed list.
  pi.on("before_agent_start", async (event: any, ctx: any) => {
    if (event.messageType !== "user") return;
    // No session id: no dedupe, so the full list goes each time rather than being wrongly held back.
    const sid = ctx.sessionManager?.getSessionId?.();
    const text = await run(sid ? ["hook", "text", `pi:${sid}`] : ["hook", "text"], ctx.cwd).catch(() => "");
    if (text) return { message: { customType: "agenda", content: text, display: false } };
  });
}

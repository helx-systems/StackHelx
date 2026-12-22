# 1.7: agents can drive the stack over MCP

**Goal:** an agent can start a stack, read why it failed, fix it and stop it, and
the user sees and controls the same stack in the dashboard.

**Why:** the prompt StackHelx hands to agents names `stackhelx_up`,
`stackhelx_down` and `stackhelx_free`. None of them exists. `stackhelx_run`
returns only an exit code, `stackhelx_status` returns configuration instead of
state, and the dashboard's MCP activity panel always reads 0 because the
counters live in another process.

## Approach

| Option | Trade-off |
|---|---|
| **A. The MCP calls the running `serve` API (chosen)** | One owner of processes: agent and dashboard see the same thing. Needs `serve` open |
| B. The MCP runs its own `Runner` | No server needed, but the dashboard cannot control those processes and they are tied to the agent session |

## Constraints

- No new dependencies. No new screens.
- If `serve` is closed, fail with the command that opens it. Never start it silently.
- Every network call and every wait has a finite timeout.
- `down` answers after the stack has stopped, not when the stop is requested.
- Anything launched with `shell=True` is stopped with `runner._terminate_tree`.
- Tests use real processes and sockets. Each new test is seen red first.

## Sprint 1: what already exists tells the truth

- [ ] `scripts.run_captured(stack, name, extra_args, timeout) -> (code, output)`;
      `stackhelx_run` returns the output, last 8,000 characters, colour turned off.
- [ ] A script cannot read the protocol's stdin.
- [ ] A script that never ends is stopped with its whole tree (`timeout`, default 600 s).
- [ ] Both agent prompts (`cli.py`, `app.js`) name only tools in `tools/list`, pinned by a test.

**Done when:** a failing script shows its cause to the agent, and the contract test passes.

## Sprint 2: up, down, logs, live status

- [ ] `client.py`: `request(method, path, body, port)` against loopback, no proxies, typed `ServerError`.
- [ ] `GET /api/projects/{pid}`: one project's view, without the paginated list.
- [ ] `stackhelx_up(path, profile)`: registers if needed, waits up to 50 s. On failure, error plus last log lines.
      Still starting after 50 s is reported as such, not as a failure.
- [ ] `stackhelx_down(path)`: waits until stopped. A stack started outside StackHelx is
      reported with its port, not claimed as stopped.
- [ ] `stackhelx_logs(path, service, lines)`.
- [ ] `stackhelx_status` adds `live`.
- [ ] `stackhelx mcp --port` for a `serve` on another port, same as `logs` and `stats`.

**Done when:** one test drives a real `serve` and a real `mcp` process through
up, logs, failure with its cause, down, and port free.

## Sprint 3: activity panel, docs, release

- [ ] MCP calls are recorded on disk through `history`; the panel and `mcp-status` read them.
- [ ] README, `docs/`, `docs/es/` and CHANGELOG, checked by running the commands.
- [ ] Version 1.7.0. The tag and the PyPI release wait for the owner.

**Done when:** calls made by one process show up in the dashboard, and the full
suite passes on Linux, macOS and Windows.

## Later, not in 1.7

- Sprint 4: update button (#26), on demand, against PyPI.
- Sprint 5: `shx up` runs recorded in `history`.

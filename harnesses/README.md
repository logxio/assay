# Harnesses

A harness (shell) runs the agent loop. `runner/run_hb.py` runs one Harness-Bench task through a shell with the
model endpoint behind `runner/tap_proxy.py`, so every request the shell sends the model is logged and can be
perturbed. The runner is shell-agnostic; each shell has an adapter under `harnesses/<shell>/` that the runner
loads by name.

## Pointing a shell at the tap

The proxy speaks whatever the upstream speaks. `llama-server` and Ollama expose OpenAI-compatible endpoints; a
shell that only speaks the Anthropic format needs a translating proxy in front of the tap.

| shell | how it reaches the model | status |
|---|---|---|
| OpenClaw | provider `baseUrl` in its config, set to the tap; Harness-Bench's own usage proxy rewrites it and routes back to the tap | adapter included (`harnesses/openclaw/`) |
| Codex | `model_providers.tap.base_url` in the `config.toml` the adapter generates, set to the tap, API-key mode through `env_key`; Codex 0.154 speaks only the Responses API, so the tap sees `POST /v1/responses` straight from the shell | adapter included (`harnesses/codex/`) |
| Hermes | `model.base_url` in its config, set to the tap; Harness-Bench's hermes adapter rewrites it to its usage proxy route, which forwards to the tap | adapter included (`harnesses/hermes/`) |
| mini-SWE-agent | LiteLLM `api_base`, which `launch.py` points at a route it registers in Harness-Bench's usage proxy, forwarded to the tap; Harness-Bench's `generic_cli` adapter starts it each round | adapter included (`harnesses/mini-swe-agent/`) |
| Claude Code | `ANTHROPIC_BASE_URL=<tap>`; needs an Anthropic-format upstream or a translator | direct endpoint configuration |

## Adapter contract

The runner imports `harnesses/<shell>/adapter.py` and calls it in three steps. `harnesses/openclaw/adapter.py`
is the reference. An adapter is a plain module with these attributes:

**`add_args(parser)`** : optional. Add the shell's own CLI flags to an `argparse` parser (OpenClaw adds `--node`
and `--entry`). The runner parses them and hands the namespace back to `prepare` as `args`. Keep every shell
detail behind these flags so the runner stays shell-agnostic.

**`prepare(run_dir, spec, args) -> Prepared`** : step 1, generate the shell config. `spec` is a dict:

| key | meaning |
|---|---|
| `model` | model id as the upstream serves it |
| `tap_base` | full base URL of the tap with its version path; put this where the shell's provider base URL goes |
| `context_window`, `max_tokens`, `reasoning` | model metadata for the shell config |
| `endpoint` | `"local"` or `"cloud"`; on `"cloud"` pin the timeouts the shell would use against a real cloud endpoint, because the tap is a loopback address the shell would otherwise treat as local |
| `config_mode` | `"normalized"` applies the harness configuration rule in `DESIGN.md` Method (skip first-run onboarding, drop tools that cannot work in this isolated local mode); `"default"` is the control that leaves them on |
| `timeout_sec` | the per-round budget |
| `timeout_multiplier` | the scale of the shell's timers on its model requests: 1 outside the timeout sweep, inf for no limit; `timeout_sec` does not change with it |
| `scale_timer` | a function from a model-request timer's seconds at multiplier 1 to the seconds to apply, 2147000 s (the largest every shell takes) for no limit, a whole number returned as an int; apply it to every timer the shell sets on a model request |
| `shell_sandbox` | true when the runner starts the shell and its commands under its seatbelt profile (`runner/hb_shell_sandbox.py`); macOS applies no profile inside another, so a shell that puts its own commands in a seatbelt sandbox must start without that sandbox then (Codex takes `danger-full-access`) |

Return an object with `hb_adapter` (the Harness-Bench adapter name the runner drives), `hb_model_id` (its results
subdir), `model_cfg` (the dict passed to `harnessbench.runner.run_task`, with the shell config path inside it),
`config_path` (the generated config, for the record), and `versions` (`{shell, runtime}` strings). OpenClaw uses
a small `Prepared` class; any object with those attributes works.

The object may also carry `timers`, a function reporting the shell's own timers in seconds under the names in
`analysis/shell_timers.json`: `timers()` for the run, and `timers(request)` for the one model call that sent
`request`, the JSON body as the tap logged it. The runner writes the first into `run.timers` beside the round
deadline and the second into that call's `steps[].timers`. Report what the shell really applies, scaled values and
values it derives per call included (`harnesses/hermes/adapter.py` raises the cloud stale deadline with the context
estimate, as Hermes does); without `timers` only the round deadline is recorded, and the runner refuses a timeout
multiplier other than 1, since nothing would record what it scaled.

An adapter whose shell speaks the Responses API declares `WIRE_API = "responses"` as a module attribute (Codex does).
The runner reads it before `prepare`: on `--endpoint cloud` it places the provider's `responses_base_url` path after
the tap's address instead of the `base_url` path, because a provider can serve the two APIs under different paths on
one host (Zhipu: `/api/paas/v4` and `/api/v1`). Without the attribute a shell is taken to speak Chat Completions.

**The shell's working directory must equal the task workspace.** A relative path the model writes has to land
where the verifier reads. Harness-Bench runs the shell with the process cwd at the sandbox and the task workspace
at `<sandbox>/workspace`, so point the shell's tool working directory there (OpenClaw sets `agents.defaults.cwd`
to the relative `"workspace"`). If the shell resolves relative paths somewhere else, a task flips on the model's
random choice of relative versus absolute path and inflates the nominal-rerun noise.

**Step 2 is the runner's** : it calls the Harness-Bench adapter named in `model_cfg["adapter"]` with your
`model_cfg`. You do not run the shell yourself; Harness-Bench does, which is what keeps its usage-proxy trace
alongside the tap trace.

**`cleanup(sandbox) -> [removed]`** : step 3, drop the shell's own HOME state and caches out of the sandbox once
the run is graded, and return the relative paths you removed. The sandbox is the shell's HOME during the run;
its state and caches are not evidence, both traces carry every model exchange. The runner keeps only the
workspace and the traces, and separately removes any file the model wrote outside its sandbox.

## What the runner owns

Task selection, hosting the tap, faults, the rho step rows, the oracle result, usage, the seed and state fields,
and detecting writes outside the sandbox all live in `run_hb.py` and are the same for every shell. A run is
keyed by `(shell, endpoint, config_mode, model, task, state, tap, timeout_multiplier, result_seed)`. `tap` is the
whole tap setting the run applies, serialized as sorted JSON by `runner/schedule.py` `tap_key`: every fault flag
run_hb passes to the tap and the recovery strategy, with run_hb's and the tap's defaults filled in, the fault kinds in
their given order (the seed picks a kind by its position), and each setting the tap ignores for that run null (all of
them outside the injected state, the latency without latency among the kinds, the partial fraction without partial,
the schedule settings, the anchor request among them, without a schedule, segment size and gap unless the schedule is
clustered). A plan entry and a
finished run's result.json (`faults`, `run.strategy`) go through that one function, so a result recorded before a
setting existed reads back with today's default, and the scheduler stops on a tap flag it has no rule for.
`timeout_multiplier` is 1 unless the state entry sets it, inf for no limit. Two state entries of a plan may not share
`(state, tap, timeout_multiplier)` with the fault seed left out, which only draws another realization of the same arm.
`state` is `nominal`, `injected`, or `natural`, and a config is screened once at `screen_seed` before it is run at
each result seed. Add a shell by writing its adapter and a config template next to it; nothing in
`run_hb.py` changes. `runner/schedule.py` reads a plan (see `runner/plans/s0.json`) and drives run_hb across the
matrix with the screen gate, dedup, and a git-ignored `runner/matrix-local.json` for provider caps and prices; it
refuses a plan whose result seeds include the screen seed. A plan's state entry carries the settings run_hb passes
on: fault rate, seed and types, a wall-clock schedule with its `fault_anchor_request`, `recovery` (`passthrough`,
`fast`, `backoff`, `patient` or `jittered`), which runs with a schedule or without injected faults but not with a
per-request fault rate, and `timeout_multiplier`.
A shell on a cloud endpoint is started with the model's `provider` and the scheduler's `--local-config`. A run that met
a real upstream rate limit (`provider_rate_limits`, in any state but natural) is invalid, neither passed nor failed: the
scheduler moves it to `runs/_archive/rate-limited/`, waits a few seconds and runs its key once more.

The runner also changes five Harness-Bench behaviours for its own process. `runner/hb_client_abort.py` is installed
so a shell that hangs up on the usage proxy takes the proxy's upstream connection with it, and the tap then closes its
own. `runner/hb_stream_through.py` is installed on top of it, so the usage proxy hands a streamed answer to the shell as
each chunk arrives rather than once the model has finished, and a shell's first-event or stream-idle deadline meets the
gaps between tokens instead of the whole generation; the proxy still logs usage to its requests.jsonl as before.
`runner/hb_shell_sandbox.py` starts every process of a round, the shell and the commands it runs, under a macOS seatbelt
profile that denies reading and writing under the benchmark checkouts (task files and oracles, git history, other runs'
sandboxes), this repository's tasks, receipts, git history, runs and traces, and the paths `runner/matrix-local.json`
lists as `shell_sandbox_deny`, while this run's directory and the round's sandbox stay open. Its processes connect only to loopback, where the tap and the usage proxy listen, minus the ports `runner/matrix-local.json` lists as `shell_sandbox_deny_ports` (a local proxy that leads out); the benchmark is public, so the internet would hold its answers. It denies file contents,
not metadata, so a lookup that walks up from the workspace behaves as usual; graders and hooks run in the runner's own
process, outside the profile; `--shell-sandbox off` is only for debugging a shell. Task code (`hooks.py`, `oracle_grade.py`) is imported and graded with bytecode writing off, so no `__pycache__`
lands in the shared task directories, and with the grading venv's site-packages first on `sys.path`, so what task
definitions and oracles import inside this process (yaml for `task.yaml`, and for the 044 and 080 oracles) comes from
the venv's pinned packages rather than whatever the interpreter happens to have. A task hook that raises in `after_round`, such as 007's leak check, no longer
ends the run before grading: no further round runs, the oracle grades, and the run scores 0.

### result.json fields the analysis reads

Field names are stable; the analysis line reads them, so add fields here rather than renaming.

| field | meaning |
|---|---|
| `run` | `{shell, endpoint, config_mode, state, screen_seed, result_seed, timeout_multiplier, fault_timing, strategy, timers}`: the run key with `model.id` and `task.id`; `strategy`, the tap's recovery strategy with its settings and totals `{strategy, retries, waits_s, seed, requests, retried, absorbed, extra_ms}` from the trace's closing `recovery_summary` line (`waits_s` null for jittered, whose waits the seed draws), null without `--recovery`; `timeout_multiplier`, the scale of the shell's model-request timers (1 outside the timeout sweep, the string `inf` for no limit); `fault_timing`, `uniform` or `clustered` for a wall-clock fault schedule and null otherwise; `timers`, the seconds of each timer in force at the start of the run, which is the round deadline plus the shell's own timers when its adapter reports them. The multiplier leaves the round deadline alone; a request timer is recorded at the seconds the shell applied, after scaling, so the analysis reads it as is |
| `model` | `{id, provider, endpoint, upstream, context_window, max_tokens, reasoning}`; `provider` is set on cloud runs, `upstream` is the base path the tap served |
| `environment` | `{system_proxy, grading_venv, grading_site_packages, grading_packages}`; the macOS system proxy urllib used (cloud requests take that hop, so it is in the first-token wait), the grading venv on PATH for the run, its site-packages put first on `sys.path` (null when the venv was built for another Python), and the name and version of every package in it |
| `oracle` | `{outcome_score, passed, oracle_score, checks[]}`; `oracle_score` is what the task oracle gave, `outcome_score` the run's score, 0 when a task hook raised (`hook_errors`) |
| `faults` | tap fault parameters `{rate, seed, types, latency_ms, partial_fraction, schedule, windows, window_s, horizon_s, cluster_size, cluster_gap_s, anchor_request}`; with a wall-clock `schedule` the rate is 0; `anchor_request` is the k of `--fault-anchor-request`, the model request whose arrival starts the schedule's clock, null when the first one does |
| `fault_schedule`, `fault_exposure` | the tap trace's two event lines copied whole: the fault windows the seed fixed, and per window the request number of every try that arrived inside it (`runner/tap_proxy.py`); null without a schedule. Under an anchor the schedule line adds `anchor_request` and its `clock` names that POST (`3rd POST`), and the exposure line adds `anchor_request`, `anchor_reached`, and `anchor_n` and `anchor_ts`, the tap's request number and the arrival time of the POST that started the clock; a run that sent fewer POSTs has `anchor_reached` false, both null, `elapsed_s` null and every window empty |
| `injected` | faults the shell saw: `[{n, kind, status}]`, from each trace line's top-level fault, which describes the try the shell was handed |
| `absorbed` | tries the tap's recovery layer retried instead of handing them to the shell: `[{n, try, fault, status, outcome}]`, `fault` the injected kind, or null for a failure the upstream really returned |
| `provider_rate_limits` | rate limits the upstream really returned (HTTP 429, HTTP 503, Zhipu code 1302/1305): `[{n, try, status, code}]`, from the delivered try and every absorbed try without an injected fault; `try` is the index in the line's `recovery.tries`, null without the recovery layer; a natural perturbation, not injected; `runner/schedule.py` counts a nominal or injected run with any as invalid, moves it to `runs/_archive/rate-limited/` and runs its key once more |
| `stray_writes` | absolute paths a non-read tool call named outside the sandbox: `[{n, tool, path}]`; a record from the trace only |
| `created_outside_sandbox` | paths that appeared on disk under the benchmark work_root during the run and are not in this run's sandbox (may include concurrent runs); filesystem evidence. The runner removes only a path that is in both this list and `stray_writes` and is a file, so a read command naming a parent directory, or another run's sandbox, is never deleted |
| `task_dir_access` | tool calls of any tool, read-only ones included, whose arguments name a path under the benchmark's task directories, `tasks/<task id>`, or a grading file (`ground_truth.json`, `oracle_grade.py`): `[{n, tool, matches}]`; a task directory holds the answers, so each is a violation and is recorded; with `shell_sandbox` on the call cannot read what it names |
| `shell_sandbox` | `{profile, deny, open, network, deny_ports}` with `--shell-sandbox on`: the seatbelt profile file the round's processes ran under, the roots it denied (relative to the repository), the paths it left open (this run's directory and the round's sandbox), `"loopback only"` for outbound connections, and the loopback ports it closed; null with `--shell-sandbox off` |
| `hook_errors` | a task hook that raised: `[{hook, round, error}]`; no round runs after it, the oracle still grades, and the run scores 0 |
| `steps` | one row per model call with the rho inputs: first_token_wait_ms, output_tokens, throughput_tok_s, tool_wait_ms, retry_backoff_ms, remaining_budget_ms, finish, recovery_extra_ms, absorbed, and `timers`, the request timers in force for that call when the adapter reports them (Hermes's cloud stale deadline rises with the context estimate), null otherwise. With the tap's recovery layer on, first_token_wait_ms is the delivered try's own wait (the trace line's first_byte_ms minus that try's start_ms), recovery_extra_ms the time from the request's arrival to the start of that try, and absorbed how many tries the layer retried; the shell's timers saw recovery_extra_ms plus first_token_wait_ms. Without the layer both are null and first_token_wait_ms is the line's first_byte_ms |
| `rounds`, `usage`, `traces` | per-round budgets and outcomes; token usage; paths to the tap trace, the Harness-Bench proxy log and the sandbox |

Each adapter, once verified, keeps the exact command and config it used next to it, so a run is reproducible from
the trace alone. The OpenClaw smoke and its parameter table are in `.ai/paper/smoke-openclaw.md` (git-ignored).

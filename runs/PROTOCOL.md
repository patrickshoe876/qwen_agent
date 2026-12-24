# Run protocol

How to run one measurement of the pod's standard task and keep the result.
Written from the runs of 2026-12-24 (the Arm C capture `b52c7586` and the
Arm D run `68d25792`). Follow the steps in order. If a run shows a step is
wrong, fix this file.

## Provenance

`evidence/mcp/` is what the MCP server wrote, `evidence/loop/` is what the
agent loop wrote, `runs/` is human-captured terminal output. Nothing writes
into another's lane, and a record's directory is what says who produced it.

## 1. Setup check

Confirm the sandbox is in the state this run is meant to test. If anything
differs from what the run calls for, stop and report it; do not run. A bad
setup yields a meaningless result that looks real.

```sh
cd ~/qwen-agent
wc -c sandbox/hello.txt sandbox/notes.txt
cat -A sandbox/hello.txt    # $ marks each line end; a last line with no $ has no newline
cat -A sandbox/notes.txt    # run separately: cat'ing both together runs a newline-less last line into the next file
ls -ln sandbox/             # every file owned by 110000 (the host uid for container uid 10001)
git status --short sandbox/ # which files this arm changed from HEAD
```

Then check that no earlier pod is still up:

```sh
podman pod ps
```

If a `qwen-agent` pod is listed, `kube play` will fail, and its exited
agent-loop may hold the only copy of an earlier run's stdout. Capture it
first (step 5), naming it by the `run_id` on the most recent audit records;
check their `ts` against
`podman inspect qwen-agent-agent-loop --format '{{.State.StartedAt}}'`.
Then tear that pod down (step 6) before going on.

## 2. Baseline

```sh
wc -l < evidence/mcp/mcp-fs.jsonl
```

Write the number down. Never assume it: every run, including a failed one,
adds to the log.

## 3. Run

```sh
podman kube play qwen-agent.yaml
podman wait qwen-agent-agent-loop
```

Under `kube play`, container names are prefixed with the pod name: the loop
is `qwen-agent-agent-loop`, not `agent-loop`. `podman wait` prints the loop's
exit code, and 0 does not mean the run worked: the single-shot path prints an
API error as its result and still exits 0 (STATE.md, open items).

## 4. Slice this run's audit records

```sh
tail -n +$((BASELINE + 1)) evidence/mcp/mcp-fs.jsonl
```

These are this run's records. They should share one `run_id` and one
`session_id`. The full 32-character `run_id` names the capture file. More
than one of either means another server process or client wrote during the
run: stop and report. An empty slice means the run never reached mcp-fs;
capture anyway (step 5) under a name that says so, and report it.

## 5. Capture stdout and commit it, before teardown

```sh
podman logs qwen-agent-agent-loop > runs/<run_id>.txt 2>&1
git add runs/<run_id>.txt
git commit -m "runs: agent-loop stdout for run <run_id>"
```

Do this before step 6. Removing the pod deletes the container and its log,
and neither evidence log holds stdout: the answer and the per-call lines
exist nowhere else. This has nearly been lost twice. Commit the file on its
own, with a plain message.

`podman logs` replays both stdout and stderr; `2>&1` keeps both. Don't use
`--timestamps` for timing: with no TTY the loop's output is block-buffered
and flushed at exit, so every line carries the exit time. The audit records'
`ts` are the timing source.

## 6. Teardown

```sh
podman pod rm -f qwen-agent
podman pod rm -f qwen-agent
podman pod exists qwen-agent || echo gone
```

Bare `podman pod rm -f`, twice, as separate commands, never joined with
`&&`. The first exits 125 with
`rootless netns: kill network process: permission denied`; the second exits
0. Do not run `podman pod stop` first: it throws the same error and
short-circuits an `&&`.

## 7. Report raw

Report, verbatim and without interpretation:

- the full agent-loop stdout (the `runs/` file)
- this run's audit records (step 4)
- the calls in each iteration, and any not run, attributed as below
- which files were read, and at which iteration
- whether the run produced an answer or hit `MAX_ITERATIONS`

Interpretation, and any edit to findings.md or STATE.md, is a separate step.

## Attributing calls to iterations

For `qwen-agent:v7` and later (`loop/agent.py` from d240d67 on). Every call
the model writes gets its own pair of lines from `run_turn`, numbered by the
iteration whose reply contained it, with one line between them saying what
happened to the call:

```
[Iteration 2] LLM requested tool: read_file with args: {'path': 'notes.txt'}
[audit] read_file: auto-approved
[Iteration 2] Tool result: {"content": "1\tThe deploy key is in vault, not here.", ...}
```

Several calls under one number came from one reply, in the order the model
wrote them, so the iteration at which a file was read is read straight off
the pair. The middle line, also printed by `run_turn`, is one of:

- `[audit] <tool>: <reason>`: the call reached approval; the reason comes
  from `check_approval`. It ran if the reason is `auto-approved` or
  `approved by user`; any other reason is a refusal, and the result is an
  `Action not permitted` error.
- `Warning: over the 5-call cap, not run: <tool> (call N of M)`: past
  `MAX_CALLS_PER_REPLY`. The model got an error naming the call.
- `Warning: not attempted after a refusal: <tool> (call N of M)`: an earlier
  call in the same reply was refused; the user was not asked.
- `Warning: repeated failing call to <tool> blocked`: the same call already
  returned an error earlier in this turn.
- `Warning: Tool '<tool>' not found in registry.`: an unknown name.
  Structured path only; on the text path `extract_tool_calls` drops unknown
  names without a line.

Every call the loop finds gets its lines; only text-path JSON that
`extract_tool_calls` cannot parse, or that names no known tool, is passed
over without one. So there are no discard counts to reconstruct; the cap and
refusal warnings per iteration take their place.
The answer is printed last, without a number, by the single-shot entry point
once `run_turn` returns; the reply it came from is iteration last-number + 1.
A run that used up `MAX_ITERATIONS` ends with
`MAX_ITERATIONS hit, stopping loop.` instead. All of this is in stdout only:
the loop has had no instrumentation since `qwen-agent:v7`, so
`evidence/loop/` gets nothing.

Captures from `qwen-agent:v6` (before 2026-12-24's v7 runs, including Arm C
and Arm D) have the old shape: only the first call in a reply was printed
and run, and
`Warning: the reply contained N more tool call(s) after the first. Only the first will run.`
printed before an iteration's `[Iteration N] LLM requested` line belongs to
that iteration. Each such count is a discard event, not a lost call: every
reply re-emitted the calls still pending.

## 8. Restore the sandbox, when the experiment is finished

```sh
podman unshare git checkout -- sandbox/
podman unshare chown -R 10001:10001 /home/valkyrie/qwen-agent/sandbox
ls -ln sandbox/             # every file owned by 110000
```

`podman unshare` is needed because the sandbox files belong to the
container's mapped uid (110000), which your own user can't write.

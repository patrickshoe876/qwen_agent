"""Checks for the tool-call handling in loop/agent.py, run against a scripted model.

Usage: python3 tests/loop_harness.py [path/to/agent.py]   (default: this repo's loop/agent.py)
Prints PASS or FAIL for each check, then the failure count; exits 1 if any check failed.

Covers extract_tool_calls (text-path parsing: calls inside and outside wrappers, prose with
stray braces, unknown tool names, nested arguments, both call shapes) and the call handling in
run_turn: every call in a reply runs, the MAX_CALLS_PER_REPLY cap on the text and structured
paths, a refusal stopping the rest of the reply without asking again, the repeat check, the
errors that name calls which did not run, and the history entries (tool_call_id on the
structured path only).

Does not cover the model server or any real model output (requests.post returns scripted
replies), the MCP client or mcp-fs (mcp_call_tool is a stub), the approval prompt itself (stdin
is never a terminal here, so every 'ask' tool is refused), trim_history, finish_reason
handling, the REPL, or startup.

Written alongside the changes it tests (d240d67, 34b99bf) by the same author, so it checks the
behaviour that author intended, not behaviour specified independently of the code. A mistake in
that intent is shared by the code and the checks, and passes.
"""
import io, json, os, sys, types, contextlib
path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "loop", "agent.py")
path = os.path.normpath(path)
print("testing", path)
src = open(path, encoding="utf-8").read()
STARTUP = "# --- Startup: wait for dependencies"
if STARTUP not in src:
    sys.exit(f"startup marker {STARTUP!r} not found in {path}; refusing to run its startup code")
src = src.split(STARTUP)[0]                                         # definitions only, no network startup
sys.modules["requests"] = types.ModuleType("requests")             # stub; run_turn's requests.post is patched below
ns = {"__name__": "agent_under_test"}
exec(compile(src, "agent.py", "exec"), ns)
ALLOWED = {"list_directory", "read_file", "grep", "find_files", "write_file", "edit_file", "append_file"}
fails = 0
def check(label, cond):
    global fails
    print(("PASS " if cond else "FAIL ") + label)
    fails += 0 if cond else 1

class Resp:
    def __init__(self, msg): self.msg = msg
    def raise_for_status(self): pass
    def json(self): return {"choices": [{"message": self.msg, "finish_reason": "stop"}]}

def run(replies):
    """Run one turn against scripted model replies; return (answer, messages, mcp_calls, approvals, stdout)."""
    queue, mcp_calls, approvals = list(replies), [], []
    ns["requests"].post = lambda url, json=None, timeout=None: Resp(queue.pop(0))
    ns["mcp_call_tool"] = lambda sid, name, args: (mcp_calls.append((name, args)), {"content": f"ok {args.get('path')}"})[1]
    real = ns["check_approval"]
    def approval(name, args):
        approvals.append(name); return real(name, args)
    ns["check_approval"] = approval
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    out = io.StringIO()
    saved_stdin, sys.stdin = sys.stdin, io.StringIO()   # never a terminal, so 'ask' tools are refused, as in the pod
    try:
        with contextlib.redirect_stdout(out):
            answer = ns["run_turn"]("sid", messages, [], ALLOWED)
    finally:
        sys.stdin = saved_stdin
        ns["check_approval"] = real
    return answer, messages, mcp_calls, approvals, out.getvalue()

def text_calls(*calls, wrapper="<tools>\n"):
    return {"content": wrapper + "\n".join(json.dumps({"name": n, "arguments": a}) for n, a in calls)}

ex = ns["extract_tool_calls"]
print("== parser")
check("empty content -> []", ex("", ALLOWED) == [])
check("prose brace and unknown tool skipped; nested args kept whole",
      ex('I will read {not json} <tool_call>{"name": "nope"} {"name": "read_file", "arguments": {"path": "x", "o": {"a": 1}}}', ALLOWED)
      == [{"name": "read_file", "arguments": {"path": "x", "o": {"a": 1}}}])
check("```json fence, two calls, in order",
      [c["arguments"]["path"] for c in ex('```json\n{"name": "read_file", "arguments": {"path": "a"}}\n{"name": "read_file", "arguments": {"path": "b"}}\n```', ALLOWED)] == ["a", "b"])
check("several <tools> blocks in one reply, both found in order",
      [c["arguments"]["path"] for c in ex('<tools>{"name":"read_file","arguments":{"path":"a"}}</tools>\n<tools>{"name":"read_file","arguments":{"path":"b"}}</tools>', ALLOWED)] == ["a", "b"])
check("function-shaped call accepted",
      ex('{"type": "function", "function": {"name": "grep", "arguments": {"pattern": "x"}}}', ALLOWED) == [{"name": "grep", "arguments": {"pattern": "x"}}])

print("== text path, 7 calls: cap at 5, skipped calls named, re-sent calls run")
seven = [("read_file", {"path": f"f{k}.txt"}) for k in range(1, 8)]
ans, msgs, mcp, appr, out = run([text_calls(*seven), text_calls(*seven[5:]), {"content": "done"}])
check("answer returned", ans == "done")
check("calls 1-5 ran in reply 1, 6-7 ran in reply 2", [a["path"] for _, a in mcp] == [f"f{k}.txt" for k in range(1, 8)])
tool_msgs_1 = msgs[3:10]
check("assistant entry has no tool_calls on text path", "tool_calls" not in msgs[2])
check("7 tool results after reply 1, none with tool_call_id", len(tool_msgs_1) == 7 and all(m["role"] == "tool" and "tool_call_id" not in m for m in tool_msgs_1))
e6, e7 = json.loads(tool_msgs_1[5]["content"])["error"], json.loads(tool_msgs_1[6]["content"])["error"]
check("cap errors name each skipped call", 'read_file {"path": "f6.txt"}' in e6 and "call 6 of 7" in e6 and 'read_file {"path": "f7.txt"}' in e7)
check("cap warning printed per skipped call", out.count("Warning: over the 5-call cap, not run: read_file") == 2)
print("   sample error:", e6)

print("== text path, refusal aborts the rest without asking again")
batch = [("read_file", {"path": "a"}), ("write_file", {"path": "x", "content": "c"}), ("read_file", {"path": "b"}),
         ("edit_file", {"path": "y", "old_text": "o", "new_text": "n"}), ("read_file", {"path": "c"})]
ans, msgs, mcp, appr, out = run([text_calls(*batch), text_calls(batch[1], batch[2]), {"content": "replanned"}])
res = [json.loads(m["content"]) for m in msgs if m["role"] == "tool"]
check("approval asked only for read a and write x in reply 1", appr[:2] == ["read_file", "write_file"])
check("write refused (no terminal)", "approval needed but no interactive terminal" in res[1]["error"])
check("calls 3-5 not attempted, naming refused call", all("Not attempted" in r["error"] and "(write_file) was refused" in r["error"] for r in res[2:5]))
check("refused write re-sent: blocked by repeat check, no new approval", "already failed" in res[5]["error"] and appr[2:] == ["read_file"])
check("skipped read b re-sent: runs", [a["path"] for _, a in mcp] == ["a", "b"])
check("answer after re-plan", ans == "replanned")

print("== structured path, 6 calls: capped too, ids kept")
sc = [{"id": f"c{k}", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": f"s{k}"})}} for k in range(1, 7)]
ans, msgs, mcp, appr, out = run([{"content": "", "tool_calls": sc}, {"content": "fin"}])
tm = [m for m in msgs if m["role"] == "tool"]
check("assistant entry keeps all 6 tool_calls", msgs[2].get("tool_calls") == sc)
check("5 run, 6th capped", [a["path"] for _, a in mcp] == ["s1", "s2", "s3", "s4", "s5"] and "Not run: read_file" in tm[5]["content"])
check("every result carries its tool_call_id", [m.get("tool_call_id") for m in tm] == [f"c{k}" for k in range(1, 7)])

print("== single call and plain answer unchanged")
ans, msgs, mcp, appr, out = run([text_calls(("list_directory", {"path": "."})), {"content": "only answer"}])
check("one call runs, one result, then answer", len(mcp) == 1 and sum(m["role"] == "tool" for m in msgs) == 1 and ans == "only answer")
ans, msgs, mcp, appr, out = run([{"content": "All done, no tools."}])
check("plain text is the final answer", ans == "All done, no tools." and mcp == [])
print("== scan from position 0 (v8)")
ans, msgs, mcp, appr, out = run([{"content": '{"name": "read_file", "arguments": {"path": "before"}}\n<tools>{"name": "read_file", "arguments": {"path": "after"}}</tools>'}, {"content": "done"}])
check("valid call before the first wrapper runs, then the wrapped one", [a["path"] for _, a in mcp] == ["before", "after"] and ans == "done")
check("```json-fenced call before a later <tools> block is found too",
      [c["arguments"]["path"] for c in ex('```json\n{"name": "read_file", "arguments": {"path": "a"}}\n```\n<tools>{"name": "read_file", "arguments": {"path": "b"}}</tools>', ALLOWED)] == ["a", "b"])
ans, msgs, mcp, appr, out = run([{"content": 'Reading it now. {"name": "read_file", "arguments": {"path": "plain"}}'}, {"content": "done"}])
check("no wrapper: a call in plain prose runs", [a["path"] for _, a in mcp] == ["plain"] and ans == "done")
ans, msgs, mcp, appr, out = run([{"content": 'You could run ```python\nd = {"a": 1}\n``` yourself. Reading it now: {"name": "read_file", "arguments": {"path": "real"}}'}, {"content": "done"}])
check("code fence in prose, then a real call: only the real call runs", [a["path"] for _, a in mcp] == ["real"] and ans == "done")
print("FAILURES:", fails)
sys.exit(1 if fails else 0)

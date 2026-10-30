import sys
import json
import os
import requests
import time

MCP_URL = os.environ.get("MCP_FS_URL", "http://127.0.0.1:18000/mcp")

_next_id = 0

def mcp_request(method, params=None, session_id=None, notify=False):
    """Send one JSON-RPC message to the MCP server. Returns (result, headers)."""
    global _next_id

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id

    body = {"jsonrpc": "2.0", "method": method}
    if not notify:
        _next_id += 1
        body["id"] = _next_id
    if params is not None:
        body["params"] = params

    response = requests.post(MCP_URL, json=body, headers=headers, timeout=30)
    response.raise_for_status()

    # Notifications and empty responses have no body to parse
    if not response.text.strip():
        return None, response.headers

    text = response.text
    if text.lstrip().startswith("event:"):
        # SSE framing: find the line starting with "data: " and parse that
        for line in text.splitlines():
            if line.startswith("data: "):
                text = line[len("data: "):]
                break

    payload = json.loads(text)
    if "error" in payload:
        raise RuntimeError(f"MCP error: {payload['error']}")
    return payload.get("result"), response.headers

def mcp_initialize():
    result, headers = mcp_request("initialize", params={
        "protocolVersion": "2026-07-28",
        "capabilities": {},
        "clientInfo": {"name": "qwen-agent", "version": "1"},
    })
    sid = headers.get("mcp-session-id")
    if not sid:
        raise RuntimeError("No session ID returned from initialize")
    mcp_request("notifications/initialized", session_id=sid, notify=True)
    return sid

def mcp_list_tools(sid):
    result, _ = mcp_request("tools/list", session_id=sid)
    mcp_tools = result.get("tools", [])
    tools = []
    for tool in mcp_tools:
        entry = {
            "type": "function",
            "function": {
                "name": tool.get("name"),
                "description": tool.get("description", ""),
                "parameters": tool.get("inputSchema", {
                    "type": "object",
                    "properties": {}
                })
            }
        }
        tools.append(entry)
    return tools

def mcp_call_tool(sid, name, args):
    """Call an MCP tool and return its result as a dict."""
    try:
        result, _ = mcp_request("tools/call", session_id=sid,
                                params={"name": name, "arguments": args})
    except Exception as e:
        return {"error": f"MCP call failed: {e}"}

    content = result.get("content", [])
    if not content:
        return {"error": "Empty response from tool"}

    text = content[0].get("text", "")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"content": text}

# 3. Python JSON decoder
WRAPPERS = ["<tool_call>", "<tools>", "<function>", "```json", "```"]

def extract_tool_call(content: str) -> dict | None:
    """Find and parse a tool call from text, tolerating various wrappers."""
    if not content:
        return None

    # Strip any known wrapper prefix, then find the first '{'
    text = content
    for w in WRAPPERS:
        if w in text:
            text = text.split(w, 1)[1]
            break

    start = text.find("{")
    if start == -1:
        return None

    try:
        data, _ = json.JSONDecoder().raw_decode(text[start:])
    except json.JSONDecodeError:
        return None

    if not isinstance(data, dict):
        return None
    if "name" in data:
        return data
    if "function" in data and isinstance(data["function"], dict):
        return data["function"]
    return None

# --- Model / agent configuration ---
API_URL = os.environ.get("LLAMA_API_URL", "http://127.0.0.1:18080/v1/chat/completions")
MAX_ITERATIONS = 6     # max model<->tool round-trips allowed within a single turn
MAX_MESSAGES = 20      # trim the history once it grows beyond this many messages
KEEP_RECENT = 10       # when trimming, how many of the most recent messages to keep

# Health endpoint polled at startup to confirm the model server is up before we begin.
HEALTH_URL = os.environ.get("LLAMA_HEALTH_URL", "http://127.0.0.1:18080/health")
SERVICES = [
    ("model server", HEALTH_URL),
    ("MCP filesystem", MCP_URL),
]

def trim_history(messages):
    """Bound the conversation history in place, cutting on turn boundaries.

    Called before each model request. When the history grows past MAX_MESSAGES,
    this keeps roughly the most recent KEEP_RECENT messages plus an optional
    pinned prefix, and mutates `messages` in place so the caller sees the result.

    Two rules make the trim safe:

    1. Cut on a turn boundary. A `tool` message only makes sense alongside the
       `assistant` message that requested it, so we never cut mid-turn. Starting
       from a rough target near the tail, we scan forward to the next `user`
       message (the start of a turn) and cut there. This guarantees we never
       keep a tool result whose originating assistant message was dropped.

    2. Pin only a real system prompt. If messages[0] is a `system` message it is
       durable framing worth keeping forever, so we pin it. Otherwise we pin
       nothing -- in a REPL, messages[0] is just the first thing the user typed
       (e.g. "hi") and does not deserve a permanent slot.

    The recent tail is sliced from the region *after* the pin
    (messages[pinned_count:]), so the pinned prefix and the tail can never
    overlap regardless of how KEEP_RECENT is tuned.

    Note: this is still a message-count heuristic, not a token count. A single
    large tool result can dwarf many small messages, so this bounds list length,
    not true context size -- swap in token counting if that becomes a problem.
    """
    if len(messages) > MAX_MESSAGES:
        if messages[0]["role"] == "system":
            initial_context = messages[:1]
        else:
            initial_context=[]
        pinned_count = len(initial_context)
        safe_index=max(0, len(messages) - KEEP_RECENT)
        while safe_index < len(messages):
            if messages[safe_index].get('role') == 'user':
                break
            safe_index += 1
        if safe_index >= len(messages):
            messages[:] = initial_context + messages[pinned_count:][-KEEP_RECENT:]
        else:
            messages[:] = initial_context + messages[safe_index:]

def wait_for(name, url, attempts=15, delay=2):
    """Poll `url` until it responds (status < 500) or attempts run out.

    Returns True once the service answers, False if it never became ready.
    Used at startup to avoid firing requests at a server that is still booting.
    """
    for n in range(attempts):
        try:
            r = requests.get(url, timeout=2)
            if r.status_code < 500:
                return True
        except Exception:
            pass
        print(f"Waiting for {name}... ({n+1}/{attempts})")
        time.sleep(delay)
    return False

# 5. The Agent Loop
def run_turn(sid, messages, tool_schemas, allowed_names):
    """Run one conversational turn to completion and return the answer text.

    A turn is the model reasoning and calling tools repeatedly until it
    produces a final answer or hits the iteration cap. Each round-trip appends
    the model's reply and any tool output to `messages`, so the history grows
    in place and the caller sees those updates.

    Args:
        sid:           MCP session id from mcp_initialize().
        messages:      Conversation history (mutated in place).
        tool_schemas:  Tool definitions sent to the model each request.
        allowed_names: Set of tool names the model is permitted to call.

    Returns:
        Always a string the caller can print: the model's final answer, an
        error notice, or a truncation notice if the iteration cap is reached.

    Reads module-level config: API_URL, MAX_ITERATIONS, MAX_MESSAGES, KEEP_RECENT.
    """
    last_sig=""
    last_result={}
    for i in range(MAX_ITERATIONS):
        # Keep the history bounded before each request so we never overflow the
        # context window. trim_history drops whole turns from the middle, keeping
        # a pinned system prompt (if any) and the most recent messages.
        trim_history(messages)

        payload = {
            "model": "default-model", # Adjust to your local model name if necessary
            "messages": messages,
            "tools": tool_schemas,
            "temperature": 0.0,
            "max_tokens": 512
        }
    
        try:
            response = requests.post(API_URL, json=payload, timeout=30)
            response.raise_for_status()
            resp_data = response.json()
        except Exception as e:
            # Network/HTTP failure: hand a readable message back to the caller.
            return (f"API Error: {e}")

        assistant_message = resp_data["choices"][0]["message"]
        content = assistant_message.get("content") or ""
        calls = assistant_message.get("tool_calls")

        # Figure out whether the model wants to call a tool. Prefer the structured
        # `tool_calls` field; fall back to parsing a tool call out of free-form text.
        func_name = None
        func_args = {}

        if calls:
            fn = calls[0].get("function", {})
            func_name = fn.get("name")
            func_args = fn.get("arguments", {})
        else:
            tool_call = extract_tool_call(content)
            if tool_call:
                func_name = tool_call.get("name")
                func_args = tool_call.get("arguments", {})

        if func_name:
            # Handle stringified arguments (common in OpenAI payloads)
            if isinstance(func_args, str):
                try:
                    func_args = json.loads(func_args)
                except json.JSONDecodeError:
                    func_args = {}

            print(f"[Iteration {i+1}] LLM requested tool: {func_name} with args: {func_args}")

            # Append assistant message to maintain context history
            messages.append({"role": "assistant", "content": content})
            current_sig = (func_name, json.dumps(func_args, sort_keys=True))
            if current_sig == last_sig and "error" in last_result:
                tool_result = {"error": "This tool call failed, try something else."}
            else:
                # Validate function name against registry
                if func_name in allowed_names:
                    tool_result = mcp_call_tool(sid, func_name, func_args)
                else:
                    tool_result = {"error": f"Tool '{func_name}' not found in registry."}
                    print(f"Warning: {tool_result['error']}")

            print(f"[Iteration {i+1}] Tool result: {json.dumps(tool_result)[:200]}")

            # Feed the tool output back so the model can use it on the next round.
            messages.append({
                "role": "tool",
                "name": func_name,
                "content": json.dumps(tool_result)
            })
            last_sig = current_sig
            last_result = tool_result
        else:
            # No tool call means the model is done: this is the final answer.
            return content

    # Exhausted the iteration cap without a final answer.
    return ("MAX_ITERATIONS hit, stopping loop.")

# --- Startup: wait for dependencies, then open an MCP session ---
# Block until every required service is reachable; bail out if any never comes up.
for name, url in SERVICES:
    if not wait_for(name, url):
        print(f"{name} never became ready. Exiting.")
        sys.exit(1)

# Open the MCP session once at startup and discover the available tools.
sid = mcp_initialize()
TOOL_SCHEMAS = mcp_list_tools(sid)
allowed_names = {t["function"]["name"] for t in TOOL_SCHEMAS}
print(f"Discovered {len(TOOL_SCHEMAS)} tools: {', '.join(sorted(allowed_names))}")

# --- Entry point ---
# Two modes:
#   * Prompt given as a CLI arg  -> run a single turn and exit (container use).
#   * No arg                     -> interactive REPL; `messages` persists across
#                                   turns so the conversation accumulates context.
if len(sys.argv) > 1:
    prompt = sys.argv[1]
    messages = [{"role": "user", "content": prompt}]
    answer = run_turn(sid, messages, TOOL_SCHEMAS, allowed_names)
    print(answer)
else:
    messages = []
    while True:
        try:
            prompt = input("How can I help you today: ")

            # Sentinel words exit the REPL.
            if prompt.lower().strip() in ["quit", "exit"]:
                print("\nExiting your coding agent. Goodbye!")
                break

            # Ignore blank input instead of sending it to the model.
            if prompt.strip() == "":
                print("\nPlease supply your query again: ")
                continue

            messages.append({"role": "user", "content": prompt})
            answer = run_turn(sid, messages, TOOL_SCHEMAS, allowed_names)
            print(answer)

        # Ctrl-D (end of input): leave the REPL.
        except EOFError:
            print("\nEnd of input detected via shortcut. Goodbye!")
            break
        # Ctrl-C: abandon the current turn and return to the prompt, don't exit.
        except KeyboardInterrupt:
            print("\nAction cancelled....")
            continue

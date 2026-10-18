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
# 4. Initialize Execution Loop Setup
prompt = sys.argv[1] if len(sys.argv) > 1 else "What files are in the current directory?"
messages = [{"role": "user", "content": prompt}]
API_URL = os.environ.get("LLAMA_API_URL", "http://127.0.0.1:18080/v1/chat/completions")
MAX_ITERATIONS = 6

print(f"User: {messages[0]['content']}\n" + "-"*40)

# The retry before the loop, looking for 200
HEALTH_URL = os.environ.get("LLAMA_HEALTH_URL", "http://127.0.0.1:18080/health")

SERVICES = [
    ("model server", HEALTH_URL),
    ("MCP filesystem", MCP_URL),
]

def wait_for(name, url, attempts=15, delay=2):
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

for name, url in SERVICES:
    if not wait_for(name, url):
        print(f"{name} never became ready. Exiting.")
        sys.exit(1)

sid = mcp_initialize()
TOOL_SCHEMAS = mcp_list_tools(sid)
allowed_names = {t["function"]["name"] for t in TOOL_SCHEMAS}
print(f"Discovered {len(TOOL_SCHEMAS)} tools: {', '.join(sorted(allowed_names))}")

# 5. The Agent Loop
for i in range(MAX_ITERATIONS):
    payload = {
        "model": "default-model", # Adjust to your local model name if necessary
        "messages": messages,
        "tools": TOOL_SCHEMAS,
        "temperature": 0.0,
        "max_tokens": 512
    }
    
    try:
        response = requests.post(API_URL, json=payload, timeout=30)
        response.raise_for_status()
        resp_data = response.json()
    except Exception as e:
        print(f"API Error: {e}")
        break

    assistant_message = resp_data["choices"][0]["message"]
    content = assistant_message.get("content") or ""
    calls=assistant_message.get("tool_calls")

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

        # Validate function name against registry
        if func_name in allowed_names:
            tool_result = mcp_call_tool(sid, func_name, func_args)
        else:
            tool_result = {"error": f"Tool '{func_name}' not found in registry."}
            print(f"Warning: {tool_result['error']}")

        print(f"[Iteration {i+1}] Tool result: {json.dumps(tool_result)[:200]}")

        # Append tool output to the message history
        messages.append({
            "role": "tool",
            "name": func_name,
            "content": json.dumps(tool_result)
        })
    else:
        # No tool call detected; this is the final answer
        print(f"\nFinal Assistant Answer:\n{content}")
        break
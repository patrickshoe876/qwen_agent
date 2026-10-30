from mcp.server.mcpserver import MCPServer
import os
import difflib

mcp = MCPServer("filesystem")

ALLOWED_ROOT = os.path.realpath(os.environ.get("AGENT_ROOT", os.getcwd()))

def _resolve(path):
    """Resolve a path and verify it stays inside ALLOWED_ROOT."""
    target = os.path.realpath(os.path.join(ALLOWED_ROOT, path))
    if target != ALLOWED_ROOT and not target.startswith(ALLOWED_ROOT + os.sep):
        return None
    return target

@mcp.tool()
def list_directory(path: str = ".") -> dict:
    """List the files and folders in a given directory path."""
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: path outside allowed root"}
    try:
        return {"files": os.listdir(target)}
    except Exception as e:
        return {"error": str(e)}

@mcp.tool()
def read_file(path: str = ".") -> dict:
    """Read a text file under 100KB."""
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: file outside allowed path"}
    THRESHOLD_BINARY = 100 * 1024
    try:
        if os.path.getsize(target) > THRESHOLD_BINARY:
            return {"error": "File too large to read"}
        with open(target, "r", errors="replace") as f:
            return {"content": f.read()}
    except Exception as e:
        return {"error": str(e)}

@mcp.tool()
def write_file(path: str, content: str) -> dict:
    """Write content to a text file. Creates a new file and fails if the file already exists."""
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: file outside allowed path"}
    try:
        with open(target, "x") as f:
            written=f.write(content)
        print(f"Wrote {written} bytes to {target}")
        return {"success": True, "bytes_written": written, "path": target}
    except Exception as e:
        return {"error": str(e)}

@mcp.tool()
def edit_file(path: str, old_string: str, new_string: str) -> dict:
    """Edit a text file that already exists safely using exact string replacement."""
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: file outside allowed path"}
    THRESHOLD_BINARY = 100 * 1024  # 100 KB limit
    try:
        # 1. Size and Existence Check
        if not os.path.exists(target):
            return {"error": f"File not found: {path}"}
        if os.path.getsize(target) > THRESHOLD_BINARY:
            return {"error": "File too large to read"}   
        # 2. Read Existing Content
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            file_content = f.read()
        if old_string == "":
            return {"error": "String to replace is empty."}    
        # 3. Verify Target String Exists
        if old_string not in file_content:
            return {"error": "The string to replace does not exist in the file."}
        str_count = file_content.count(old_string)
        if str_count > 1:
            return {"error": f"The search string appears {str_count} times. Provide a longer, unique string that includes surrounding context."} 
        # 4. Perform the Exact Replacement (Old -> New)
        update = file_content.replace(old_string, new_string, 1)        
        # 5. Write the Changes
        with open(target, "w", encoding="utf-8") as f:
            f.write(update)
        # 6. Calculate True Byte Size Footprint
        bytes_written = len(update.encode("utf-8"))
        return {
            "success": True, 
            "bytes_written": bytes_written, 
            "path": str(target), 
            "edited": True
        }
    except Exception as e:
        return {"error": f"Failed to edit file: {str(e)}"}

@mcp.tool()
def append_file(path: str, content: str) -> dict:
    """This function will append text or content to the end of an existing file."""
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: file outside allowed path"}
    THRESHOLD_BINARY = 100 * 1024  # 100 KB limit
    try:
        # 1. Size and Existence Check
        if not os.path.exists(target):
            return {"error": f"File not found: {path}"}
        if os.path.getsize(target) > THRESHOLD_BINARY:
            return {"error": "File too large to read"}   
        # 2. Append the doc
        with open(target, "a", encoding="utf-8") as f:
            f.write(content)
        bytes_written = len(content.encode("utf-8"))
        return {
            "success": True, 
            "bytes_written": bytes_written, 
            "path": str(target), 
            "appended": True
        }
    except Exception as e:
        return {"error": f"Failed to append file: {str(e)}"}
    
mcp.run(transport="streamable-http", host="0.0.0.0", port=8000)

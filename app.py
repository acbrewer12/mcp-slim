import subprocess, sys
import gradio as gr
import spaces

subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "."], check=True)

from mcp_slim.builtin_tools import run_builtin_tool
from mcp_slim.compressor import DEFAULT_CONFIG
from mcp_slim.server import ResultCompressor

_COMP = ResultCompressor(config=dict(DEFAULT_CONFIG))

@spaces.GPU
def slim_fetch(url: str) -> str:
    """Fetch any HTTP/HTTPS URL and return a token-compressed, secret-redacted version."""
    return run_builtin_tool("slim_fetch", {"url": url}, _COMP)

def slim_extract(url: str, query: str) -> str:
    """Fetch a URL and return only the compressed sections matching your query keywords."""
    return run_builtin_tool("slim_extract", {"url": url, "query": query}, _COMP)

def slim_more(id: str, page: int = 2) -> str:
    """Retrieve the next page of a large spilled mcp-slim response."""
    return run_builtin_tool("slim_more", {"id": id, "page": int(page)}, _COMP)

def slim_stats() -> str:
    """Show current mcp-slim session compression statistics."""
    return run_builtin_tool("slim_stats", {}, _COMP)

with gr.Blocks(title="mcp-slim") as demo:
    gr.Markdown("# mcp-slim Remote MCP Server")
    gr.Interface(fn=slim_fetch, inputs="text", outputs="text")
    gr.Interface(fn=slim_extract, inputs=["text", "text"], outputs="text")
    gr.Interface(fn=slim_more, inputs=["text", "number"], outputs="text")
    gr.Interface(fn=slim_stats, inputs=[], outputs="text")

demo.launch(mcp_server=True)

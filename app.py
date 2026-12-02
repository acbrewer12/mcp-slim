import subprocess, sys, time, urllib.request
import gradio as gr
import spaces
from starlette.responses import StreamingResponse, Response

subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "."], check=True)
subprocess.Popen([
    "npx", "-y", "supergateway",
    "--stdio", "mcp-slim",
    "--outputTransport", "streamableHttp",
    "--port", "8000",
    "--streamableHttpPath", "/mcp",
])
time.sleep(2)

class McpForwardMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/mcp"):
            method = scope["method"]
            query = scope.get("query_string", b"").decode()
            url = "http://127.0.0" + (f"?{query}" if query else "")
            headers = {
                k.decode(): v.decode()
                for k, v in scope.get("headers", [])
                if k.decode().lower() in {"content-type", "accept", "mcp-session-id"}
            }
            body = b""
            while True:
                msg = await receive()
                body += msg.get("body", b"")
                if not msg.get("more_body", False):
                    break
            req = urllib.request.Request(url, data=body or None, headers=headers, method=method)
            try:
                resp = urllib.request.urlopen(req, timeout=60)
                resp_headers = {
                    k: v for k, v in resp.headers.items()
                    if k.lower() in {"content-type", "mcp-session-id"}
                }
                if "text/event-stream" in resp.headers.get("Content-Type", ""):
                    def stream():
                        while chunk := resp.read(1024):
                            yield chunk
                    res = StreamingResponse(stream(), headers=resp_headers, media_type="text/event-stream")
                else:
                    res = Response(content=resp.read(), status_code=resp.status, headers=resp_headers)
            except urllib.error.HTTPError as e:
                res = Response(content=e.read(), status_code=e.code)
            await res(scope, receive, send)
            return
        await self.app(scope, receive, send)

_orig_create_app = gr.routes.App.create_app
def _patched_create_app(*args, **kwargs):
    fastapi_app = _orig_create_app(*args, **kwargs)
    fastapi_app.add_middleware(McpForwardMiddleware)
    return fastapi_app
gr.routes.App.create_app = _patched_create_app

@spaces.GPU
def status(text: str = "ping"):
    return f"mcp-slim active: {text}"

demo = gr.Interface(fn=status, inputs="text", outputs="text", title="mcp-slim")
demo.launch()

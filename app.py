import subprocess, sys, time
import gradio as gr
import spaces
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse, Response
import urllib.request

subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "."], check=True)
subprocess.Popen([
    "npx", "-y", "supergateway",
    "--stdio", "mcp-slim",
    "--port", "8000",
    "--ssePath", "/sse",
    "--messagePath", "/message",
])
time.sleep(2)

@spaces.GPU
def status():
    return "mcp-slim is running"

demo = gr.Interface(fn=status, inputs=[], outputs="text", title="mcp-slim")
app = FastAPI()

@app.get("/sse")
async def sse_proxy(request: Request):
    def stream():
        with urllib.request.urlopen("http://127.0.0") as resp:
            while chunk := resp.read(1024):
                yield chunk
    return StreamingResponse(stream(), media_type="text/event-stream")

@app.post("/message")
async def msg_proxy(request: Request):
    body = await request.body()
    url = f"http://127.0.0?{request.url.query}"
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req) as resp:
        return Response(content=resp.read(), status_code=resp.status)

app = gr.mount_gradio_app(app, demo, path="/")

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=7860)

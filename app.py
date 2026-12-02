import os, subprocess, sys

subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "."], check=True)
os.execvp("npx", [
    "npx", "-y", "supergateway",
    "--stdio", "mcp-slim",
    "--port", "7860",
    "--ssePath", "/sse",
    "--messagePath", "/message",
    "--healthEndpoint", "/",
])

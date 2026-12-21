# Station, MCP server and agent of the demo. The gateway uses the image of the repo root.
FROM python:3.13-slim
RUN pip install --no-cache-dir "mcp>=2.3,<3" "asyncua>=2.0,<4" && useradd --uid 10001 demo
WORKDIR /demo
COPY *.py ./
USER demo

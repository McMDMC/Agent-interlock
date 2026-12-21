# agent-interlock MCP gateway (Streamable HTTP). Core is stdlib-only; [gcp] adds the
# Firestore client for --state firestore://... (shared latches across instances), [opcua]
# the client for live machine signals.
FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[gcp,opcua]" && useradd --uid 10001 --no-create-home interlock \
    && install -d -o interlock /data
COPY policies ./policies
USER interlock
# Cloud Run sets PORT; the gateway then listens on 0.0.0.0:$PORT.
ENTRYPOINT ["interlock", "mcp-http"]
CMD ["--policy", "policies/robot_cell.toml", "--upstream", "http://127.0.0.1:8081/mcp", "--audit", "-"]

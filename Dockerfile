FROM cgr.dev/chainguard/python:latest-dev AS builder

WORKDIR /app
RUN python -m venv /app/venv
ENV PATH="/app/venv/bin:$PATH"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Use -dev so apk and a shell are available
FROM cgr.dev/chainguard/python:latest-dev

# Switch to root to install system packages, then switch back
USER root
RUN apk add --no-cache ffmpeg
USER nonroot

WORKDIR /app
COPY --from=builder /app/venv /app/venv
COPY agent_web.py index.html ./

ENV PATH="/app/venv/bin:$PATH"
EXPOSE 8000

ENTRYPOINT ["python", "agent_web.py"]

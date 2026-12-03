# Optional: the MCP server as a non-root container. The primary deploy is deploy/alpine/ (OpenRC).
#   docker build -f deploy/docker/Dockerfile -t mcp-server-webos .
#   docker run --rm -it --network host -v webos-data:/data mcp-server-webos pair --host <tv ip> --name "Family Room"   # once per TV
#   docker run -d --name webos --network host -v webos-data:/data mcp-server-webos
# The TV client keys (keys.json) and config.json live in the /data volume: without it every pairing is lost
# with the container. Inside the container the server listens on 127.0.0.1 by default; to publish a port
# instead of using --network host, set -e MCP_HTTP_BIND=0.0.0.0 with the Cloudflare Access settings
# (remote.py refuses a non-loopback bind otherwise).
# The container needs TCP 3000 and 3001 to each TV. Wake-on-LAN sends a UDP broadcast and `discover` uses SSDP
# multicast (UDP 1900): both only work with --network host, not on Docker's default bridge.
FROM python:3.12-alpine AS builder
RUN apk add --no-cache build-base linux-headers
WORKDIR /build
COPY . .
RUN pip wheel --no-cache-dir --wheel-dir=/wheels .

FROM python:3.12-alpine
RUN addgroup -S mcp && adduser -S -G mcp -u 10001 mcp \
    && mkdir /data && chown mcp:mcp /data
COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
USER 10001
WORKDIR /home/mcp
# config.json (the TVs) and keys.json (client keys, 0600), written by `pair`.
ENV WEBOS_CONFIG_DIR=/data
VOLUME /data
EXPOSE 8715
# 200 while at least one TV is connected, 503 while none is.
HEALTHCHECK --interval=30s --timeout=3s CMD wget -qO- http://127.0.0.1:8715/healthz || exit 1
ENTRYPOINT ["mcp-server-webos"]
CMD ["serve", "--http"]

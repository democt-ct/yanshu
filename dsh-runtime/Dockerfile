FROM node:24-slim
WORKDIR /app
COPY package.json ./
RUN npm install --no-audit --no-fund --loglevel=error
COPY server.mjs mcp-proxy.mjs ./
COPY profile ./profile
ENV DSH_HOME=/data/dsh PORT=8099 DSH_TELEMETRY_MODE=DISABLED
EXPOSE 8099
CMD ["node", "server.mjs"]

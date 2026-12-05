FROM node:22-slim

WORKDIR /app

# Install production dependencies only
COPY package*.json ./
RUN npm ci --omit=dev && npm cache clean --force

# Copy application source
COPY src ./src

ENV NODE_ENV=production
ENV PORT=8080

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD node -e "fetch('http://localhost:' + (process.env.PORT || 8080) + '/health').then(r => { if (!r.ok) process.exit(1); }).catch(() => process.exit(1))"

# Cap V8 heap to stay safely under Render free-tier 512MB RAM alongside Tesseract WASM
CMD ["node", "--max-old-space-size=384", "src/index.js"]

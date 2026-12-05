# Build from the repository root: the API reads src/conductor/migrations and
# schemas/run_defaults.json at the same relative paths it uses in a checkout.
#   docker compose --profile api up -d --wait

FROM node:22-alpine AS build
WORKDIR /app/api
COPY api/package.json api/package-lock.json ./
RUN npm ci --ignore-scripts
COPY api/tsconfig.json api/tsconfig.build.json ./
COPY api/src ./src
RUN npm run build && npm prune --omit=dev

FROM node:22-alpine
ENV NODE_ENV=production
WORKDIR /app/api
COPY --from=build /app/api/node_modules ./node_modules
COPY --from=build /app/api/dist ./dist
COPY api/package.json ./
COPY src/conductor/migrations /app/src/conductor/migrations
COPY schemas /app/schemas
USER node
EXPOSE 8787
CMD ["node", "dist/server.js"]

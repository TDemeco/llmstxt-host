FROM node:24-slim AS build
WORKDIR /app
RUN npm install -g pnpm@11.13.1
COPY apps/web/package.json apps/web/pnpm-lock.yaml apps/web/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
COPY apps/web .
ARG API_ORIGIN=http://api:8000
ENV API_ORIGIN=$API_ORIGIN
RUN pnpm build

FROM node:24-slim
WORKDIR /app
ENV NODE_ENV=production
# The standalone server binds to HOSTNAME, which Docker sets to the
# container id by default. Force it to 0.0.0.0 so the healthcheck can
# reach the server on localhost.
ENV HOSTNAME=0.0.0.0
# The server side data fetch reads this at runtime to reach the API over the
# internal network. compose overrides it per environment. The build stage arg
# above only feeds the browser rewrite baked into the bundle.
ARG API_ORIGIN=http://api:8000
ENV API_ORIGIN=$API_ORIGIN
COPY --from=build /app/.next/standalone ./
COPY --from=build /app/.next/static ./.next/static
EXPOSE 3000
CMD ["node", "server.js"]

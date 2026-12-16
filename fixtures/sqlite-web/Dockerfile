FROM node:26.12.1-trixie-slim@sha256:94816674c62774da0d099a947bf4613b9e1972a2733abd0d0cd80e795f8411d0 AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-bin-links --ignore-scripts --no-audit --no-fund
COPY build.mjs index.html shelf.js cover.svg ./
RUN node build.mjs

FROM node:26.12.1-trixie-slim@sha256:94816674c62774da0d099a947bf4613b9e1972a2733abd0d0cd80e795f8411d0 AS runtime
WORKDIR /app
COPY --from=build /app/dist/index.html /app/dist/cover.svg ./
COPY --from=build /app/dist/assets/shelf.*.js ./shelf.js
COPY app.js web.mjs smoke.mjs ./
ARG TARGETARCH
ENV EXPECTED_ARCH=$TARGETARCH APP_VERSION=1.0.0
USER 1000:1000
CMD ["node", "smoke.mjs"]

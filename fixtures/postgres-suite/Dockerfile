FROM node:26.12.1-trixie-slim@sha256:94816674c62774da0d099a947bf4613b9e1972a2733abd0d0cd80e795f8411d0 AS build
WORKDIR /app
COPY runtime/package.json runtime/package-lock.json ./
RUN npm ci --no-bin-links --ignore-scripts --no-audit --no-fund
RUN node node_modules/@embedded-postgres/linux-*/scripts/hydrate-symlinks.js
RUN cd node_modules/@embedded-postgres/linux-*/native && LD_LIBRARY_PATH="$PWD/lib" ./bin/postgres --version

FROM node:26.12.1-trixie-slim@sha256:94816674c62774da0d099a947bf4613b9e1972a2733abd0d0cd80e795f8411d0 AS runtime
WORKDIR /app
COPY --from=build /app/node_modules ./node_modules
COPY pricing/price.mjs pricing/invoice.mjs ./pricing/
COPY migrations/001_sales.sql ./migrations/
COPY shared.mjs total.mjs stage.mjs integration.mjs runtime/smoke.mjs ./
RUN ln -s /data .nativebuild
ARG TARGETARCH
ENV EXPECTED_ARCH=$TARGETARCH APP_VERSION=1.0.0 DISABLE_SYSTEM_FONTS_LOAD=1
USER 1000:1000
CMD ["node", "smoke.mjs"]

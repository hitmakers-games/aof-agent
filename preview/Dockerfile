FROM node:22-bookworm-slim@sha256:5ec23b7c622b00547753bc6ffd78085dd868a68aeb41c8e0a1418f033e13d96d
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
WORKDIR /opt/preview
COPY package.json package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund \
    && printf 'Acquire::http::Timeout "480";\n' > /etc/apt/apt.conf.d/90-preview-timeout \
    && ./node_modules/.bin/playwright-core install-deps chromium \
    && rm -rf /var/lib/apt/lists/*
RUN PLAYWRIGHT_DOWNLOAD_CONNECTION_TIMEOUT=480000 ./node_modules/.bin/playwright-core install --only-shell chromium
COPY browser.cjs browser.test.cjs ./
USER 1000:1000
RUN node --test browser.test.cjs
ENV HOME=/tmp
ENTRYPOINT ["node","browser.cjs"]

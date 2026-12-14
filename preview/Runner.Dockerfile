FROM aof-qa-deps:offline
COPY runner.py /opt/runner.py
# Vue CLI resolves the module type from the config's nearest package.json.
COPY runner.config.js /cache/front/runner.config.js
ENV LANG=C.UTF-8 LC_ALL=C.UTF-8 BROWSER=none VUE_CLI_SERVICE_CONFIG_PATH=/cache/front/runner.config.js \
    NODE_OPTIONS=--max-old-space-size=1500 UV_THREADPOOL_SIZE=2 npm_config_offline=true \
    MAVEN_OPTS="-Xmx1600m -XX:ActiveProcessorCount=2 -Duser.home=/tmp"
RUN node -e "require('/cache/front/node_modules/is-file-esm').sync(process.env.VUE_CLI_SERVICE_CONFIG_PATH)"
ENTRYPOINT ["python3","-B","/opt/runner.py"]

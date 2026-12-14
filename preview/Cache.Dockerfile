# Build only from the offline dependency cache, never a game working tree.
FROM maven:3.6.3-openjdk-15@sha256:aac64d9d716f5fa3926e6c8f43c680fa8404faae0b8a014c0c9b3d73d2d0f66a AS java
FROM node:18-bookworm@sha256:c6ae79e38498325db67193d391e6ec1d224d96c693a8a4d943498556716d3783
COPY --from=java /usr/java/openjdk-15 /opt/java
COPY --from=java /usr/share/maven /opt/maven
ENV JAVA_HOME=/opt/java PATH=/opt/java/bin:/opt/maven/bin:$PATH HOME=/tmp
COPY repository/ /m2/
COPY front/ /cache/front/
COPY back/pom.xml /cache/back/pom.xml
COPY classpath /cache/classpath
USER 1000
RUN mvn -version && python3 --version && node --version

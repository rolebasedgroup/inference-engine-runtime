# Patio engine-runtime sidecar image.
#
# Build:
#   docker build -t patio-runtime:dev .
# The default entrypoint runs `patio`; pass app arguments after the image name,
# for example:
#   docker run patio-runtime:dev --events-config /etc/patio/events.yaml \
#     --instance-info '{"topo_type":"sglang","data":{"port":"30000"}}'
# The default is the image this project has always built from; override it to
# build from a public or mirrored image:
#   docker build --build-arg BASE_IMAGE=python:3.12-alpine3.21 .
ARG BASE_IMAGE=registry-cn-hangzhou.ack.aliyuncs.com/dev/python:3.12-alpine3.21
FROM ${BASE_IMAGE}

# Read by pip as an environment variable. Unset means pip's own index; pass
# --build-arg PIP_INDEX_URL=<mirror> to build behind a mirror.
ARG PIP_INDEX_URL

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install the patio package only; everything else stays out of the image via
# .dockerignore.
COPY pyproject.toml README.md LICENSE ./
COPY src/ src/
RUN pip install --no-cache-dir .

# Run as the unprivileged patio user.
RUN adduser -D -u 1000 patio
USER patio

EXPOSE 9091

ENTRYPOINT ["patio"]

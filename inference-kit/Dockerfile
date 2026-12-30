# Artifact transport image for the released wheel.
# Payload: /wheel/inference_kit-<version>-py3-none-any.whl and /ik, the same
# wheel already staged as a mountable directory. The consuming runtime image
# build takes /ik with COPY --from and injects
# PYTHONPATH — no pip, no python, nothing to remember on its side. Not a
# runnable image: no shell, no entrypoint, pure bytes.
#
# The wheel carries no bin/ on purpose, so that the install below still
# generates bin/inferencekit normally. pip writes that script's shebang as the
# absolute path of the interpreter that ran the install, which does not exist
# in the engine container — so the install is finished by overwriting it with
# the wheel-root shim:
#   install -m 755 /out/ik/inferencekit-shim /out/ik/bin/inferencekit
# direct_url.json and the byte-compiled files are dropped: they carry the
# builder's wheel path and the builder's interpreter version, neither of which
# belongs in a tree that runs somewhere else.
#
# Multi-arch, fully local:
#   docker buildx build --platform linux/amd64,linux/arm64 -t <ref> --push inference-kit/
# The wheel is py3-none-any — it never depends on the builder's architecture —
# so every platform's build stage produces the same bytes and the FROM-scratch
# payload dedupes into one shared layer in the manifest list. buildx runs the
# build stage once per platform; the non-native one runs under emulation
# (automatic on Docker Desktop and OrbStack). Do NOT pin the stage with
# --platform=$BUILDPLATFORM: that variable only exists under BuildKit — legacy
# builders like the CI dind expand it to an empty string and fail — and an
# `ARG BUILDPLATFORM=<default>` fallback would override BuildKit's automatic
# value and force emulation everywhere.
FROM python:3.12-slim AS build

# Read by pip as an environment variable. Unset means pip's own index; pass
# --build-arg PIP_INDEX_URL=<mirror> to build behind a mirror.
ARG PIP_INDEX_URL

WORKDIR /src
COPY pyproject.toml README.md LICENSE sitecustomize.py ./
COPY inference_kit ./inference_kit
# force-included into the wheel root as inferencekit-shim.
COPY packaging ./packaging

RUN pip wheel --no-cache-dir --no-deps --wheel-dir /out/wheel . \
    && pip install --no-cache-dir --no-deps --no-compile --target /out/ik /out/wheel/*.whl \
    && install -m 755 /out/ik/inferencekit-shim /out/ik/bin/inferencekit \
    && rm /out/ik/inference_kit-*.dist-info/direct_url.json

FROM scratch
LABEL org.opencontainers.image.title="inference-kit" \
      org.opencontainers.image.description="Non-intrusive optimization kit for LLM inference engines"
COPY --from=build /out/wheel/ /wheel/
COPY --from=build /out/ik/ /ik/

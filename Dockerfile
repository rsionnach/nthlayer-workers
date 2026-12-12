# nthlayer-workers container image [opensrm-7qwi]. Packaging only: the image runs
# the same `nthlayer-workers serve` as a pip install does.
#
# Build from this repo's root:   docker build -t nthlayer-workers .
# Run, passing serve's flags:    docker run nthlayer-workers --core-url http://core:8000 \
#                                    --prometheus-url http://prometheus:9090
#
# The builder stage turns this checkout into a wheel and nothing else. The
# runtime stage pip-installs that wheel, so nthlayer-common comes from PyPI:
# the ../nthlayer-common path in pyproject.toml's [tool.uv.sources] is
# uv-only, and the wheel's metadata carries just the declared range.
FROM python:3.11-slim AS builder

ENV UV_NO_CACHE=1

RUN pip install --no-cache-dir uv==0.9.21

WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN uv build --wheel

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY --from=builder /build/dist/*.whl /tmp/
RUN pip install /tmp/*.whl && rm /tmp/*.whl

# Non-root, with the same fixed uid/gid as the nthlayer-core image, so one
# Kubernetes securityContext fits both. Workers keep no local state (they
# persist through core's API), so there is no volume, and they listen on no
# port, so nothing is exposed.
RUN groupadd --gid 10001 nthlayer \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin nthlayer

USER nthlayer
WORKDIR /home/nthlayer

# No CMD: where core and Prometheus are, and the module intervals, belong to
# whoever runs the container (docker run args, a Kubernetes `args:` list).
# serve's defaults point at localhost, which inside a container is the
# container itself. API keys and NTHLAYER_LLM_STUB are runtime environment.
ENTRYPOINT ["nthlayer-workers", "serve"]

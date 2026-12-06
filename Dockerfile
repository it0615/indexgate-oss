FROM python:3.11.14-slim-bookworm AS build

WORKDIR /build
COPY pyproject.toml ./
COPY indexgate/ ./indexgate/
RUN python -m pip wheel --no-deps --wheel-dir /wheels . \
    && python -m venv --without-pip /opt/indexgate \
    && python -m pip --python /opt/indexgate/bin/python install --no-index --no-deps /wheels/*.whl

FROM python:3.11.14-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY --from=build /opt/indexgate /opt/indexgate
RUN groupadd --gid 10001 indexgate \
    && useradd --uid 10001 --gid 10001 --no-create-home indexgate \
    && install -d -o indexgate -g indexgate -m 0750 /var/lib/indexgate

USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["/opt/indexgate/bin/python", "-m", "indexgate", "--state", "/var/lib/indexgate"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8080"]

# Test-only adapter, based on the same API image as the non-OAuth local fixture.
ARG BASE_IMAGE=workbench-backend:v2.4-compose
FROM ${BASE_IMAGE}
USER root
RUN pip install --no-cache-dir "PyJWT[crypto]==2.10.1"
USER 10001


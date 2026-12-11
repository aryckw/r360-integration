# R360-DF-M1 headless browser probe (E8 `ui` stage). The Playwright image (browsers and system libraries,
# pinned by digest) plus the matching Playwright Python package, pinned by version and hash.
FROM mcr.microsoft.com/playwright/python:v1.49.1-noble@sha256:42e251ec3238672c931be6c3565ff279690ae072c3e22058128d0412494f6866
COPY requirements.lock /tmp/requirements.lock
RUN python -m pip install --no-cache-dir --break-system-packages --require-hashes -r /tmp/requirements.lock
COPY probe.py /probe/probe.py

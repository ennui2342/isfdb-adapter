# Serves two purposes from one image:
#   default command → adapter.py (long-running HTTP query API)
#   command override → refresh.py (weekly login/scrape/download/import;
#   see docker-compose.yml's `refresh` service or run it via cron/CronJob)
FROM python:3.13-slim

# python:3.12-slim lags Debian security updates (2026-12-03: the libzstd1 fix
# for CVE-2026-124851 was in trixie-security, the base image didn't have it),
# so upgrade what's already installed rather than wait for a new base image.
RUN apt-get update && \
    apt-get upgrade -y && \
    apt-get install -y --no-install-recommends mariadb-client && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# pip goes once it has installed the libraries: nothing here uses it at run time,
# and the libraries bundled inside it (msgpack, setuptools, urllib3) carry CVEs
# that Dependabot can't fix, since they aren't in requirements.txt.
RUN pip install --no-cache-dir -r requirements.txt && \
    pip uninstall -y --root-user-action=ignore pip

COPY adapter.py refresh.py ./

EXPOSE 8080
CMD ["uvicorn", "adapter:app", "--host", "0.0.0.0", "--port", "8080"]

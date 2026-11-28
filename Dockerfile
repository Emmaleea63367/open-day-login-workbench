FROM docker.io/library/python:3.11.14-slim-bookworm@sha256:65a93d69fa75478d554f4ad27c85c1e69fa184956261b4301ebaf6dbb0a3543d

ENV PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --chown=10001:10001 . .
RUN mkdir /data && chown 10001:10001 /data
USER 10001:10001
EXPOSE 8765 8770
CMD ["python3", "peer.py", "--host", "0.0.0.0", "--port", "8765", "--store", "/data/intake.sqlite3"]

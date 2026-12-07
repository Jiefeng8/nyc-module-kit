# Official Python image for Linux amd64. The host uploads the fixed worker per job.
FROM python:3.12.16-slim-bookworm@sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d
USER root
WORKDIR /
RUN useradd --uid 10001 --create-home --shell /bin/sh deadlines
USER deadlines
WORKDIR /home/deadlines
RUN python3 -c 'import os, resource, sys, tempfile; assert sys.version_info[:3] == (3, 12, 16); assert os.geteuid() == 10001; tempfile.TemporaryDirectory(dir="/tmp").cleanup()'

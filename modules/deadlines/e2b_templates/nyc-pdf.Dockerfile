# Official Python image for Linux amd64. The host uploads the fixed renderer per job.
FROM python:3.12.16-slim-bookworm@sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d
USER root
WORKDIR /
# Pin the Debian Bookworm font packages by URL and SHA-256. Keep their license files.
RUN python3 -c 'import socket, sys; from urllib.request import urlretrieve; socket.setdefaulttimeout(30); urlretrieve(*sys.argv[1:3]); urlretrieve(*sys.argv[3:5])' \
      https://deb.debian.org/debian/pool/main/f/fonts-dejavu/fonts-dejavu-core_2.37-6_all.deb /tmp/dejavu.deb \
      https://deb.debian.org/debian/pool/main/f/fonts-noto-cjk/fonts-noto-cjk_20220127+repack1-1_all.deb /tmp/noto-cjk.deb \
    && printf '%s  %s\n' \
      8892669e51aab4dc56682c8e39d8ddb7d70fad83c369344e1e240bf3ca22bb76 /tmp/dejavu.deb \
      4a2515eb6db3978b897fef9709ed0d2b1f4c6c4df4d83d6c4ef65f71f1b1f502 /tmp/noto-cjk.deb | sha256sum -c - \
    && dpkg-deb --extract /tmp/dejavu.deb / \
    && dpkg-deb --extract /tmp/noto-cjk.deb / \
    && rm /tmp/dejavu.deb /tmp/noto-cjk.deb
RUN useradd --uid 10001 --create-home --shell /bin/sh deadlines
USER deadlines
WORKDIR /home/deadlines
RUN test -r /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf \
    && test -r /usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc \
    && python3 -c 'import os, resource, sys, tempfile; assert sys.version_info[:3] == (3, 12, 16); assert os.geteuid() == 10001; tempfile.TemporaryDirectory(dir="/tmp").cleanup()'

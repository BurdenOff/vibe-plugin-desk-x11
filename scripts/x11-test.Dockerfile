# Test image for `bun run test:x11 -- --docker`: the packages the X11 desk
# needs (the same set the CI job installs), without Bun. The script mounts the
# host's Bun binary and the repository read-write.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      xvfb xauth dbus dbus-x11 at-spi2-core tigervnc-standalone-server \
      python3 python3-xlib python3-gi gir1.2-atspi-2.0 gir1.2-gtk-3.0 \
      fonts-dejavu-core ca-certificates \
 && rm -rf /var/lib/apt/lists/*

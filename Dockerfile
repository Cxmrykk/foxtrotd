FROM debian:bookworm-slim

ARG KASMVNC_VERSION=1.3.4
ARG TARGETARCH=amd64

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/foxtrotd/manager \
    LANG=C.UTF-8

# LibreWolf comes from its own apt repository, enabled through extrepo.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates extrepo gnupg \
 && extrepo enable librewolf \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      librewolf \
      xvfb openbox xdotool \
      dbus python3 python3-aiohttp tini zip \
      fonts-liberation fonts-dejavu-core fonts-noto-core fonts-noto-color-emoji \
 && rm -rf /var/lib/apt/lists/*

# KasmVNC replaces TigerVNC: an X server with a built-in web client.
ADD https://github.com/kasmtech/KasmVNC/releases/download/v${KASMVNC_VERSION}/kasmvncserver_bookworm_${KASMVNC_VERSION}_${TARGETARCH}.deb /tmp/kasmvncserver.deb
RUN apt-get update \
 && apt-get install -y --no-install-recommends /tmp/kasmvncserver.deb \
 && rm -f /tmp/kasmvncserver.deb \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --system --create-home --home-dir /home/foxtrotd --shell /usr/sbin/nologin foxtrotd

COPY addon /opt/foxtrotd/addon
RUN cd /opt/foxtrotd/addon && zip -q -r -X /opt/foxtrotd/agent.xpi . && chmod 0644 /opt/foxtrotd/agent.xpi

COPY native-host/foxtrotd_host.py /opt/foxtrotd/native-host/foxtrotd_host.py
COPY manager /opt/foxtrotd/manager
COPY docker/openbox-rc.xml /opt/foxtrotd/openbox-rc.xml
COPY docker/entrypoint.sh /opt/foxtrotd/entrypoint.sh
RUN chmod 0755 /opt/foxtrotd/native-host/foxtrotd_host.py /opt/foxtrotd/entrypoint.sh

VOLUME /data
EXPOSE 8787

ENTRYPOINT ["/usr/bin/tini", "--", "/opt/foxtrotd/entrypoint.sh"]

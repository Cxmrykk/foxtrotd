FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/browserd/manager \
    LANG=C.UTF-8

# LibreWolf comes from its own apt repository, enabled through extrepo.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates extrepo gnupg \
 && extrepo enable librewolf \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      librewolf \
      xvfb tigervnc-standalone-server tigervnc-tools openbox xdotool \
      dbus python3 python3-aiohttp tini zip \
      fonts-liberation fonts-dejavu-core fonts-noto-core fonts-noto-color-emoji \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --system --create-home --home-dir /home/browserd --shell /usr/sbin/nologin browserd

COPY addon /opt/browserd/addon
RUN cd /opt/browserd/addon && zip -q -r -X /opt/browserd/agent.xpi . && chmod 0644 /opt/browserd/agent.xpi

COPY native-host/browserd_host.py /opt/browserd/native-host/browserd_host.py
COPY manager /opt/browserd/manager
COPY docker/openbox-rc.xml /opt/browserd/openbox-rc.xml
COPY docker/entrypoint.sh /opt/browserd/entrypoint.sh
RUN chmod 0755 /opt/browserd/native-host/browserd_host.py /opt/browserd/entrypoint.sh

VOLUME /data
EXPOSE 8787

ENTRYPOINT ["/usr/bin/tini", "--", "/opt/browserd/entrypoint.sh"]

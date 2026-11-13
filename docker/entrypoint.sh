#!/bin/sh
set -eu

: "${BROWSERD_DATA:=/data}"
: "${BROWSERD_RUN:=/run/browserd}"
: "${ISOLATION:=shared}"
: "${BROWSERD_UID_BASE:=20000}"
: "${BROWSERD_UID_COUNT:=64}"
export BROWSERD_DATA BROWSERD_RUN ISOLATION BROWSERD_UID_BASE BROWSERD_UID_COUNT

if [ "$(id -u)" != "0" ]; then
  if [ "$ISOLATION" = "uid" ]; then
    echo "ISOLATION=uid needs the container to start as root" >&2
    exit 1
  fi
  mkdir -p "$BROWSERD_DATA" "$BROWSERD_RUN"
  exec python3 -m browserd
fi

mkdir -p "$BROWSERD_DATA" "$BROWSERD_RUN" /tmp/.X11-unix
chmod 1777 /tmp/.X11-unix

case "$ISOLATION" in
  uid)
    # Give every pool uid a passwd entry; some libraries insist on one.
    i=0
    while [ "$i" -lt "$BROWSERD_UID_COUNT" ]; do
      uid=$((BROWSERD_UID_BASE + i))
      if ! getent passwd "$uid" >/dev/null; then
        echo "bd$uid:x:$uid:$uid:browserd browser:/nonexistent:/usr/sbin/nologin" >> /etc/passwd
        echo "bd$uid:x:$uid:" >> /etc/group
      fi
      i=$((i + 1))
    done
    chown root:root "$BROWSERD_DATA" "$BROWSERD_RUN"
    chmod 0711 "$BROWSERD_DATA" "$BROWSERD_RUN"
    exec python3 -m browserd
    ;;
  shared)
    chown -R browserd:browserd "$BROWSERD_DATA" "$BROWSERD_RUN"
    exec setpriv --reuid browserd --regid browserd --init-groups python3 -m browserd
    ;;
  *)
    echo "ISOLATION must be 'shared' or 'uid'" >&2
    exit 1
    ;;
esac

#!/bin/sh
set -eu

: "${FOXTROTD_DATA:=/data}"
: "${FOXTROTD_RUN:=/run/foxtrotd}"
: "${ISOLATION:=shared}"
: "${FOXTROTD_UID_BASE:=20000}"
: "${FOXTROTD_UID_COUNT:=64}"
export FOXTROTD_DATA FOXTROTD_RUN ISOLATION FOXTROTD_UID_BASE FOXTROTD_UID_COUNT

if [ "$(id -u)" != "0" ]; then
  if [ "$ISOLATION" = "uid" ]; then
    echo "ISOLATION=uid needs the container to start as root" >&2
    exit 1
  fi
  mkdir -p "$FOXTROTD_DATA" "$FOXTROTD_RUN"
  exec python3 -m foxtrotd
fi

mkdir -p "$FOXTROTD_DATA" "$FOXTROTD_RUN" /tmp/.X11-unix
chmod 1777 /tmp/.X11-unix

case "$ISOLATION" in
  uid)
    # Give every pool uid a passwd entry; some libraries insist on one.
    i=0
    while [ "$i" -lt "$FOXTROTD_UID_COUNT" ]; do
      uid=$((FOXTROTD_UID_BASE + i))
      if ! getent passwd "$uid" >/dev/null; then
        echo "ft$uid:x:$uid:$uid:foxtrotd browser:/nonexistent:/usr/sbin/nologin" >> /etc/passwd
        echo "ft$uid:x:$uid:" >> /etc/group
      fi
      i=$((i + 1))
    done
    chown root:root "$FOXTROTD_DATA" "$FOXTROTD_RUN"
    chmod 0711 "$FOXTROTD_DATA" "$FOXTROTD_RUN"
    exec python3 -m foxtrotd
    ;;
  shared)
    chown -R foxtrotd:foxtrotd "$FOXTROTD_DATA" "$FOXTROTD_RUN"
    exec setpriv --reuid foxtrotd --regid foxtrotd --init-groups python3 -m foxtrotd
    ;;
  *)
    echo "ISOLATION must be 'shared' or 'uid'" >&2
    exit 1
    ;;
esac

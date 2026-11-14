from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        out[key] = val
    return out


def _get(env, key: str, default: str) -> str:
    val = env.get(key)
    return default if val is None or val == "" else val


def _flag(env, key: str) -> bool:
    return _get(env, key, "").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    host: str = "0.0.0.0"
    port: int = 8787
    data_dir: Path = Path("/data")
    run_dir: Path = Path("/run/foxtrotd")
    addon_xpi: Path = Path("/opt/foxtrotd/agent.xpi")
    addon_id: str = "agent@foxtrotd"
    native_host: Path = Path("/opt/foxtrotd/native-host/foxtrotd_host.py")
    native_host_name: str = "foxtrotd_host"
    librewolf: str = "librewolf"
    openbox_rc: Path = Path("/opt/foxtrotd/openbox-rc.xml")
    isolation: str = "shared"
    uid_base: int = 20000
    uid_count: int = 64
    admin_token: str = ""
    admin_token_generated: bool = False
    vnc_port_base: int = 5900
    vnc_port_count: int = 64
    vnc_user: str = "foxtrot"
    vnc_host: str = ""
    vnc_tls: bool = False
    vnc_cert: str = ""
    vnc_key: str = ""
    vnc_idle_s: int = 300  # stop a viewer after this long without a connected viewer; 0 never stops it
    x11vnc: str = ""  # path of the x11vnc binary; empty: found on PATH
    novnc_www: str = "/usr/share/novnc"
    max_message: int = 64 * 1024 * 1024
    event_buffer: int = 2000
    default_timeout_ms: int = 30000
    download_ttl_s: int = 3600  # how long finished downloads stay available; 0 keeps them until the browser is removed
    browser_env: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls, env=None, dotenv_path: Path | None = Path(".env")) -> "Config":
        if env is None:
            merged = _load_dotenv(dotenv_path) if dotenv_path else {}
            merged.update(os.environ)
            env = merged
        isolation = _get(env, "ISOLATION", "shared")
        if isolation not in ("shared", "uid"):
            raise SystemExit("ISOLATION must be 'shared' or 'uid'")
        if isolation == "uid" and os.geteuid() != 0:
            raise SystemExit("ISOLATION=uid requires the manager to run as root")
        token = _get(env, "FOXTROTD_ADMIN_TOKEN", "")
        generated = not token
        if generated:
            token = secrets.token_urlsafe(32)
        extra = {}
        for pair in _get(env, "FOXTROTD_BROWSER_ENV", "").split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                extra[k.strip()] = v.strip()
        vnc_user = _get(env, "FOXTROTD_VNC_USER", "foxtrot")
        if not re.match(r"^[A-Za-z0-9_.-]{1,32}$", vnc_user):
            raise SystemExit("FOXTROTD_VNC_USER must match [A-Za-z0-9_.-]{1,32}")
        vnc_tls = _flag(env, "FOXTROTD_VNC_TLS")
        vnc_cert = _get(env, "FOXTROTD_VNC_CERT", "")
        vnc_key = _get(env, "FOXTROTD_VNC_KEY", "")
        if vnc_tls and not (vnc_cert and vnc_key):
            raise SystemExit("FOXTROTD_VNC_TLS needs FOXTROTD_VNC_CERT and FOXTROTD_VNC_KEY")
        try:
            vnc_idle = int(_get(env, "FOXTROTD_VNC_IDLE_S", "300"))
        except ValueError:
            raise SystemExit("FOXTROTD_VNC_IDLE_S must be an integer number of seconds") from None
        if vnc_idle < 0:
            raise SystemExit("FOXTROTD_VNC_IDLE_S must be 0 (never stop) or a positive number of seconds")
        try:
            download_ttl = int(_get(env, "FOXTROTD_DOWNLOAD_TTL_S", "3600"))
        except ValueError:
            raise SystemExit("FOXTROTD_DOWNLOAD_TTL_S must be an integer number of seconds") from None
        if download_ttl < 0:
            raise SystemExit("FOXTROTD_DOWNLOAD_TTL_S must be 0 (never expire) or a positive number of seconds")
        return cls(
            host=_get(env, "FOXTROTD_HOST", "0.0.0.0"),
            port=int(_get(env, "FOXTROTD_PORT", "8787")),
            data_dir=Path(_get(env, "FOXTROTD_DATA", "/data")),
            run_dir=Path(_get(env, "FOXTROTD_RUN", "/run/foxtrotd")),
            addon_xpi=Path(_get(env, "FOXTROTD_ADDON_XPI", "/opt/foxtrotd/agent.xpi")),
            native_host=Path(_get(env, "FOXTROTD_NATIVE_HOST", "/opt/foxtrotd/native-host/foxtrotd_host.py")),
            librewolf=_get(env, "FOXTROTD_LIBREWOLF", "librewolf"),
            openbox_rc=Path(_get(env, "FOXTROTD_OPENBOX_RC", "/opt/foxtrotd/openbox-rc.xml")),
            isolation=isolation,
            uid_base=int(_get(env, "FOXTROTD_UID_BASE", "20000")),
            uid_count=int(_get(env, "FOXTROTD_UID_COUNT", "64")),
            admin_token=token,
            admin_token_generated=generated,
            vnc_port_base=int(_get(env, "FOXTROTD_VNC_PORT_BASE", "5900")),
            vnc_port_count=int(_get(env, "FOXTROTD_VNC_PORT_COUNT", "64")),
            vnc_user=vnc_user,
            vnc_host=_get(env, "FOXTROTD_VNC_HOST", ""),
            vnc_tls=vnc_tls,
            vnc_cert=vnc_cert,
            vnc_key=vnc_key,
            vnc_idle_s=vnc_idle,
            x11vnc=_get(env, "FOXTROTD_X11VNC", ""),
            novnc_www=_get(env, "FOXTROTD_NOVNC_WWW", "/usr/share/novnc"),
            event_buffer=int(_get(env, "FOXTROTD_EVENT_BUFFER", "2000")),
            download_ttl_s=download_ttl,
            browser_env=extra,
        )

from __future__ import annotations

import os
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


@dataclass(frozen=True)
class Config:
    host: str = "0.0.0.0"
    port: int = 8787
    data_dir: Path = Path("/data")
    run_dir: Path = Path("/run/browserd")
    addon_xpi: Path = Path("/opt/browserd/agent.xpi")
    addon_id: str = "agent@browserd"
    native_host: Path = Path("/opt/browserd/native-host/browserd_host.py")
    native_host_name: str = "browserd_host"
    librewolf: str = "librewolf"
    openbox_rc: Path = Path("/opt/browserd/openbox-rc.xml")
    isolation: str = "shared"
    uid_base: int = 20000
    uid_count: int = 64
    admin_token: str = ""
    admin_token_generated: bool = False
    vnc_port_base: int = 5900
    vnc_port_count: int = 64
    max_message: int = 64 * 1024 * 1024
    event_buffer: int = 2000
    default_timeout_ms: int = 30000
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
        token = _get(env, "BROWSERD_ADMIN_TOKEN", "")
        generated = not token
        if generated:
            token = secrets.token_urlsafe(32)
        extra = {}
        for pair in _get(env, "BROWSERD_BROWSER_ENV", "").split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                extra[k.strip()] = v.strip()
        return cls(
            host=_get(env, "BROWSERD_HOST", "0.0.0.0"),
            port=int(_get(env, "BROWSERD_PORT", "8787")),
            data_dir=Path(_get(env, "BROWSERD_DATA", "/data")),
            run_dir=Path(_get(env, "BROWSERD_RUN", "/run/browserd")),
            addon_xpi=Path(_get(env, "BROWSERD_ADDON_XPI", "/opt/browserd/agent.xpi")),
            native_host=Path(_get(env, "BROWSERD_NATIVE_HOST", "/opt/browserd/native-host/browserd_host.py")),
            librewolf=_get(env, "BROWSERD_LIBREWOLF", "librewolf"),
            openbox_rc=Path(_get(env, "BROWSERD_OPENBOX_RC", "/opt/browserd/openbox-rc.xml")),
            isolation=isolation,
            uid_base=int(_get(env, "BROWSERD_UID_BASE", "20000")),
            uid_count=int(_get(env, "BROWSERD_UID_COUNT", "64")),
            admin_token=token,
            admin_token_generated=generated,
            vnc_port_base=int(_get(env, "BROWSERD_VNC_PORT_BASE", "5900")),
            vnc_port_count=int(_get(env, "BROWSERD_VNC_PORT_COUNT", "64")),
            event_buffer=int(_get(env, "BROWSERD_EVENT_BUFFER", "2000")),
            browser_env=extra,
        )

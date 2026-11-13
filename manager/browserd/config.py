from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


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
    def from_env(cls, env=None) -> "Config":
        env = os.environ if env is None else env
        isolation = env.get("ISOLATION", "shared")
        if isolation not in ("shared", "uid"):
            raise SystemExit("ISOLATION must be 'shared' or 'uid'")
        if isolation == "uid" and os.geteuid() != 0:
            raise SystemExit("ISOLATION=uid requires the manager to run as root")
        token = env.get("BROWSERD_ADMIN_TOKEN", "")
        generated = not token
        if generated:
            token = secrets.token_urlsafe(32)
        extra = {}
        for pair in env.get("BROWSERD_BROWSER_ENV", "").split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                extra[k.strip()] = v.strip()
        return cls(
            host=env.get("BROWSERD_HOST", "0.0.0.0"),
            port=int(env.get("BROWSERD_PORT", "8787")),
            data_dir=Path(env.get("BROWSERD_DATA", "/data")),
            run_dir=Path(env.get("BROWSERD_RUN", "/run/browserd")),
            addon_xpi=Path(env.get("BROWSERD_ADDON_XPI", "/opt/browserd/agent.xpi")),
            native_host=Path(env.get("BROWSERD_NATIVE_HOST", "/opt/browserd/native-host/browserd_host.py")),
            librewolf=env.get("BROWSERD_LIBREWOLF", "librewolf"),
            openbox_rc=Path(env.get("BROWSERD_OPENBOX_RC", "/opt/browserd/openbox-rc.xml")),
            isolation=isolation,
            uid_base=int(env.get("BROWSERD_UID_BASE", "20000")),
            uid_count=int(env.get("BROWSERD_UID_COUNT", "64")),
            admin_token=token,
            admin_token_generated=generated,
            vnc_port_base=int(env.get("BROWSERD_VNC_PORT_BASE", "5900")),
            vnc_port_count=int(env.get("BROWSERD_VNC_PORT_COUNT", "64")),
            event_buffer=int(env.get("BROWSERD_EVENT_BUFFER", "2000")),
            browser_env=extra,
        )

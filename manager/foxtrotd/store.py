from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path

from .errors import Problem

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
BLOB_RE = re.compile(r"^[0-9a-f]{32}$")
VNC_PW_RE = re.compile(r"^[!-~]{6,64}$")  # printable ASCII, no spaces
DEFAULT_QUOTAS = {"maxBrowsers": 10, "maxProfiles": 32, "maxBlobBytes": 1 << 30}


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def check_name(name, what="name"):
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise Problem("bad_request", f"{what} must match {NAME_RE.pattern}")
    return name


def new_vnc_password() -> str:
    return secrets.token_urlsafe(9)  # 12 characters


def check_vnc_password(password):
    if not isinstance(password, str) or not VNC_PW_RE.match(password):
        raise Problem("bad_request", "VNC passwords are 6-64 printable ASCII characters without spaces")
    return password


class Store:
    """Tenants (apps), their persistent profiles and their blobs."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.root = Path(cfg.data_dir)
        self.path = self.root / "apps.json"
        self.apps = {}  # name -> {"name", "tokenHash", "vncPassword", "quotas", "created"}
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "apps").mkdir(exist_ok=True)
        os.chmod(self.root / "apps", 0o711)
        if self.path.exists():
            self.apps = {a["name"]: a for a in json.loads(self.path.read_text())}
            # Apps created before KasmVNC had no VNC password; every app needs one.
            changed = False
            for app in self.apps.values():
                if not app.get("vncPassword"):
                    app["vncPassword"] = new_vnc_password()
                    changed = True
            if changed:
                self._save()

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(list(self.apps.values()), f, indent=1)
        os.replace(tmp, self.path)

    # ---- apps ---------------------------------------------------------------

    def app_dir(self, app: str) -> Path:
        return self.root / "apps" / app

    def public(self, app: dict) -> dict:
        return {"name": app["name"], "quotas": app["quotas"], "created": app["created"]}

    def _quotas(self, quotas):
        out = dict(DEFAULT_QUOTAS)
        if quotas is not None:
            if not isinstance(quotas, dict):
                raise Problem("bad_request", "quotas must be an object")
            for k, v in quotas.items():
                if k not in DEFAULT_QUOTAS or not isinstance(v, int) or isinstance(v, bool) or v < 0:
                    raise Problem("bad_request", f"invalid quota {k}")
                out[k] = v
        return out

    def create_app(self, name, quotas=None) -> str:
        check_name(name, "app name")
        if name in self.apps:
            raise Problem("conflict", "app already exists")
        token = secrets.token_urlsafe(32)
        self.apps[name] = {"name": name, "tokenHash": hash_token(token),
                           "vncPassword": new_vnc_password(),
                           "quotas": self._quotas(quotas), "created": time.time()}
        for sub in ("", "profiles", "blobs", "browsers"):
            d = self.app_dir(name) / sub
            d.mkdir(parents=True, exist_ok=True)
            os.chmod(d, 0o711)
        self._save()
        return token

    def rotate_token(self, name) -> str:
        app = self.apps.get(name)
        if not app:
            raise Problem("not_found", "no such app")
        token = secrets.token_urlsafe(32)
        app["tokenHash"] = hash_token(token)
        self._save()
        return token

    def set_vnc_password(self, name, password=None) -> str:
        """Set the application's VNC password, or generate a new one."""
        app = self.apps.get(name)
        if not app:
            raise Problem("not_found", "no such app")
        app["vncPassword"] = check_vnc_password(password) if password is not None else new_vnc_password()
        self._save()
        return app["vncPassword"]

    def delete_app(self, name):
        if self.apps.pop(name, None) is None:
            raise Problem("not_found", "no such app")
        self._save()
        shutil.rmtree(self.app_dir(name), ignore_errors=True)

    def by_token(self, token: str):
        digest = hash_token(token)
        for app in self.apps.values():
            if secrets.compare_digest(app["tokenHash"], digest):
                return app
        return None

    # ---- profiles -----------------------------------------------------------

    def profile_dir(self, app: str, name: str) -> Path:
        return self.app_dir(app) / "profiles" / check_name(name, "profile name")

    def profiles(self, app: str):
        base = self.app_dir(app) / "profiles"
        return sorted(p.name for p in base.iterdir() if p.is_dir()) if base.exists() else []

    def ensure_profile(self, app: dict, name: str) -> Path:
        d = self.profile_dir(app["name"], name)
        if not d.exists():
            if len(self.profiles(app["name"])) >= app["quotas"]["maxProfiles"]:
                raise Problem("quota_exceeded", "maxProfiles reached")
            d.mkdir(parents=True)
            os.chmod(d, 0o700)
        return d

    def delete_profile(self, app: str, name: str):
        d = self.profile_dir(app, name)
        if not d.exists():
            raise Problem("not_found", "no such profile")
        shutil.rmtree(d, ignore_errors=True)

    # ---- blobs --------------------------------------------------------------

    def _blob_paths(self, app: str, blob_id: str):
        if not isinstance(blob_id, str) or not BLOB_RE.match(blob_id):
            raise Problem("not_found", "no such blob")
        base = self.app_dir(app) / "blobs"
        return base / blob_id, base / f"{blob_id}.json"

    def blob_list(self, app: str):
        base = self.app_dir(app) / "blobs"
        out = []
        if base.exists():
            for meta in sorted(base.glob("*.json")):
                try:
                    out.append(json.loads(meta.read_text()))
                except ValueError:
                    continue
        return out

    def blob_put(self, app: dict, data: bytes, mime=None) -> dict:
        used = sum(b["size"] for b in self.blob_list(app["name"]))
        if used + len(data) > app["quotas"]["maxBlobBytes"]:
            raise Problem("quota_exceeded", "maxBlobBytes reached")
        blob_id = secrets.token_hex(16)
        data_path, meta_path = self._blob_paths(app["name"], blob_id)
        data_path.parent.mkdir(parents=True, exist_ok=True)
        data_path.write_bytes(data)
        meta = {"id": blob_id, "size": len(data), "mime": mime or "application/octet-stream", "created": time.time()}
        meta_path.write_text(json.dumps(meta))
        return meta

    def blob_meta(self, app: str, blob_id: str) -> dict:
        _, meta_path = self._blob_paths(app, blob_id)
        if not meta_path.exists():
            raise Problem("not_found", "no such blob")
        return json.loads(meta_path.read_text())

    def blob_read(self, app: str, blob_id: str) -> bytes:
        data_path, _ = self._blob_paths(app, blob_id)
        if not data_path.exists():
            raise Problem("not_found", f"no such blob: {blob_id}")
        return data_path.read_bytes()

    def blob_delete(self, app: str, blob_id: str):
        data_path, meta_path = self._blob_paths(app, blob_id)
        if not data_path.exists():
            raise Problem("not_found", "no such blob")
        data_path.unlink()
        meta_path.unlink(missing_ok=True)

    def inline_blobs(self, app: str, value):
        """Rewrite every `key: {"blob": id}` into `keyB64: <base64>`."""
        if isinstance(value, list):
            return [self.inline_blobs(app, v) for v in value]
        if not isinstance(value, dict):
            return value
        out = {}
        for k, v in value.items():
            if isinstance(v, dict) and len(v) == 1 and isinstance(v.get("blob"), str):
                out[f"{k}B64"] = base64.b64encode(self.blob_read(app, v["blob"])).decode("ascii")
            else:
                out[k] = self.inline_blobs(app, v)
        return out

    def externalise(self, app: dict, reply: dict):
        """Turn top-level `…B64` reply fields into blobs (request had asBlob)."""
        for k in [k for k in reply if k.endswith("B64") and isinstance(reply[k], str)]:
            meta = self.blob_put(app, base64.b64decode(reply[k]), reply.get("mime"))
            del reply[k]
            reply[k[:-3]] = {"blob": meta["id"]}

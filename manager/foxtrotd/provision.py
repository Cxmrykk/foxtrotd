"""Everything written to disk before a browser starts (section 2)."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import struct
import zipfile
from pathlib import Path

from .errors import Problem

GECKO_ID_RE = re.compile(r"^[A-Za-z0-9._@{}-]{1,128}$")

FORBIDDEN_PREFIXES = ("devtools.debugger.", "remote.", "marionette.")
FORBIDDEN_EXACT = ("devtools.chrome.enabled", "xpinstall.signatures.required", "extensions.autoDisableScopes")

BASELINE_PREFS = {
    # keep cookies and sessions across restarts
    "privacy.sanitize.sanitizeOnShutdown": False,
    "privacy.clearOnShutdown.cookies": False,
    "privacy.clearOnShutdown.sessions": False,
    "privacy.clearOnShutdown.cache": False,
    "privacy.clearOnShutdown.offlineApps": False,
    "privacy.clearOnShutdown.history": False,
    "privacy.clearOnShutdown.downloads": False,
    "privacy.clearOnShutdown.formdata": False,
    "privacy.clearOnShutdown_v2.cookiesAndStorage": False,
    "privacy.clearOnShutdown_v2.cache": False,
    "privacy.clearOnShutdown_v2.historyFormDataAndDownloads": False,
    "privacy.clearOnShutdown_v2.browsingHistoryAndDownloads": False,
    "network.cookie.lifetimePolicy": 0,
    "browser.startup.page": 3,
    "browser.sessionstore.privacy_level": 0,
    "browser.sessionstore.resume_from_crash": True,
    "browser.sessionstore.max_resumed_crashes": -1,
    # suppress prompts and first-run pages
    "browser.shell.checkDefaultBrowser": False,
    "browser.aboutConfig.showWarning": False,
    "browser.tabs.warnOnClose": False,
    "browser.tabs.warnOnCloseOtherTabs": False,
    "browser.warnOnQuit": False,
    "browser.warnOnQuitShortcut": False,
    "browser.aboutwelcome.enabled": False,
    "browser.startup.homepage": "about:blank",
    "browser.startup.homepage_override.mstone": "ignore",
    "startup.homepage_welcome_url": "about:blank",
    "startup.homepage_welcome_url.additional": "",
    "browser.newtabpage.enabled": False,
    "browser.translations.automaticallyPopup": False,
    "signon.rememberSignons": False,
    "dom.disable_beforeunload": True,
    "permissions.default.desktop-notification": 2,
    "permissions.default.geo": 2,
    "datareporting.policy.dataSubmissionPolicyBypassNotification": True,
    "browser.download.useDownloadDir": True,
    "browser.download.folderList": 2,
    "browser.download.always_ask_before_handling_new_types": False,
    "browser.download.alwaysOpenPanel": False,
    "browser.download.manager.addToRecentDocs": False,
    # software rendering
    "gfx.webrender.software": True,
    "layers.acceleration.disabled": True,
    "media.hardware-video-decoding.enabled": False,
    # containers back context.*
    "privacy.userContext.enabled": True,
    "privacy.userContext.ui.enabled": True,
    # add-ons
    "extensions.enabledScopes": 5,
    "extensions.startupScanScopes": 1,
    "extensions.update.enabled": False,
    "extensions.update.autoUpdateDefault": False,
    "extensions.webextensions.restrictedDomains": "",
    "browser.tabs.unloadOnLowMemory": False,
}

# Applied last; neither the baseline nor a client can change these.
ENFORCED_PREFS = {
    "xpinstall.signatures.required": False,
    "extensions.autoDisableScopes": 0,
    "devtools.debugger.remote-enabled": False,
    "devtools.chrome.enabled": False,
    "devtools.debugger.prompt-connection": True,
    "remote.active-protocols": 0,
}


def validate_client_prefs(prefs) -> dict:
    if prefs is None:
        return {}
    if not isinstance(prefs, dict):
        raise Problem("bad_request", "prefs must be an object")
    for name, value in prefs.items():
        if not isinstance(name, str) or not re.match(r"^[A-Za-z0-9_.\-]+$", name):
            raise Problem("bad_request", f"invalid pref name: {name!r}")
        if name in FORBIDDEN_EXACT or name.startswith(FORBIDDEN_PREFIXES):
            raise Problem("forbidden", f"pref {name} cannot be set by clients")
        if not isinstance(value, (bool, int, str)):
            raise Problem("bad_request", f"pref {name} must be a boolean, integer or string")
    return dict(prefs)


def proxy_prefs(proxy) -> dict:
    if not proxy:
        return {}
    kind, host, port = proxy["type"], proxy["host"], proxy["port"]
    out = {"network.proxy.type": 1, "network.proxy.no_proxies_on": ",".join(proxy.get("bypass", []))}
    if kind == "http":
        out.update({"network.proxy.http": host, "network.proxy.http_port": port,
                    "network.proxy.ssl": host, "network.proxy.ssl_port": port})
    else:
        out.update({"network.proxy.socks": host, "network.proxy.socks_port": port,
                    "network.proxy.socks_version": 4 if kind == "socks4" else 5,
                    "network.proxy.socks_remote_dns": True})
    return out


def build_prefs(spec: dict, downloads_dir: Path) -> dict:
    prefs = dict(BASELINE_PREFS)
    prefs["browser.download.dir"] = str(downloads_dir)
    prefs.update(proxy_prefs(spec.get("proxy")))
    if spec.get("resistFingerprinting") is not None:
        prefs["privacy.resistFingerprinting"] = bool(spec["resistFingerprinting"])
    prefs.update(spec.get("prefs") or {})
    prefs.update(ENFORCED_PREFS)
    return prefs


def format_pref(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(str(value))


def write_prefs(profile: Path, home: Path, prefs: dict):
    """user.js for the profile, and the overrides .cfg that beats LibreWolf's defaults."""
    lines = [f"user_pref({json.dumps(k)}, {format_pref(v)});" for k, v in sorted(prefs.items())]
    (profile / "user.js").write_text("// written by foxtrotd on every start\n" + "\n".join(lines) + "\n")
    cfg_dir = home / ".librewolf"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    lines = [f"pref({json.dumps(k)}, {format_pref(v)});" for k, v in sorted(prefs.items())]
    (cfg_dir / "librewolf.overrides.cfg").write_text("// written by foxtrotd on every start\n" + "\n".join(lines) + "\n")


def xpi_gecko_id(path: Path):
    try:
        with zipfile.ZipFile(path) as z:
            manifest = json.loads(z.read("manifest.json"))
    except (KeyError, ValueError, zipfile.BadZipFile, OSError):
        return None
    for key in ("browser_specific_settings", "applications"):
        gid = ((manifest.get(key) or {}).get("gecko") or {}).get("id")
        if isinstance(gid, str) and gid:
            return gid
    return None


def install_xpi(profile: Path, src: Path, gecko_id: str):
    if not GECKO_ID_RE.match(gecko_id):
        raise Problem("bad_request", f"invalid add-on id: {gecko_id!r}")
    ext = profile / "extensions"
    ext.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, ext / f"{gecko_id}.xpi")


def force_rescan(profile: Path):
    (profile / "addonStartup.json.lz4").unlink(missing_ok=True)


def clean_locks(profile: Path):
    # One running browser per profile is enforced by the manager, so any lock is stale.
    for name in ("lock", ".parentlock"):
        try:
            os.unlink(profile / name)
        except OSError:
            pass


def write_native_manifest(home: Path, cfg):
    manifest = {
        "name": cfg.native_host_name,
        "description": "foxtrotd native messaging host",
        "path": str(cfg.native_host),
        "type": "stdio",
        "allowed_extensions": [cfg.addon_id],
    }
    for base in (".librewolf", ".mozilla"):
        d = home / base / "native-messaging-hosts"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{cfg.native_host_name}.json").write_text(json.dumps(manifest, indent=1))


def write_xauthority(path: Path):
    """A single wildcard MIT-MAGIC-COOKIE-1 entry, used by the X server and its clients."""
    def field(b: bytes) -> bytes:
        return struct.pack(">H", len(b)) + b

    data = struct.pack(">H", 0xFFFF) + field(b"") + field(b"") + field(b"MIT-MAGIC-COOKIE-1") + field(secrets.token_bytes(16))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def chown_tree(path: Path, uid: int):
    os.lchown(path, uid, uid)
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                os.lchown(os.path.join(root, name), uid, uid)
            except OSError:
                pass

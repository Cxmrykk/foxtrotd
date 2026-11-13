import base64

import pytest

from foxtrotd import provision
from foxtrotd.config import Config
from foxtrotd.errors import Problem
from foxtrotd.store import Store, check_vnc_password


def make_store(tmp_path):
    return Store(Config(data_dir=tmp_path, run_dir=tmp_path / "run"))


def test_format_pref():
    assert provision.format_pref(True) == "true"
    assert provision.format_pref(False) == "false"
    assert provision.format_pref(3) == "3"
    assert provision.format_pref('a"b') == '"a\\"b"'


@pytest.mark.parametrize("name", [
    "devtools.debugger.remote-enabled",
    "devtools.chrome.enabled",
    "remote.active-protocols",
    "marionette.port",
    "xpinstall.signatures.required",
    "extensions.autoDisableScopes",
])
def test_forbidden_client_prefs(name):
    with pytest.raises(Problem) as e:
        provision.validate_client_prefs({name: True})
    assert e.value.code == "forbidden"


def test_build_prefs_layers(tmp_path):
    spec = {"proxy": {"type": "socks5", "host": "10.0.0.1", "port": 1080},
            "resistFingerprinting": False,
            "prefs": {"browser.startup.homepage": "https://example.org"}}
    prefs = provision.build_prefs(spec, tmp_path)
    assert prefs["browser.startup.homepage"] == "https://example.org"  # client beats baseline
    assert prefs["network.proxy.socks_port"] == 1080
    assert prefs["privacy.resistFingerprinting"] is False
    assert prefs["xpinstall.signatures.required"] is False  # enforced
    assert prefs["devtools.debugger.remote-enabled"] is False


def test_write_prefs(tmp_path):
    profile, home = tmp_path / "p", tmp_path / "h"
    profile.mkdir()
    home.mkdir()
    provision.write_prefs(profile, home, {"a.b": 1, "c.d": "x"})
    assert 'user_pref("a.b", 1);' in (profile / "user.js").read_text()
    assert 'pref("c.d", "x");' in (home / ".librewolf" / "librewolf.overrides.cfg").read_text()


def test_xauthority(tmp_path):
    path = tmp_path / "Xauthority"
    provision.write_xauthority(path)
    data = path.read_bytes()
    assert len(data) == 44
    assert data[:2] == b"\xff\xff"
    assert b"MIT-MAGIC-COOKIE-1" in data


def test_app_tokens(tmp_path):
    store = make_store(tmp_path)
    token = store.create_app("demo", {"maxBrowsers": 2})
    assert store.by_token(token)["name"] == "demo"
    assert store.by_token("wrong") is None
    assert token not in (tmp_path / "apps.json").read_text()  # stored hashed
    with pytest.raises(Problem):
        store.create_app("demo")
    new = store.rotate_token("demo")
    assert store.by_token(token) is None
    assert store.by_token(new)["quotas"]["maxBrowsers"] == 2


def test_app_vnc_password(tmp_path):
    store = make_store(tmp_path)
    store.create_app("demo")
    app = store.apps["demo"]
    check_vnc_password(app["vncPassword"])  # generated passwords satisfy the rules
    assert "vncPassword" not in store.public(app)
    assert store.set_vnc_password("demo", "hunter22") == "hunter22"
    assert make_store(tmp_path).apps["demo"]["vncPassword"] == "hunter22"  # persisted
    regenerated = store.set_vnc_password("demo")
    assert regenerated != "hunter22"
    with pytest.raises(Problem) as e:
        store.set_vnc_password("nope")
    assert e.value.code == "not_found"


def test_vnc_password_backfilled(tmp_path):
    store = make_store(tmp_path)
    store.create_app("old")
    del store.apps["old"]["vncPassword"]
    store._save()
    assert make_store(tmp_path).apps["old"]["vncPassword"]


@pytest.mark.parametrize("bad", ["short", "has space", "", None, 12345678, "x" * 65, "tab\tchar1"])
def test_vnc_password_rules(bad):
    with pytest.raises(Problem) as e:
        check_vnc_password(bad)
    assert e.value.code == "bad_request"


def test_blobs_inline_and_externalise(tmp_path):
    store = make_store(tmp_path)
    store.create_app("demo")
    app = store.apps["demo"]
    meta = store.blob_put(app, b"hello", "text/plain")

    env = {"type": "page.upload", "files": [{"name": "a.txt", "data": {"blob": meta["id"]}}]}
    out = store.inline_blobs("demo", env)
    assert out["files"][0]["dataB64"] == base64.b64encode(b"hello").decode()
    assert "data" not in out["files"][0]
    assert "data" in env["files"][0]  # the input is not modified

    reply = {"type": "tab.screenshot.result", "mime": "image/png", "dataB64": base64.b64encode(b"png").decode()}
    store.externalise(app, reply)
    assert "dataB64" not in reply
    assert store.blob_read("demo", reply["data"]["blob"]) == b"png"

    with pytest.raises(Problem) as e:
        store.inline_blobs("demo", {"data": {"blob": "0" * 32}})
    assert e.value.code == "not_found"


def test_blob_quota(tmp_path):
    store = make_store(tmp_path)
    store.create_app("demo", {"maxBlobBytes": 4})
    with pytest.raises(Problem) as e:
        store.blob_put(store.apps["demo"], b"12345")
    assert e.value.code == "quota_exceeded"

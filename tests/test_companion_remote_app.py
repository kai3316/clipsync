"""Remote-access configuration and the QR fragment, without a live companion.

The tunnel itself is covered in ``test_companion_tunnel.py``; these tests hold
the small application-level surface around it: the remote QR must carry the
token and brokers only in the fragment, and rotating the remote token must not
touch the LAN token.
"""

import json
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, quote

import pytest

from internal.application import bootstrap
from internal.application.bootstrap import SidecarApplication
from internal.application.errors import ApplicationError
from internal.application.events import EventJournal
from internal.config.config import Config


def application():
    app = SidecarApplication.__new__(SidecarApplication)
    app.config = Config()
    app.config.companion_remote_page_url = "https://example.pages.dev/"
    app.config.companion_remote_token = "remote-token-123"
    app.config.companion_remote_enabled = True
    app.events = EventJournal()
    app.identity = SimpleNamespace(encryption=None)
    # Remote access can only be enabled behind a running companion; the tests
    # that exercise the stopped state clear this field explicitly.
    app.companion = _running_companion()
    app.companion_tunnel = None
    app._tunnel_signature = None
    app._tunnel_unsubscribe = None
    app.runtime = None
    app._repository = None
    app._companion_port = lambda: None
    app._sync_companion_tunnel = lambda: None
    return app


def _wire_brokers(app):
    """The credentialed broker list the tunnel and the QR fragment use."""
    return list(app._companion_tunnel_brokers())


def test_the_remote_qr_keeps_the_token_and_brokers_in_the_fragment():
    app = application()
    result = app.companion_remote_qr()
    assert result["ok"] is True
    url = result["url"]
    base, fragment = url.split("#", 1)
    assert base == "https://example.pages.dev/"
    assert result["qr"].startswith("data:image/png;base64,")
    fields = parse_qs(fragment)
    assert fields["v"] == ["1"]
    assert fields["t"] == ["remote-token-123"]
    # `b` is the *wire* list the tunnel dials: the private host carries the
    # relay credentials (the phone decodes userinfo), the public ones do not.
    assert json.loads(fields["b"][0]) == _wire_brokers(app)
    # The token must not appear before the fragment: a static host logs paths
    # and query strings, and this one must never see the secret.
    assert "remote-token-123" not in base
    # Nor may any credential appear before the fragment (or anywhere in the
    # status result): only the fragment the phone reads carries them.
    assert quote(app.config.relay_password, safe="") not in base
    assert app.config.relay_password not in base
    assert app.config.relay_password not in json.dumps(app.companion_remote_status())
    assert "@" not in base


def test_the_remote_qr_explains_the_normal_reasons_it_cannot_be_drawn():
    app = application()
    app.config.companion_remote_enabled = False
    assert app.companion_remote_qr()["error"] == "REMOTE_DISABLED"

    app.config.companion_remote_enabled = True
    app.config.companion_remote_page_url = ""
    assert app.companion_remote_qr()["error"] == "REMOTE_PAGE_NOT_SET"

    app.config.companion_remote_page_url = "https://example.pages.dev/"
    app.config.companion_remote_token = ""
    app.config.web_token = ""
    assert app.companion_remote_qr()["error"] == "REMOTE_TOKEN_MISSING"


def test_rotating_the_remote_token_does_not_move_the_lan_token(monkeypatch):
    app = application()
    calls = []
    monkeypatch.setattr(bootstrap, "save", lambda cfg, encryption: calls.append(cfg))
    app.identity = SimpleNamespace(encryption=object())
    original_lan = app.config.web_token = "lan-token"

    status = app.configure_companion_remote(rotate_token=True)

    assert status["enabled"] is True
    assert app.config.web_token == original_lan
    assert app.config.companion_remote_token
    assert app.config.companion_remote_token != "remote-token-123"
    assert calls == [app.config]


def test_saving_the_page_url_belongs_to_remote_configuration(monkeypatch):
    app = application()
    monkeypatch.setattr(bootstrap, "save", lambda cfg, encryption: None)
    status = app.configure_companion_remote(page_url="https://other.pages.dev/")
    assert status["page_url"] == "https://other.pages.dev/"
    assert app.config.companion_remote_page_url == "https://other.pages.dev/"

    with pytest.raises(ApplicationError):
        app.configure_companion_remote(page_url="javascript:alert(1)")


def test_clearing_the_remote_token_does_not_fall_back_to_the_lan_token():
    app = application()
    app.config.companion_remote_token = ""
    app.config.web_token = "lan-token"
    app._sync_companion_tunnel = lambda: None
    # The LAN token is not a substitute: a remote QR must never carry it.
    assert app.companion_remote_status()["token_set"] is False


def test_enabling_remote_access_mints_a_separate_token(monkeypatch):
    app = application()
    monkeypatch.setattr(bootstrap, "save", lambda cfg, encryption: None)
    app.config.companion_remote_token = ""
    app.config.web_token = "lan-token"
    status = app.configure_companion_remote(enabled=True)
    assert status["token_set"] is True
    assert app.config.companion_remote_token
    assert app.config.companion_remote_token != "lan-token"


def test_remote_mode_is_readonly_by_default_and_validated():
    app = application()
    assert app.companion_remote_status()["mode"] == "readonly"
    app.config.companion_remote_mode = "full"
    assert app.companion_remote_status()["mode"] == "full"
    app._sync_companion_tunnel = lambda: None
    with pytest.raises(ApplicationError):
        app.configure_companion_remote(mode="everything")


def test_remote_status_is_disabled_by_default():
    app = application()
    app.config.companion_remote_enabled = False
    status = app.companion_remote_status()
    assert status["enabled"] is False
    assert status["connected"] is False
    assert status["token_set"] is True
    assert status["error"] == ""


def test_the_relay_list_is_editable_and_defaults_are_offered_alongside_it(monkeypatch):
    """The window offers "restore defaults", so it needs the default list from
    the same place the tunnel would fall back to -- a second copy in the
    frontend is a list that drifts."""
    from internal.config.config import DEFAULT_COMPANION_REMOTE_BROKERS

    app = application()
    monkeypatch.setattr(bootstrap, "save", lambda cfg, encryption: None)

    status = app.companion_remote_status()
    assert status["brokers"] == list(DEFAULT_COMPANION_REMOTE_BROKERS)
    assert status["default_brokers"] == list(DEFAULT_COMPANION_REMOTE_BROKERS)

    custom = ["wss://relay.example.com:8084/mqtt", "wss://backup.example.com:8084/mqtt"]
    status = app.configure_companion_remote(brokers=custom)
    assert status["brokers"] == custom
    assert app.config.companion_remote_brokers == custom
    # The defaults are a constant, not "whatever is configured now".
    assert status["default_brokers"] == list(DEFAULT_COMPANION_REMOTE_BROKERS)


def test_an_empty_relay_list_is_refused_rather_than_silently_disabling_remote(monkeypatch):
    """An empty list would leave the tunnel with nothing to dial and no way to
    say why, while the phone still shows a QR code that can never connect."""
    app = application()
    monkeypatch.setattr(bootstrap, "save", lambda cfg, encryption: None)
    before = list(app.config.companion_remote_brokers)
    for empty in ([], [""], ["   "]):
        with pytest.raises(ApplicationError):
            app.configure_companion_remote(brokers=empty)
    assert app.config.companion_remote_brokers == before


def test_the_qr_carries_the_edited_relay_list(monkeypatch):
    """The phone learns its brokers from the QR fragment, so an edited list
    that never reaches the code would be a setting that does nothing."""
    app = application()
    monkeypatch.setattr(bootstrap, "save", lambda cfg, encryption: None)
    custom = ["wss://mine.example.com:8084/mqtt"]
    app.configure_companion_remote(brokers=custom)

    fields = parse_qs(app.companion_remote_qr()["url"].split("#", 1)[1])
    assert json.loads(fields["b"][0]) == custom


def _running_companion():
    """A stand-in with the attributes ``_companion_running`` inspects."""
    listener = SimpleNamespace(server_address=("127.0.0.1", 19991))
    server = SimpleNamespace(
        _httpd=listener,
        _thread=SimpleNamespace(is_alive=lambda: True),
        _get_lan_ip=lambda: "127.0.0.1",
    )
    return SimpleNamespace(server=server, _worker=None, stop=lambda: True)


class _RecordingTunnel:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


def test_the_remote_status_says_whether_the_companion_behind_it_is_running():
    """A tunnel connected to a computer with no companion is not remote access.

    The settings card used to say "relay not connected (retrying)" while the
    real cause was the companion being switched off, so the reader had no way
    to know what to fix.  The status now carries the companion's own state.
    """
    app = application()
    app.companion = None
    assert app.companion_remote_status()["companion_running"] is False
    app.companion = _running_companion()
    assert app.companion_remote_status()["companion_running"] is True


def test_a_stopped_companion_cannot_leave_remote_access_on(monkeypatch):
    """A config written by an older build can hold "remote on" with the service off.

    Nothing can serve remote access there, so startup puts the two back in
    agreement and saves it instead of drawing an enabled switch over a tunnel
    that is not there.
    """
    app = application()
    app.companion = None
    app.runtime = object()
    app.config.web_enabled = False
    app.config.companion_remote_enabled = True
    saved = []
    monkeypatch.setattr(
        bootstrap, "save", lambda cfg, encryption: saved.append(cfg.companion_remote_enabled)
    )

    app._start_companion()

    assert app.config.companion_remote_enabled is False
    assert saved == [False]


def test_stopping_the_companion_keeps_the_remote_tunnel_for_a_useful_answer():
    """The phone should reach the tunnel and be told what is wrong.

    With remote access on, stopping Phone Companion used to stop the tunnel too:
    the phone then sat on "电脑没有响应" with nothing to act on.  The tunnel now
    stays up, answers 503, and the page says "Phone Companion is not running on
    the computer".  Switching remote access off still tears it down.
    """
    app = application()
    app.companion = _running_companion()
    tunnel = _RecordingTunnel()
    app.companion_tunnel = tunnel
    app.config.companion_remote_enabled = True

    assert app._stop_companion() is True
    assert app.companion is None
    assert tunnel.stopped is False

    app.companion = _running_companion()
    app.config.companion_remote_enabled = False
    assert app._stop_companion() is True
    assert tunnel.stopped is True


def test_application_close_releases_the_tunnel_even_when_remote_is_enabled():
    """Manual stops keep the 503 tunnel; process exit must not leave it connected."""
    app = application()
    app.companion = None
    app.updates = SimpleNamespace(stop=lambda: None)
    app._repository = None
    app.history = None
    app.favorites = None
    app._cancel_deferred = lambda: None
    tunnel = _RecordingTunnel()
    app.companion_tunnel = tunnel
    app._tunnel_signature = "active-settings"
    delivered = []
    unsubscribe = app.events.subscribe(lambda name, data: delivered.append((name, data)))
    unsubscribed = []

    def stop_listening():
        unsubscribed.append(True)
        unsubscribe()

    app._tunnel_unsubscribe = stop_listening
    assert app.config.companion_remote_enabled is True

    app._close()

    assert tunnel.stopped is True
    assert unsubscribed == [True]
    assert app.companion_tunnel is None
    assert app._tunnel_unsubscribe is None
    assert app._tunnel_signature is None
    assert app._health == "stopped"
    app.events.publish("after.close", {})
    assert delivered == []


# ══════════════════════════════════════════════════
# Private-relay credentials for the companion tunnel
# ══════════════════════════════════════════════════

_PRIVATE = "mqtts://mqttyyc.top:8883"


def _with_private_and_public_brokers(app):
    app.config.companion_remote_brokers = [
        "wss://mqttyyc.top:8084/mqtt",
        "wss://broker.emqx.io:8084/mqtt",
    ]
    app.config.relay_private_brokers = [_PRIVATE]
    app.config.relay_username = "clipsync_mqtt"
    app.config.relay_password = "Y*CT$#qgn_Ft#p6JG+"
    return app


def test_private_relay_credentials_reach_only_private_companion_brokers():
    """The relay password is injected for private hosts and nobody else.

    A public broker must never be handed the credential just because it is in
    the fallback list, and the configured list must stay clean: the credentialed
    form is runtime state that bootstrap builds for the tunnel and the QR.
    """
    app = _with_private_and_public_brokers(application())
    wire = _wire_brokers(app)

    encoded = quote(app.config.relay_password, safe="")
    assert wire[0] == f"wss://{quote('clipsync_mqtt', safe='')}:{encoded}@mqttyyc.top:8084/mqtt"
    assert wire[1] == "wss://broker.emqx.io:8084/mqtt"
    # Domain match is by host only: the private relay's TLS port differs from
    # the companion's WebSocket port and that is still the same server.
    assert wire[0].split("@", 1)[1] == "mqttyyc.top:8084/mqtt"
    # Nothing was written back into the configuration.
    assert app.config.companion_remote_brokers == [
        "wss://mqttyyc.top:8084/mqtt",
        "wss://broker.emqx.io:8084/mqtt",
    ]
    # The fallback order is unchanged: private first, public after.
    assert wire[1].startswith("wss://broker.emqx.io")


def test_the_private_host_match_is_case_insensitive():
    app = _with_private_and_public_brokers(application())
    app.config.companion_remote_brokers = ["wss://MQTTYYC.TOP:8084/mqtt"]
    app.config.relay_private_brokers = ["MQTTS://MqttYyc.Top:8883"]
    wire = _wire_brokers(app)
    assert wire[0].startswith("wss://clipsync_mqtt:")
    assert wire[0].endswith("@mqttyyc.top:8084/mqtt")


def test_no_credentials_are_injected_when_the_relay_has_none():
    app = application()
    app.config.companion_remote_brokers = [
        "wss://mqttyyc.top:8084/mqtt",
        "wss://broker.emqx.io:8084/mqtt",
    ]
    app.config.relay_username = ""
    app.config.relay_password = ""
    assert _wire_brokers(app) == list(app.config.companion_remote_brokers)


def test_status_and_qr_show_public_clean_brokers_never_credentials():
    app = _with_private_and_public_brokers(application())
    status = app.companion_remote_status()
    assert status["brokers"] == list(app.config.companion_remote_brokers)
    assert "mqttyyc.top:8084/mqtt" in status["brokers"][0]
    secret = app.config.relay_password
    assert secret not in json.dumps(status)
    assert quote(secret, safe="") not in json.dumps(status)

    result = app.companion_remote_qr()
    base, fragment = result["url"].split("#", 1)
    assert secret not in base and quote(secret, safe="") not in base
    # ...but the fragment the phone reads carries it, because that is the only
    # channel the static page host never sees.
    fields = parse_qs(fragment)
    assert secret not in fields["b"][0]  # percent-encoded on the wire
    assert quote(secret, safe="") in fields["b"][0]


class _FakeTunnel:
    """Stands in for CompanionTunnel so the restart logic can be observed."""

    instances: list["_FakeTunnel"] = []

    def __init__(self, token, brokers, port, *, computer_name="", mode="readonly",
                 companion_token=None):
        self.token = token
        self.brokers = list(brokers)
        self.port = port
        self.computer_name = computer_name
        self.mode = mode
        self.companion_token = companion_token
        self.stopped = False
        _FakeTunnel.instances.append(self)

    def start(self):
        return None

    def stop(self):
        self.stopped = True

    def status(self):
        return {"connected": False, "broker": ""}

    def publish_event(self, name, data):
        return None


@pytest.fixture()
def syncing_application(monkeypatch):
    """An application whose real tunnel sync runs against a fake tunnel."""
    from internal.transport import companion_tunnel as tunnel_module

    _FakeTunnel.instances = []
    app = _with_private_and_public_brokers(application())
    app.config.web_token = "lan-token"
    app.config.web_port = 19991
    # Drop the instance-level stub so the class method (the real sync) runs.
    del app._sync_companion_tunnel
    monkeypatch.setattr(tunnel_module, "CompanionTunnel", _FakeTunnel)
    return app


def test_the_tunnel_is_started_with_the_credentialed_list(syncing_application):
    app = syncing_application
    app._sync_companion_tunnel()

    assert len(_FakeTunnel.instances) == 1
    tunnel = _FakeTunnel.instances[0]
    assert tunnel.brokers[0].startswith("wss://clipsync_mqtt:")
    assert quote(app.config.relay_password, safe="") in tunnel.brokers[0]
    assert "broker.emqx.io" in tunnel.brokers[1]
    assert app._tunnel_signature[2] == tuple(tunnel.brokers)

    # An unchanged sync is a no-op, not a restart.
    app._sync_companion_tunnel()
    assert len(_FakeTunnel.instances) == 1

    # The credentialed brokers are part of the restart signature: a new
    # password moves the tunnel.
    app.config.relay_password = "second-password"
    app._sync_companion_tunnel()
    assert len(_FakeTunnel.instances) == 2
    assert _FakeTunnel.instances[0].stopped is True
    assert quote("second-password", safe="") in _FakeTunnel.instances[1].brokers[0]
    assert app._tunnel_signature[2] == tuple(_FakeTunnel.instances[1].brokers)


def test_a_settings_change_to_relay_credentials_restarts_the_tunnel(syncing_application):
    """settings.update saves through _on_settings_change, so it must re-sync."""
    app = syncing_application
    app._sync_companion_tunnel()
    assert len(_FakeTunnel.instances) == 1

    app._on_settings_change({"relay_password": "changed-by-settings"}, {})

    assert len(_FakeTunnel.instances) == 2
    assert _FakeTunnel.instances[0].stopped is True
    assert quote("changed-by-settings", safe="") in _FakeTunnel.instances[1].brokers[0]


def test_rotating_the_web_token_reconnects_the_tunnel_with_the_new_one(
    syncing_application, monkeypatch
):
    """The tunnel proxies every request with the LAN token.

    That token is part of the tunnel's settings signature now, so a rotation
    stops the channel carrying the old token and opens a new one with the
    value the listener will expect.
    """
    app = syncing_application
    saved = []
    monkeypatch.setattr(bootstrap, "save", lambda cfg, encryption: saved.append(cfg))
    app._sync_companion_tunnel()
    assert len(_FakeTunnel.instances) == 1
    old = _FakeTunnel.instances[0]
    assert old.companion_token == "lan-token"

    app._on_companion_settings_change({}, {"regenerate_web_token": True})

    new_token = app.config.web_token
    assert new_token and new_token != "lan-token"
    assert app.config.web_token_disabled is False
    assert app.config.companion_remote_enabled is True
    assert old.stopped is True
    assert len(_FakeTunnel.instances) == 2
    new = _FakeTunnel.instances[1]
    assert new.companion_token == new_token
    assert new.stopped is False
    assert saved and saved[-1] is app.config
    # The existing positional indexes are untouched: [2] is still the
    # credentialed broker list, and the LAN token state is appended.
    assert app._tunnel_signature[2] == tuple(new.brokers)
    assert app._tunnel_signature[6] == new_token
    assert app._tunnel_signature[7] is False

    # Rotating again moves the channel again instead of reusing the old one.
    app._on_companion_settings_change({}, {"regenerate_web_token": True})
    assert len(_FakeTunnel.instances) == 3
    assert new.stopped is True
    assert _FakeTunnel.instances[2].companion_token == app.config.web_token


def test_clearing_the_web_token_stops_the_tunnel_and_switches_remote_off(
    syncing_application, monkeypatch
):
    """A remote switch over a tunnel with no LAN token is a dead channel."""
    app = syncing_application
    saved = []
    monkeypatch.setattr(bootstrap, "save", lambda cfg, encryption: saved.append(cfg))
    app._sync_companion_tunnel()
    tunnel = _FakeTunnel.instances[0]
    delivered = []
    app.events.subscribe(lambda name, data: delivered.append((name, data)))
    assert app.config.companion_remote_enabled is True

    app._on_companion_settings_change({}, {"clear_web_token": ""})

    assert app.config.web_token == ""
    assert app.config.web_token_disabled is True
    assert app.config.companion_remote_enabled is False
    assert tunnel.stopped is True
    assert app.companion_tunnel is None
    assert app._tunnel_signature is None
    assert len(_FakeTunnel.instances) == 1, "no new tunnel may be started"
    assert saved and saved[-1] is app.config
    assert saved[-1].companion_remote_enabled is False
    assert app.companion_remote_status()["enabled"] is False
    assert [name for name, _data in delivered] == ["companion.changed"]


@pytest.mark.parametrize(
    "web_token, web_token_disabled",
    [
        ("", False),  # a missing token
        ("lan-token", True),  # a token the user explicitly cleared
        ("", True),
    ],
)
def test_no_tunnel_starts_without_a_valid_web_token(
    syncing_application, web_token, web_token_disabled
):
    app = syncing_application
    app.config.web_token = web_token
    app.config.web_token_disabled = web_token_disabled

    app._sync_companion_tunnel()

    assert _FakeTunnel.instances == []
    assert app.companion_tunnel is None
    assert app._tunnel_signature is None


@pytest.mark.parametrize("how", ["empty", "disabled"])
def test_a_running_tunnel_stops_when_the_web_token_becomes_invalid(
    syncing_application, how
):
    """Even an unchanged-looking sync must take down a tunnel with no token."""
    app = syncing_application
    app._sync_companion_tunnel()
    assert len(_FakeTunnel.instances) == 1
    tunnel = _FakeTunnel.instances[0]

    if how == "empty":
        app.config.web_token = ""
    else:
        app.config.web_token_disabled = True
    app._sync_companion_tunnel()

    assert tunnel.stopped is True
    assert app.companion_tunnel is None
    assert app._tunnel_signature is None
    assert len(_FakeTunnel.instances) == 1


def test_enabling_remote_access_is_refused_while_the_companion_is_stopped(monkeypatch):
    """A tunnel in front of a stopped companion only ever answers 503.

    Enabling in that state would hand the user a QR code that cannot work, so
    the enable is refused with the actionable code instead.
    """
    monkeypatch.setattr(bootstrap, "save", lambda cfg, encryption: None)
    app = application()
    app.companion = None
    app.config.companion_remote_enabled = False

    with pytest.raises(ApplicationError) as raised:
        app.configure_companion_remote(enabled=True)

    assert raised.value.code == "COMPANION_NOT_RUNNING"
    assert raised.value.retryable is True
    assert app.config.companion_remote_enabled is False


def test_disabling_remote_access_is_still_allowed_while_the_companion_is_stopped(monkeypatch):
    monkeypatch.setattr(bootstrap, "save", lambda cfg, encryption: None)
    app = application()
    app.companion = None
    app.config.companion_remote_enabled = True

    status = app.configure_companion_remote(enabled=False)

    assert status["enabled"] is False
    assert app.config.companion_remote_enabled is False


def test_the_qr_is_refused_while_the_companion_is_stopped():
    app = application()
    app.companion = None
    result = app.companion_remote_qr()
    assert result == {"ok": False, "error": "COMPANION_NOT_RUNNING", "url": None, "qr": None}


def test_the_tunnel_never_reports_or_logs_credentials(caplog):
    """CompanionTunnel logs and publishes the broker URL; it must be clean."""
    import logging

    from internal.transport.companion_tunnel import CompanionTunnel

    caplog.set_level(logging.INFO, logger="internal.transport.companion_tunnel")
    password = "Y*CT$#qgn_Ft#p6JG+"
    wire_url = f"wss://clipsync_mqtt:{quote(password, safe='')}@broker.example:8084/mqtt"
    seen = []

    class _UnreachableClient:
        def __init__(self, broker):
            seen.append((broker.username, broker.password, broker.url))
            self._broker_url = broker.url

        def connect(self, *args, **kwargs):
            raise RuntimeError("unreachable in test")

        def loop_start(self):
            return None

        def loop_stop(self):
            return None

        def disconnect(self):
            return None

    tunnel = CompanionTunnel(
        "tunnel-token-0123456789",
        [wire_url],
        19991,
        client_factory=_UnreachableClient,
    )
    tunnel.start()
    # The connect loop runs on its own thread: wait for the factory call and
    # the failure log before stopping, so neither can be skipped by a fast stop.
    deadline = time.monotonic() + 5.0
    while (
        not seen or "broker.example:8084/mqtt" not in caplog.text
    ) and time.monotonic() < deadline:
        time.sleep(0.01)
    tunnel.stop()

    # Credentials were decoded for the CONNECT and the URL kept for display
    # has no userinfo.
    assert seen and seen[0][0] == "clipsync_mqtt"
    assert seen[0][1] == password
    assert seen[0][2] == "wss://broker.example:8084/mqtt"

    status = tunnel.status()
    assert password not in json.dumps(status)
    assert quote(password, safe="") not in json.dumps(status)
    assert "@" not in status["broker"]
    assert password not in caplog.text
    assert quote(password, safe="") not in caplog.text
    assert "broker.example:8084/mqtt" in caplog.text

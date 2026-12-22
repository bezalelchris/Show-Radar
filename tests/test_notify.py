from datetime import datetime, timedelta, timezone

import pytest

from showradar import cli, notify, service
from showradar.store import Store, apply_sync

from .conftest import make_event


@pytest.fixture
def followed(store):
    """A followed artist's new show, detected just now, plus an on-sale 10 hours away."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    onsale = (now + timedelta(hours=10)).isoformat()
    store.follow("Kansas")
    apply_sync(store, [make_event("Other", id="o", artists=("Other",))], (now - timedelta(days=1)).isoformat())
    apply_sync(store, [
        make_event("Other", id="o", artists=("Other",)),
        make_event("Kansas", id="k", artists=("Kansas",), onsale=onsale),
    ], now.isoformat())
    return store


def test_sends_each_alert_once(followed):
    sent = []
    assert notify.send_pending(followed, [sent.append]) == 2
    assert "New show: Kansas" in sent[0] and "Tickets go on sale" in sent[0]
    assert notify.send_pending(followed, [sent.append]) == 0
    assert len(sent) == 1


def _broken(text):
    raise OSError("down")


def test_failure_is_retried(followed):
    with pytest.raises(notify.NotifyError):
        notify.send_pending(followed, [_broken])
    assert notify.send_pending(followed, [lambda t: None]) == 2


def test_one_working_channel_is_enough(followed):
    sent = []
    assert notify.send_pending(followed, [_broken, sent.append]) == 2
    assert notify.send_pending(followed, [_broken, sent.append]) == 0


def test_old_changes_are_not_sent(followed):
    later = datetime.now(timezone.utc) + timedelta(days=5)
    assert service.pending_alerts(followed, now=later) == []


def test_channels_from_env(monkeypatch):
    for k in ("SHOWRADAR_NTFY_URL", "SHOWRADAR_SMTP_HOST"):
        monkeypatch.delenv(k, raising=False)
    assert notify.channels_from_env() == []
    monkeypatch.setenv("SHOWRADAR_NTFY_URL", "https://ntfy.sh/x")
    monkeypatch.setenv("SHOWRADAR_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SHOWRADAR_SMTP_PORT", "")
    assert len(notify.channels_from_env()) == 2


def test_cli_sync_follows_env_artists_and_notifies(tmp_path, monkeypatch, capsys):
    db, sent = tmp_path / "s.db", []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHOWRADAR_DB", str(db))
    monkeypatch.setenv("SHOWRADAR_FOLLOWS", "Tyler, The Creator; Kansas")
    onsale = (datetime.now(timezone.utc) + timedelta(hours=10)).isoformat()
    events = [make_event("Kansas", artists=("Kansas",), onsale=onsale)]
    monkeypatch.setattr(service, "fetch_music_feed", lambda *a: (events, True))
    monkeypatch.setattr(notify, "channels_from_env", lambda: [sent.append])
    assert cli.main(["sync", "--notify"]) == 0
    out = capsys.readouterr().out
    assert "Tickets go on sale" in out and "Sent 1 alert." in out and len(sent) == 1
    s = Store(db)
    assert [f["display"] for f in s.follows()] == ["Kansas", "Tyler, The Creator"]
    s.close()

import json
import time

import pytest
from pydantic import ValidationError

from overnut import nutconf
from overnut.crypto import SecretKeyError, Vault, check_password, ensure_certificate, hash_password
from overnut.db import Database
from overnut.models import AlertSettings, Ups

KEY = "k" * 40
V3 = {"name": "baie1", "host": "192.0.2.10", "sec_name": "essai", "auth_password": "auth-secret",
      "priv_password": "priv-secret"}


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db", Vault(KEY))
    yield database
    database.close()


def test_secrets_are_encrypted_at_rest(db, tmp_path):
    ups_id = db.save_ups(Ups(**V3))
    db.save_alerts(AlertSettings(webhook_enabled=True, webhook_url="https://hook.example/jeton-secret",
                                 smtp_password="smtp-secret"))
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("t.db*"))
    for secret in (b"auth-secret", b"priv-secret", b"jeton-secret", b"smtp-secret"):
        assert secret not in raw
    assert db.get_ups(ups_id).auth_password == "auth-secret"
    assert db.alerts().webhook_url.endswith("jeton-secret")


def test_wrong_key_is_refused(db, tmp_path):
    with pytest.raises(SecretKeyError):
        Database(tmp_path / "t.db", Vault("x" * 40))


def test_short_key_is_refused():
    with pytest.raises(SecretKeyError):
        Vault("court")


def test_passwords():
    stored = hash_password("mot de passe long")
    assert check_password("mot de passe long", stored)
    assert not check_password("autre", stored)


def test_certificate_is_kept(tmp_path):
    cert, key = ensure_certificate(tmp_path)
    before = cert.read_bytes()
    assert key.stat().st_mode & 0o777 == 0o600
    assert ensure_certificate(tmp_path)[0].read_bytes() == before


def test_delete_ups_removes_history(db):
    ups_id = db.save_ups(Ups(**V3))
    db.add_sample(ups_id, time.time(), "secteur", 100, 1800, 30, 230)
    db.delete_ups(ups_id)
    assert db.all("SELECT * FROM samples") == []


def test_history_keeps_the_worst_value(db):
    ups_id, now = db.save_ups(Ups(**V3)), int(time.time()) // 600 * 600
    db.add_sample(ups_id, now - 600, "secteur", 100, 1800, 30, 230)
    db.add_sample(ups_id, now - 590, "batterie", 60, 900, 45, 0)
    [point] = db.history(ups_id, now - 86400, points=100)[-1:]
    assert (point["charge"], point["runtime_s"], point["load"], point["battery"]) == (60, 900, 45, 1)


def test_purge(db):
    ups_id = db.save_ups(Ups(**V3))
    db.add_sample(ups_id, time.time() - 91 * 86400, "secteur", 100, 1, 1, 1)
    db.add_sample(ups_id, time.time(), "secteur", 100, 1, 1, 1)
    db.purge()
    assert len(db.all("SELECT * FROM samples")) == 1


def test_nut_configuration(tmp_path):
    quoted, off = V3 | {"auth_password": 'a"b\\cdefgh'}, V3 | {"name": "off", "enabled": False}
    nutconf.write(tmp_path, [Ups(**quoted), Ups(**off)])
    text = (tmp_path / "ups.conf").read_text()
    assert '[baie1]\n  driver = "snmp-ups"\n  port = "192.0.2.10"\n  mibs = "ietf"' in text
    assert r'authPassword = "a\"b\\cdefgh"' in text
    assert "[off]" not in text
    assert (tmp_path / "ups.conf").stat().st_mode & 0o777 == 0o600


def test_nut_configuration_without_encryption():
    text = nutconf.ups_section(Ups(**V3 | {"sec_level": "authNoPriv", "port": 1161}))
    assert "privPassword" not in text and 'port = "192.0.2.10:1161"' in text
    text = nutconf.ups_section(Ups(name="a", host="ups.lan", snmp_version="v1", community="public"))
    assert 'community = "public"' in text and "secName" not in text


@pytest.mark.parametrize("change", [
    {"name": "a b"}, {"name": "x]\n[y"}, {"host": "192.0.2.1\n[y]"}, {"host": "a b"}, {"host": ""}, {"port": 0},
    {"mibs": "inconnue"}, {"sec_name": ""}, {"sec_name": "a\nb"}, {"auth_password": "court"},
    {"priv_password": ""}, {"snmp_version": "v1"}, {"auth_protocol": "ROT13"},
])
def test_invalid_ups(change):
    with pytest.raises(ValidationError):
        Ups(**V3 | change)


@pytest.mark.parametrize("change", [
    {"email_enabled": True}, {"webhook_enabled": True, "webhook_url": "ftp://x"}, {"syslog_enabled": True},
    {"email_from": "a@b.c\nBcc: x@y.z"},
])
def test_invalid_alerts(change):
    with pytest.raises(ValidationError):
        AlertSettings(**change)


def test_settings_are_json(db):
    db.save_thresholds(db.thresholds().model_copy(update={"min_charge": 40}))
    assert json.loads(db.one("SELECT value FROM settings WHERE key='thresholds'")["value"])["min_charge"] == 40
    assert db.thresholds().min_charge == 40

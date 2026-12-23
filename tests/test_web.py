import httpx
import pytest

from overnut.settings import Settings
from overnut.web import create_app

PASSWORD = "mot-de-passe-long"
UPS = {"name": "baie1", "label": "Baie <b>1</b>", "host": "192.0.2.10", "port": "161", "mibs": "ietf",
       "snmp_version": "v3", "sec_level": "authPriv", "sec_name": "essai", "auth_protocol": "SHA256",
       "auth_password": "auth-secret", "priv_protocol": "AES", "priv_password": "priv-secret", "enabled": "on"}


@pytest.fixture
async def app(tmp_path, upsd):
    app = create_app(Settings(tmp_path, tmp_path / "nut", "127.0.0.1", upsd.port, "k" * 40, 0, 60))
    async with app.router.lifespan_context(app):
        yield app


def client(app, origin="https://test"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://test", headers={"Origin": origin})


@pytest.fixture
async def admin(app):
    async with client(app) as c:
        form = {"code": app.state.auth.setup_code, "username": "chef", "password": PASSWORD}
        assert (await c.post("/installation", data=form)).headers["location"] == "/connexion"
        assert (await c.post("/connexion", data=form)).headers["location"] == "/"
        yield c


@pytest.fixture
async def reader(app, admin):
    account = {"username": "lecteur", "password": PASSWORD, "role": "lecture"}
    assert (await admin.post("/reglages/comptes", data=account)).status_code == 303
    async with client(app) as c:
        await c.post("/connexion", data=account)
        yield c


async def test_setup_needs_the_code_and_works_once(app):
    async with client(app) as c:
        assert (await c.get("/")).headers["location"] == "/installation"
        form = {"code": "faux", "username": "pirate", "password": PASSWORD}
        assert (await c.post("/installation", data=form)).status_code == 400
        form["code"] = app.state.auth.setup_code
        assert (await c.post("/installation", data=form)).status_code == 303
        assert (await c.post("/installation", data=form)).status_code == 400
        assert (await c.get("/installation")).headers["location"] == "/connexion"


async def test_everything_needs_a_login(app, admin):
    async with client(app) as c:
        assert (await c.get("/api/onduleurs")).status_code == 401
        for path in ("/", "/journal", "/reglages", "/onduleurs/ajouter", "/fragments/tableau"):
            assert (await c.get(path)).headers["location"] == "/connexion"
        assert (await c.post("/onduleurs/ajouter", data=UPS)).headers["location"] == "/connexion"


async def test_login_is_throttled(app, admin):
    async with client(app) as c:
        for _ in range(5):
            assert (await c.post("/connexion", data={"username": "chef", "password": "faux"})).status_code == 401
        answer = await c.post("/connexion", data={"username": "chef", "password": PASSWORD})
        assert answer.status_code == 401 and "Trop d" in answer.text


async def test_other_origins_are_refused(app, admin):
    for origin in ("https://ailleurs", "null"):
        answer = await admin.post("/onduleurs/ajouter", data=UPS, headers={"Origin": origin})
        assert answer.status_code == 403
    assert app.state.db.list_ups() == []


async def test_reader_cannot_change_anything(app, admin, reader):
    await admin.post("/onduleurs/ajouter", data=UPS)
    assert (await reader.get("/")).status_code == 200
    assert (await reader.get("/onduleurs/1")).status_code == 200
    for path in ("/reglages", "/onduleurs/ajouter", "/onduleurs/1/modifier"):
        assert (await reader.get(path)).status_code == 403
    for path in ("/onduleurs/ajouter", "/onduleurs/1/modifier", "/onduleurs/1/supprimer", "/reglages/seuils",
                 "/reglages/alertes", "/reglages/alertes/essai", "/reglages/comptes", "/reglages/comptes/1/supprimer"):
        assert (await reader.post(path, data=UPS)).status_code == 403, path
    assert len(app.state.db.list_ups()) == 1


async def test_ups_lifecycle(app, admin):
    answer = await admin.post("/onduleurs/ajouter", data=UPS)
    assert answer.headers["location"] == "/onduleurs/1"
    conf = app.state.monitor.settings.nut_conf_dir / "ups.conf"
    assert "auth-secret" in conf.read_text()

    form = (await admin.get("/onduleurs/1/modifier")).text
    assert "auth-secret" not in form and "priv-secret" not in form

    change = {"host": "192.0.2.20", "auth_password": "", "priv_password": ""}
    await admin.post("/onduleurs/1/modifier", data=UPS | change)
    ups = app.state.db.get_ups(1)
    assert ups.host == "192.0.2.20" and ups.auth_password == "auth-secret"

    await admin.post("/onduleurs/1/supprimer")
    assert app.state.monitor.live == {} and "baie1" not in conf.read_text()
    assert (await admin.get("/onduleurs/1")).status_code == 404


async def test_labels_are_escaped(admin):
    await admin.post("/onduleurs/ajouter", data=UPS)
    text = (await admin.get("/")).text
    assert "Baie &lt;b&gt;1" in text and "<b>1" not in text


async def test_invalid_and_duplicate_ups(admin):
    assert "adresse IP" in (await admin.post("/onduleurs/ajouter", data=UPS | {"host": "a b"})).text
    await admin.post("/onduleurs/ajouter", data=UPS)
    answer = await admin.post("/onduleurs/ajouter", data=UPS)
    assert answer.status_code == 400 and "déjà utilisé" in answer.text and "auth-secret" not in answer.text


async def test_settings(app, admin):
    seuils = {"max_battery_s": "120", "min_charge": "40", "min_runtime_s": "60", "comm_grace_s": "10"}
    assert (await admin.post("/reglages/seuils", data=seuils)).status_code == 303
    assert app.state.db.thresholds().max_battery_s == 120
    assert (await admin.post("/reglages/seuils", data=seuils | {"min_charge": "400"})).status_code == 400

    alertes = {"webhook_enabled": "on", "webhook_url": "https://hook.example/jeton", "smtp_port": "587",
               "smtp_security": "tls", "syslog_port": "514"}
    assert (await admin.post("/reglages/alertes", data=alertes)).status_code == 303
    assert "jeton" not in (await admin.get("/reglages")).text
    await admin.post("/reglages/alertes", data=alertes | {"webhook_url": ""})
    assert app.state.db.alerts().webhook_url.endswith("jeton")


async def test_history_api(app, admin):
    await admin.post("/onduleurs/ajouter", data=UPS)
    assert (await admin.get("/api/onduleurs/1/historique?periode=1h")).json()["points"] == []
    assert (await admin.get("/api/onduleurs/1/historique?periode=9z")).status_code == 422
    assert (await admin.get("/api/onduleurs/9/historique")).status_code == 404


async def test_accounts(app, admin, reader):
    assert (await admin.post("/reglages/comptes/1/supprimer")).status_code == 400
    await admin.post("/reglages/comptes/2/supprimer")
    assert (await reader.get("/")).status_code == 303
    short = {"username": "x", "password": "court", "role": "lecture"}
    assert (await admin.post("/reglages/comptes", data=short)).status_code == 400


async def test_logout_ends_the_session(admin):
    cookie = admin.cookies.get("__Host-overnut")
    await admin.post("/deconnexion")
    admin.cookies.set("__Host-overnut", cookie, domain="test")
    assert (await admin.get("/")).status_code == 303


async def test_headers_and_health(app, admin):
    answer = await admin.get("/")
    assert "default-src 'self'" in answer.headers["content-security-policy"]
    assert (await admin.get("/healthz")).status_code in (200, 503)

"""Interface web et API JSON."""

import asyncio
import contextlib
import datetime as dt
import logging
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ValidationError

from . import __version__, dashboard, rules_web
from .auth import ROLES, SESSION_S, Auth, AuthError, User
from .crypto import Vault
from .db import Database
from .engine import INFO, minutes
from .infra import web as infra_web
from .models import AUTH_PROTOCOLS, MIBS, PRIV_PROTOCOLS, AlertSettings, ThresholdSettings, Ups
from .monitor import Live, Monitor
from .settings import Settings

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
COOKIE = "__Host-overnut"
PERIODS = {"1h": 3600, "24h": 86400, "7j": 7 * 86400, "30j": 30 * 86400}
HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def errors_of(exc: ValidationError) -> list[str]:
    result = []
    for error in exc.errors():
        field = ".".join(str(p) for p in error["loc"])
        message = error["msg"].removeprefix("Value error, ")
        result.append(f"{field} : {message}" if field else message[:1].upper() + message[1:])
    return result


def pairs(values: tuple[str, ...]) -> list[tuple[str, str]]:
    return [(v, v) for v in values]


def view(live: Live) -> dict:
    """État d'un onduleur pour l'API et les pages."""
    state = live.state
    return {
        "id": live.ups.id,
        "nom": live.ups.name,
        "titre": live.ups.title,
        "etat": live.status,
        "sur_batterie_s": round(state.battery_s) if state.power == "batterie" else None,
        "arret_requis": state.shutdown_due,
        "raison_arret": state.shutdown_reason,
        "batterie_a_remplacer": state.replace_battery,
        "surcharge": state.overload,
        "charge": live.charge,
        "autonomie_s": live.runtime_s,
        "puissance": live.load,
        "tension_entree": live.input_voltage,
        "modele": " ".join(filter(None, (live.variables.get("ups.mfr"), live.variables.get("ups.model")))),
        "erreur": live.error,
    }


def create_app(settings: Settings) -> FastAPI:
    db = Database(settings.data_dir / "overnut.db", Vault(settings.secret_key))
    auth, monitor = Auth(db), Monitor(settings, db)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        monitor.reload()
        monitor.simulator.reload()
        monitor.simulator.close_interrupted()
        if auth.setup_code:
            log.warning("Premier démarrage. Code d'installation : %s", auth.setup_code)
        task = asyncio.create_task(monitor.run())
        yield
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await monitor.simulator.close()
        await monitor.alerter.close()
        db.close()

    app = FastAPI(title="OverNUT", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.auth, app.state.monitor, app.state.db = auth, monitor, db
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["duree"] = lambda s: "–" if s is None else minutes(s)
    templates.env.filters["nombre"] = lambda v, unit: "–" if v is None else f"{v:.0f}\u202f{unit}"
    templates.env.filters["utc"] = lambda ts: dt.datetime.fromtimestamp(ts, dt.UTC).isoformat(timespec="seconds")

    @app.middleware("http")
    async def protect(request: Request, call_next):
        if request.method not in ("GET", "HEAD"):
            # Refuse les formulaires envoyés depuis un autre site.
            origin = request.headers.get("origin")
            if not origin or urlsplit(origin).netloc != request.headers.get("host"):
                return JSONResponse({"detail": "Origine refusée"}, 403)
        response = await call_next(request)
        for name, value in HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    # Accès

    def signed_in(request: Request) -> User:
        user = auth.user_for(request.cookies.get(COOKIE))
        if user is None:
            if request.url.path.startswith("/api/"):
                raise HTTPException(401, "Connexion requise")
            raise HTTPException(303, headers={"Location": "/installation" if auth.needs_setup() else "/connexion"})
        request.state.user = user
        return user

    def admin(user: Annotated[User, Depends(signed_in)]) -> User:
        if not user.is_admin:
            raise HTTPException(403, "Réservé aux administrateurs")
        return user

    Reader, Admin = Annotated[User, Depends(signed_in)], Annotated[User, Depends(admin)]

    def page(request: Request, template: str, status: int = 200, **context):
        context |= {"user": getattr(request.state, "user", None), "version": __version__,
                    "allow_shutdown": settings.allow_shutdown}
        return templates.TemplateResponse(request, template, context, status_code=status)

    def go(url: str) -> RedirectResponse:
        return RedirectResponse(url, 303)

    async def form_of(request: Request) -> dict[str, str]:
        return {k: v for k, v in (await request.form()).items() if isinstance(v, str)}

    def journal(user: User, message: str) -> None:
        db.add_event(user.username, "configuration", INFO, message)

    def find(ups_id: int) -> Ups:
        ups = db.get_ups(ups_id)
        if ups is None:
            raise HTTPException(404, "Onduleur inconnu")
        return ups

    def current() -> list[dict]:
        return [view(live) for live in monitor.live.values()]

    @app.get("/healthz")
    async def health():
        age = None if monitor.last_poll is None else time.monotonic() - monitor.last_poll
        healthy = age is not None and age < 60
        return JSONResponse({"ok": healthy}, 200 if healthy else 503)

    @app.get("/installation")
    async def setup_page(request: Request):
        return page(request, "installation.html") if auth.needs_setup() else go("/connexion")

    @app.post("/installation")
    async def setup(request: Request):
        form = await form_of(request)
        try:
            await auth.setup(form.get("code", ""), form.get("username", ""), form.get("password", ""))
        except AuthError as exc:
            return page(request, "installation.html", 400, error=str(exc), username=form.get("username", ""))
        return go("/connexion")

    @app.get("/connexion")
    async def login_page(request: Request):
        return go("/installation") if auth.needs_setup() else page(request, "connexion.html")

    @app.post("/connexion")
    async def login(request: Request):
        form = await form_of(request)
        address = request.client.host if request.client else ""
        try:
            token = await auth.login(form.get("username", ""), form.get("password", ""), address)
        except AuthError as exc:
            return page(request, "connexion.html", 401, error=str(exc), username=form.get("username", ""))
        response = go("/")
        response.set_cookie(COOKIE, token, max_age=SESSION_S, secure=True, httponly=True, samesite="strict")
        return response

    @app.post("/deconnexion")
    async def logout(request: Request):
        auth.logout(request.cookies.get(COOKIE))
        response = go("/connexion")
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
        return response

    # Supervision

    def overview(request: Request, template: str):
        titles = {ups.id: ups.title for ups in db.list_ups()}
        simulator = monitor.simulator
        infras = [
            dashboard.nodes(c, simulator.plans[i], simulator.inventories[i], monitor.live, titles)
            for i, c in simulator.clusters.items()
        ]
        flows = {i: dashboard.flow(live) for i, live in monitor.live.items()}
        return page(request, template, upses=current(), flows=flows, infras=infras, events=db.events(8))

    @app.get("/")
    async def dashboard_page(request: Request, _: Reader):
        return overview(request, "tableau.html")

    @app.get("/fragments/tableau")
    async def dashboard_fragment(request: Request, _: Reader):
        return overview(request, "_tableau.html")

    @app.get("/journal")
    async def events_page(request: Request, _: Reader, avant: int | None = None):
        return page(request, "journal.html", events=db.events(100, avant))

    @app.get("/onduleurs/{ups_id:int}")
    async def ups_page(request: Request, _: Reader, ups_id: int):
        ups, live = find(ups_id), monitor.live.get(ups_id)
        return page(
            request, "onduleur.html", ups=ups, u=view(live) if live else None, f=dashboard.flow(live) if live else None,
            periods=list(PERIODS), variables=sorted(live.variables.items()) if live else [],
        )

    @app.get("/fragments/onduleurs/{ups_id:int}")
    async def ups_fragment(request: Request, _: Reader, ups_id: int):
        find(ups_id)
        live = monitor.live.get(ups_id)
        return page(request, "_onduleur.html", u=view(live) if live else None,
                    f=dashboard.flow(live) if live else None)

    @app.get("/api/onduleurs")
    async def api_list(_: Reader):
        return current()

    @app.get("/api/onduleurs/{ups_id}/historique")
    async def api_history(_: Reader, ups_id: int, periode: Annotated[str, Query()] = "24h"):
        find(ups_id)
        if periode not in PERIODS:
            raise HTTPException(422, "Période inconnue")
        since = time.time() - PERIODS[periode]
        return {"debut": since, "fin": time.time(), "points": db.history(ups_id, since)}

    @app.get("/api/evenements")
    async def api_events(_: Reader, limite: Annotated[int, Query(ge=1, le=1000)] = 100, avant: int | None = None):
        return db.events(limite, avant)

    # Configuration des onduleurs

    def ups_form(request: Request, values: dict, errors: list[str] | None = None):
        return page(
            request, "onduleur_form.html", 400 if errors else 200, v=values, errors=errors or [], mibs=MIBS,
            auth_protocols=pairs(AUTH_PROTOCOLS), priv_protocols=pairs(PRIV_PROTOCOLS),
        )

    def for_form(ups: Ups) -> dict:
        """Les secrets ne sont jamais renvoyés au navigateur."""
        return ups.model_dump(exclude={"community", "auth_password", "priv_password"})

    async def store_ups(request: Request, user: User, existing: Ups | None):
        form = await form_of(request)
        values = {k: v for k, v in form.items() if k in Ups.model_fields and k != "id"}
        values["enabled"] = "enabled" in form
        values["id"] = existing.id if existing else None
        if existing:
            for field in ("community", "auth_password", "priv_password"):
                values[field] = values.get(field) or getattr(existing, field)
        shown = {k: v for k, v in values.items() if k not in ("community", "auth_password", "priv_password")}
        try:
            ups = Ups(**values)
            ups_id = db.save_ups(ups)
        except ValidationError as exc:
            return ups_form(request, shown, errors_of(exc))
        except sqlite3.IntegrityError:
            return ups_form(request, shown, ["Ce nom est déjà utilisé par un autre onduleur."])
        journal(user, f"{'Modification' if existing else 'Ajout'} de l'onduleur « {ups.title} ».")
        monitor.reload()
        return go(f"/onduleurs/{ups_id}")

    @app.get("/onduleurs/ajouter")
    async def add_page(request: Request, _: Admin):
        return ups_form(request, {"enabled": True, "port": 161})

    @app.post("/onduleurs/ajouter")
    async def add(request: Request, user: Admin):
        return await store_ups(request, user, None)

    @app.get("/onduleurs/{ups_id:int}/modifier")
    async def edit_page(request: Request, _: Admin, ups_id: int):
        return ups_form(request, for_form(find(ups_id)))

    @app.post("/onduleurs/{ups_id:int}/modifier")
    async def edit(request: Request, user: Admin, ups_id: int):
        return await store_ups(request, user, find(ups_id))

    @app.post("/onduleurs/{ups_id:int}/supprimer")
    async def delete(user: Admin, ups_id: int):
        ups = find(ups_id)
        if users := [c.name for c in db.list_clusters() if any(ups_id in h.ups_ids for h in c.hosts)]:
            raise HTTPException(409, f"Cet onduleur alimente des hôtes de : {', '.join(users)}. Retirez-le d'abord.")
        db.delete_ups(ups_id)
        journal(user, f"Suppression de l'onduleur « {ups.title} ».")
        monitor.reload()
        return go("/")

    # Réglages

    def settings_page(request: Request, status: int = 200, **context):
        alerts = context.pop("alerts", None) or db.alerts().model_dump()
        stored = db.alerts()
        secrets_set = {"smtp_password": bool(stored.smtp_password), "webhook_url": bool(stored.webhook_url)}
        alerts = {k: v for k, v in alerts.items() if k not in secrets_set}
        thresholds = context.pop("thresholds", None) or db.thresholds().model_dump()
        return page(request, "reglages.html", status, t=thresholds, a=alerts, secrets_set=secrets_set,
                    users=auth.users(), roles=pairs(ROLES), rules=rules_web.summaries(db), **context)

    async def save_settings(request: Request, model: type[BaseModel], values: dict, name: str, save, message: str):
        try:
            save(model(**values))
        except ValidationError as exc:
            return settings_page(request, 400, errors=errors_of(exc), **{name: values})
        journal(request.state.user, message)
        return go("/reglages")

    @app.get("/reglages")
    async def settings_view(request: Request, _: Admin):
        return settings_page(request)

    @app.post("/reglages/seuils")
    async def save_thresholds(request: Request, _: Admin):
        return await save_settings(request, ThresholdSettings, await form_of(request), "thresholds",
                                   db.save_thresholds, "Seuils modifiés.")

    @app.post("/reglages/alertes")
    async def save_alerts(request: Request, _: Admin):
        form, stored = await form_of(request), db.alerts()
        values = {k: v for k, v in form.items() if k in AlertSettings.model_fields}
        for flag in ("email_enabled", "webhook_enabled", "syslog_enabled"):
            values[flag] = flag in form
        for secret in ("smtp_password", "webhook_url"):
            values[secret] = values.get(secret) or getattr(stored, secret)
        return await save_settings(request, AlertSettings, values, "alerts", db.save_alerts, "Alertes modifiées.")

    @app.post("/reglages/alertes/essai")
    async def test_alerts(request: Request, _: Admin):
        return settings_page(request, results=await monitor.alerter.test())

    @app.post("/reglages/comptes")
    async def add_user(request: Request, user: Admin):
        form = await form_of(request)
        try:
            await auth.create_user(form.get("username", ""), form.get("password", ""), form.get("role", ""))
        except AuthError as exc:
            return settings_page(request, 400, errors=[str(exc)])
        journal(user, f"Compte {form['username'].strip()} créé.")
        return go("/reglages")

    @app.post("/reglages/comptes/{user_id:int}/supprimer")
    async def remove_user(request: Request, user: Admin, user_id: int):
        try:
            auth.delete_user(user_id, user)
        except AuthError as exc:
            return settings_page(request, 400, errors=[str(exc)])
        journal(user, "Compte supprimé.")
        return go("/reglages")

    ctx = SimpleNamespace(
        db=db, monitor=monitor, page=page, go=go, form_of=form_of, journal=journal, errors_of=errors_of,
        Reader=Reader, Admin=Admin,
    )
    infra_web.register(app, ctx)
    rules_web.register(app, ctx)
    return app

"""Pages des règles d'alerte."""

from types import SimpleNamespace

from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError

from .rules import ACTIONS, INFRA_ACTIONS, LEVEL_LABELS, UPS_ACTIONS, AlertRule, host_key


def every(repeat_min: int) -> str:
    if not repeat_min:
        return "Aucun"
    hours, rest = divmod(repeat_min, 60)
    return f"Toutes les {repeat_min} min" if rest else "Toutes les heures" if hours == 1 else f"Toutes les {hours} h"


def summaries(db) -> list[dict]:
    """Règles prêtes à afficher, avec le nom de leurs cibles."""
    upses, clusters = db.list_ups(), db.list_clusters()
    result = []
    for rule in db.alert_rules():
        if rule.everything:
            targets = ["Tout"]
        else:
            targets = [u.title for u in upses if u.id in rule.ups_ids]
            targets += [c.name for c in clusters if c.id in rule.cluster_ids]
            targets += [f"{h.name} ({c.name})" for c in clusters for h in c.hosts
                        if host_key(c.id, h.name) in rule.hosts]
        result.append({
            "id": rule.id, "name": rule.name, "enabled": rule.enabled, "level": LEVEL_LABELS[rule.level],
            "targets": targets, "actions": [ACTIONS[a] for a in rule.actions] or ["Toutes"],
            "repeat": every(rule.repeat_min), "active": rule.enabled and rule.has_target,
        })
    return result


def problems(rule: AlertRule) -> list[str]:
    """Règles valides mais qui n'enverraient jamais rien."""
    if not rule.has_target:
        return ["Choisissez au moins une cible, ou « Tout »."]
    if rule.everything or not rule.actions:
        return []
    chosen = set(rule.actions)
    if not (rule.cluster_ids or rule.hosts) and not chosen & UPS_ACTIONS.keys():
        return ["Ces actions ne concernent que les infrastructures, or seuls des onduleurs sont choisis."]
    if not rule.ups_ids and not chosen & INFRA_ACTIONS.keys():
        return ["Ces actions ne concernent que les onduleurs, or seuls des infrastructures ou des hôtes sont choisis."]
    return []


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    Admin, db = ctx.Admin, ctx.db

    def find(rule_id: int) -> AlertRule:
        rule = next((r for r in db.alert_rules() if r.id == rule_id), None)
        if rule is None:
            raise HTTPException(404, "Règle inconnue")
        return rule

    def rule_form(request: Request, values: dict, old: AlertRule | None, errors=()):
        return ctx.page(
            request, "regle_form.html", 400 if errors else 200, v=values, old=old, errors=list(errors),
            levels=LEVEL_LABELS.items(), ups_actions=UPS_ACTIONS.items(), infra_actions=INFRA_ACTIONS.items(),
            upses=db.list_ups(), clusters=db.list_clusters(), host_key=host_key,
        )

    async def store(request: Request, user, old: AlertRule | None):
        raw = await request.form()
        everything = raw.get("scope") != "choix"

        def chosen(key: str) -> list[str]:
            return [v for v in raw.getlist(key) if isinstance(v, str)]

        values = {
            "name": raw.get("name", ""), "enabled": "enabled" in raw, "level": raw.get("level", ""),
            "everything": everything, "actions": chosen("actions"), "repeat_min": raw.get("repeat_min") or 0,
            "ups_ids": [] if everything else [int(v) for v in chosen("ups_ids") if v.isdigit()],
            "cluster_ids": [] if everything else [int(v) for v in chosen("cluster_ids") if v.isdigit()],
            "hosts": [] if everything else chosen("hosts"),
        }
        rules = db.alert_rules()
        try:
            rule = AlertRule(id=old.id if old else max((r.id for r in rules), default=0) + 1, **values)
        except ValidationError as exc:
            return rule_form(request, values, old, ctx.errors_of(exc))
        if errors := problems(rule):
            return rule_form(request, values, old, errors)
        db.save_alert_rules([rule if r.id == rule.id else r for r in rules] if old else [*rules, rule])
        ctx.journal(user, f"{'Modification' if old else 'Ajout'} de la règle d'alerte « {rule.name} ».")
        return ctx.go("/reglages#regles")

    @app.get("/reglages/regles/ajouter")
    async def add_rule_page(request: Request, _: Admin):
        return rule_form(request, {"enabled": True, "everything": True, "level": "info", "repeat_min": 0}, None)

    @app.post("/reglages/regles/ajouter")
    async def add_rule(request: Request, user: Admin):
        return await store(request, user, None)

    @app.get("/reglages/regles/{rule_id:int}/modifier")
    async def edit_rule_page(request: Request, _: Admin, rule_id: int):
        rule = find(rule_id)
        return rule_form(request, rule.model_dump(), rule)

    @app.post("/reglages/regles/{rule_id:int}/modifier")
    async def edit_rule(request: Request, user: Admin, rule_id: int):
        return await store(request, user, find(rule_id))

    @app.post("/reglages/regles/{rule_id:int}/supprimer")
    async def delete_rule(user: Admin, rule_id: int):
        rule = find(rule_id)
        db.save_alert_rules([r for r in db.alert_rules() if r.id != rule_id])
        ctx.journal(user, f"Suppression de la règle d'alerte « {rule.name} ».")
        return ctx.go("/reglages#regles")

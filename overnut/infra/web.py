"""Pages de configuration et de simulation des infrastructures."""

import sqlite3
from collections.abc import Callable
from types import SimpleNamespace
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError

from ..engine import Thresholds
from .models import DATACORE, KINDS, Cluster, Host, VmGroup
from .planner import Inventory
from .simulation import OWN_LIMITS

SECRETS = ("password", "dc_password")


def lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def came_from_dashboard(request: Request) -> bool:
    """Le bouton « Retour » ramène à la page d'où l'on vient : tableau de bord ou liste."""
    origin = urlsplit(request.headers.get("referer", ""))
    return origin.netloc == request.headers.get("host") and origin.path == "/"


def register(app: FastAPI, ctx: SimpleNamespace) -> None:
    Reader, Admin = ctx.Reader, ctx.Admin
    db, simulator, page, go, form_of = ctx.db, ctx.monitor.simulator, ctx.page, ctx.go, ctx.form_of

    def find(cluster_id: int) -> Cluster:
        cluster = db.get_cluster(cluster_id)
        if cluster is None:
            raise HTTPException(404, "Infrastructure inconnue")
        return cluster

    def url(cluster_id: int) -> str:
        return f"/infrastructures/{cluster_id}"

    def frozen(cluster_id: int | None) -> None:
        if simulator.busy(cluster_id):
            raise HTTPException(409, "Un arrêt réel est en cours : annulez-le ou attendez sa fin.")

    def save(cluster: Cluster, user, message: str, *, reread: bool = False) -> int:
        """Toute modification désarme : l'armement ne vaut que pour la configuration contrôlée."""
        frozen(cluster.id)
        was_armed, cluster.armed = cluster.armed, False
        cluster_id = db.save_cluster(cluster)
        if was_armed:
            simulator.warn_disarmed(cluster, f"modification par {user.username}")
        ctx.journal(user, message)
        simulator.reload()
        if reread:
            simulator.refresh(cluster_id)
        return cluster_id

    @app.get("/infrastructures")
    async def clusters(request: Request, _: Reader):
        items = [(c, simulator.plans[c.id]) for c in simulator.clusters.values()]
        return page(request, "infrastructures.html", items=items, kinds=KINDS)

    @app.get("/infrastructures/{cluster_id:int}")
    async def cluster_page(request: Request, _: Reader, cluster_id: int):
        cluster = find(cluster_id)
        return page(
            request, "infrastructure.html", c=cluster, plan=simulator.plans[cluster_id], kinds=KINDS,
            from_dashboard=came_from_dashboard(request),
            inventory=simulator.inventories.get(cluster_id, Inventory()), runs=db.runs(cluster_id),
            refreshing=cluster_id in simulator.refreshing, live=simulator.is_live(cluster),
            refusals=simulator.refusals(cluster), allowed=simulator.allowed,
            general=general_limits(), limits=simulator.limits(cluster, general_limits()),
            ups_names={u.id: u.title for u in db.list_ups()},
        )

    # Infrastructure

    def general_limits() -> Thresholds:
        return Thresholds(**db.thresholds().model_dump())

    def cluster_form(request: Request, values: dict, cluster: Cluster | None, errors=()):
        return page(request, "infrastructure_form.html", 400 if errors else 200, v=values, c=cluster,
                    errors=list(errors), kinds=KINDS, general=general_limits())

    async def store_cluster(request: Request, user, existing: Cluster | None):
        form = await form_of(request)
        allowed = ("name", "kind", "last_host", "overnut_vm", "vm_timeout_s", "datacore_timeout_s", "host_timeout_s")
        own = {k: form.get(k, "").strip() or None for k in OWN_LIMITS}
        values = {k: form[k].strip() for k in allowed if k in form}
        values |= own | {"infra_vms": lines(form.get("infra_vms", "")), "vm_force": "vm_force" in form,
                   "failover_cluster": "failover_cluster" in form}
        base = existing.model_dump() if existing else {}
        if existing:
            values["kind"] = existing.kind
        try:
            cluster = Cluster(**base | values)
            cluster_id = save(cluster, user, f"Enregistrement de l'infrastructure « {cluster.name} ».")
        except ValidationError as exc:
            return cluster_form(request, values, existing, ctx.errors_of(exc))
        except sqlite3.IntegrityError:
            return cluster_form(request, values, existing, ["Ce nom est déjà utilisé."])
        return go(url(cluster_id))

    @app.get("/infrastructures/ajouter")
    async def add_page(request: Request, _: Admin):
        return cluster_form(request, {}, None)

    @app.post("/infrastructures/ajouter")
    async def add(request: Request, user: Admin):
        return await store_cluster(request, user, None)

    @app.get("/infrastructures/{cluster_id:int}/modifier")
    async def edit_page(request: Request, _: Admin, cluster_id: int):
        cluster = find(cluster_id)
        return cluster_form(request, cluster.model_dump(exclude={"hosts", "groups"}), cluster)

    @app.post("/infrastructures/{cluster_id:int}/modifier")
    async def edit(request: Request, user: Admin, cluster_id: int):
        return await store_cluster(request, user, find(cluster_id))

    @app.post("/infrastructures/{cluster_id:int}/supprimer")
    async def delete(user: Admin, cluster_id: int):
        cluster = find(cluster_id)
        frozen(cluster_id)
        db.delete_cluster(cluster_id)
        ctx.journal(user, f"Suppression de l'infrastructure « {cluster.name} ».")
        simulator.reload()
        return go("/infrastructures")

    @app.post("/infrastructures/{cluster_id:int}/inventaire")
    async def refresh(_: Admin, cluster_id: int):
        find(cluster_id)
        simulator.refresh(cluster_id)
        return go(url(cluster_id))

    @app.post("/infrastructures/{cluster_id:int}/simuler")
    async def simulate(user: Admin, cluster_id: int):
        find(cluster_id)
        return go(f"/simulations/{simulator.simulate_now(cluster_id, user.username)}")

    # Arrêt réel : deux verrous, puis le nom de l'infrastructure à recopier

    async def confirmed(request: Request, cluster: Cluster) -> None:
        if reasons := simulator.refusals(cluster):
            raise HTTPException(409, " ".join(reasons))
        if (await form_of(request)).get("confirmation", "").strip() != cluster.name:
            raise HTTPException(400, "Le nom recopié n'est pas celui de l'infrastructure. Rien n'est lancé.")

    @app.post("/infrastructures/{cluster_id:int}/armer")
    async def arm(request: Request, user: Admin, cluster_id: int):
        cluster = find(cluster_id)
        await confirmed(request, cluster)
        cluster.armed = True
        db.save_cluster(cluster)
        simulator.reload()
        simulator.warn_armed(cluster, user.username)
        return go(url(cluster_id))

    @app.post("/infrastructures/{cluster_id:int}/desarmer")
    async def disarm(user: Admin, cluster_id: int):
        cluster = find(cluster_id)
        frozen(cluster_id)
        if cluster.armed:
            save(cluster, user, f"Désarmement de « {cluster.name} ».")
        return go(url(cluster_id))

    @app.post("/infrastructures/{cluster_id:int}/arreter")
    async def shut_down(request: Request, user: Admin, cluster_id: int):
        cluster = find(cluster_id)
        await confirmed(request, cluster)
        if not simulator.is_live(cluster):
            raise HTTPException(409, "Cette infrastructure n'est pas armée.")
        return go(f"/simulations/{simulator.shut_down_now(cluster_id, user.username)}")

    @app.post("/infrastructures/{cluster_id:int}/annuler")
    async def cancel(user: Admin, cluster_id: int):
        find(cluster_id)
        run = simulator.active.get(cluster_id)
        if not simulator.cancel(cluster_id, f"demande de {user.username}"):
            raise HTTPException(409, "Plus d'annulation possible : la séquence est finie, ou un hôte a reçu l'ordre.")
        return go(f"/simulations/{run.id}")

    @app.get("/simulations/{run_id:int}")
    async def run_page(request: Request, _: Reader, run_id: int):
        run = db.get_run(run_id)
        if run is None:
            raise HTTPException(404, "Simulation inconnue")
        current = simulator.active.get(run["cluster_id"])
        active = current is not None and current.id == run_id
        return page(request, "simulation.html", run=run, c=find(run["cluster_id"]), active=active,
                    can_cancel=active and current.real and not current.committed and not current.stop.is_set())

    # Éléments d'une infrastructure : hôtes et groupes de VM

    async def replace_item(cluster: Cluster, key: str, old: str | None, new: Host | VmGroup | None, user,
                           message: str, on_error: Callable, *, reread: bool):
        data = cluster.model_dump()
        items = data[key]
        position = next((i for i, item in enumerate(items) if item["name"] == old), len(items))
        items[position : position + 1] = [new.model_dump()] if new else []
        if key == "hosts" and old and cluster.last_host == old:
            data["last_host"] = new.name if new else ""
        try:
            save(Cluster(**data), user, message, reread=reread)
        except ValidationError as exc:
            return on_error(ctx.errors_of(exc))
        if key == "hosts" and old and (new is None or new.name != old):
            db.move_host_in_rules(cluster.id, old, new.name if new else None)
        return go(url(cluster.id))

    def item(cluster: Cluster, key: str, name: str):
        found = next((i for i in getattr(cluster, key) if i.name == name), None)
        if found is None:
            raise HTTPException(404, "Élément inconnu")
        return found

    def host_form(request: Request, cluster: Cluster, values: dict, old: str | None, errors=()):
        values = {k: v for k, v in values.items() if k not in SECRETS}
        return page(request, "hote_form.html", 400 if errors else 200, c=cluster, v=values, old=old,
                    errors=list(errors), datacore=DATACORE.items(), upses=db.list_ups())

    async def store_host(request: Request, user, cluster: Cluster, old: Host | None):
        raw = await request.form()
        values = {k: v for k, v in raw.items() if isinstance(v, str) and k in Host.model_fields and v != ""}
        values["ups_ids"] = [v for v in raw.getlist("ups_ids") if isinstance(v, str)]
        if old:
            values |= {s: values.get(s) or getattr(old, s) for s in SECRETS}
        name = old.name if old else None

        def failed(errors):
            shown = values | {"ups_ids": [int(i) for i in values["ups_ids"] if i.isdigit()]}
            return host_form(request, cluster, shown, name, errors)

        try:
            host = Host(**values)
        except ValidationError as exc:
            return failed(ctx.errors_of(exc))
        if set(host.ups_ids) - {u.id for u in db.list_ups()}:
            return failed(["Onduleur inconnu."])
        message = f"Enregistrement de l'hôte « {host.name} » de « {cluster.name} »."
        return await replace_item(cluster, "hosts", name, host, user, message, failed, reread=True)

    @app.get("/infrastructures/{cluster_id:int}/hotes/ajouter")
    async def add_host_page(request: Request, _: Admin, cluster_id: int):
        return host_form(request, find(cluster_id), {}, None)

    @app.post("/infrastructures/{cluster_id:int}/hotes/ajouter")
    async def add_host(request: Request, user: Admin, cluster_id: int):
        return await store_host(request, user, find(cluster_id), None)

    @app.get("/infrastructures/{cluster_id:int}/hotes/{name}/modifier")
    async def edit_host_page(request: Request, _: Admin, cluster_id: int, name: str):
        cluster = find(cluster_id)
        return host_form(request, cluster, item(cluster, "hosts", name).model_dump(), name)

    @app.post("/infrastructures/{cluster_id:int}/hotes/{name}/modifier")
    async def edit_host(request: Request, user: Admin, cluster_id: int, name: str):
        cluster = find(cluster_id)
        return await store_host(request, user, cluster, item(cluster, "hosts", name))

    @app.post("/infrastructures/{cluster_id:int}/hotes/{name}/supprimer")
    async def delete_host(user: Admin, cluster_id: int, name: str):
        cluster = find(cluster_id)
        item(cluster, "hosts", name)
        message = f"Suppression de l'hôte « {name} » de « {cluster.name} »."
        return await replace_item(cluster, "hosts", name, None, user, message, _unexpected, reread=True)

    def group_form(request: Request, cluster: Cluster, values: dict, old: str | None, errors=()):
        known = sorted({vm.name for vm in simulator.inventories[cluster.id].vms if not vm.system})
        return page(request, "groupe_form.html", 400 if errors else 200, c=cluster, v=values, old=old,
                    errors=list(errors), known=known)

    async def store_group(request: Request, user, cluster: Cluster, old: str | None):
        form = await form_of(request)
        values = {"name": form.get("name", "").strip(), "timeout_s": form.get("timeout_s", ""),
                  "vms": lines(form.get("vms", "")), "force": "force" in form}

        def failed(errors):
            return group_form(request, cluster, values, old, errors)

        try:
            group = VmGroup(**values)
        except ValidationError as exc:
            return failed(ctx.errors_of(exc))
        message = f"Enregistrement du groupe « {group.name} » de « {cluster.name} »."
        return await replace_item(cluster, "groups", old, group, user, message, failed, reread=False)

    @app.get("/infrastructures/{cluster_id:int}/groupes/ajouter")
    async def add_group_page(request: Request, _: Admin, cluster_id: int):
        return group_form(request, find(cluster_id), {}, None)

    @app.post("/infrastructures/{cluster_id:int}/groupes/ajouter")
    async def add_group(request: Request, user: Admin, cluster_id: int):
        return await store_group(request, user, find(cluster_id), None)

    @app.get("/infrastructures/{cluster_id:int}/groupes/{name}/modifier")
    async def edit_group_page(request: Request, _: Admin, cluster_id: int, name: str):
        cluster = find(cluster_id)
        return group_form(request, cluster, item(cluster, "groups", name).model_dump(), name)

    @app.post("/infrastructures/{cluster_id:int}/groupes/{name}/modifier")
    async def edit_group(request: Request, user: Admin, cluster_id: int, name: str):
        cluster = find(cluster_id)
        item(cluster, "groups", name)
        return await store_group(request, user, cluster, name)

    @app.post("/infrastructures/{cluster_id:int}/groupes/{name}/supprimer")
    async def delete_group(user: Admin, cluster_id: int, name: str):
        cluster = find(cluster_id)
        item(cluster, "groups", name)
        message = f"Suppression du groupe « {name} » de « {cluster.name} »."
        return await replace_item(cluster, "groups", name, None, user, message, _unexpected, reread=False)

    @app.post("/infrastructures/{cluster_id:int}/groupes/{name}/monter")
    async def move_group(user: Admin, cluster_id: int, name: str):
        cluster = find(cluster_id)
        position = cluster.groups.index(item(cluster, "groups", name))
        if position:
            cluster.groups.insert(position - 1, cluster.groups.pop(position))
            save(cluster, user, f"Le groupe « {name} » de « {cluster.name} » est arrêté plus tôt.")
        return go(url(cluster_id))


def _unexpected(errors):
    raise HTTPException(400, " ".join(errors))

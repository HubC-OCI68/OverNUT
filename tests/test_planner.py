import pytest
from pydantic import ValidationError

from overnut.infra.models import Cluster, Host, VmGroup
from overnut.infra.planner import DatacoreInfo, Inventory, Vm, build_plan


def host(name, **extra):
    return Host(**{"name": name, "address": "192.0.2.1", "username": "u", "password": "p", "ups_ids": [1]} | extra)


def dc(name, **extra):
    return host(name, datacore="vm", dc_vm=f"SSV-{name}", dc_address="192.0.2.2", dc_username="u", dc_password="p",
                **extra)


def cluster(**extra):
    base = {"id": 1, "name": "Prod", "kind": "vsphere", "hosts": [dc("A"), dc("B"), host("C")], "last_host": "A",
            "groups": [VmGroup(name="Bases", vms=["sql1", "SQL2"], timeout_s=600)], "infra_vms": ["vcenter", "ad1"]}
    return Cluster(**base | extra)


def inventory(**extra):
    vms = [Vm("web", "A"), Vm("sql1", "A"), Vm("sql2", "B"), Vm("vcenter", "B"), Vm("ad1", "C"), Vm("SSV-A", "A"),
           Vm("SSV-B", "B"), Vm("eteinte", "C", running=False), Vm("vCLS-1", "C", system=True)]
    good = DatacoreInfo(state="Online", cache="WritebackGlobal", disks={"vd1": "Online"})
    return Inventory(**{"ts": 1, "vms": vms, "datacore": {"A": good, "B": good}} | extra)


def steps(plan):
    return [[(a.kind, a.target) for a in s.actions] for s in plan.stages]


def messages(c, i):
    return [(p.level, p.message) for p in build_plan(c, i).problems]


def blocking(c, i):
    return " ".join(m for level, m in messages(c, i) if level == "bloquant")


def test_full_sequence():
    plan = build_plan(cluster(), inventory())
    assert steps(plan) == [
        [("vm", "web")],
        [("vm", "sql1"), ("vm", "sql2")],
        [("vm", "vcenter")], [("vm", "ad1")],
        [("hote", "C")],
        [("datacore", "SSV-B")], [("vm", "SSV-B")], [("hote", "B")],
        [("datacore", "SSV-A")], [("vm", "SSV-A")], [("hote", "A")],
    ]
    assert plan.problems == []
    assert [s.irreversible for s in plan.stages] == [False] * 4 + [True] * 7
    assert plan.duration_s == 300 + 600 + 300 + 300 + 600 + 2 * (600 + 300 + 600)


def test_two_datacore_servers_are_never_stopped_together():
    for stage in build_plan(cluster(hosts=[dc("A"), dc("B"), dc("D")]), inventory()).stages:
        assert sum(a.kind == "datacore" for a in stage.actions) <= 1


def test_every_vm_is_stopped_before_any_datacore_server():
    kinds = [a.kind + ":" + a.target for s in build_plan(cluster(), inventory()).stages for a in s.actions]
    first = kinds.index("datacore:SSV-B")
    assert all(kinds.index(f"vm:{n}") < first for n in ("web", "sql1", "sql2", "vcenter", "ad1"))


def test_datacore_in_the_parent_partition_with_a_windows_cluster():
    c = cluster(kind="hyperv", failover_cluster=True, last_host="B", groups=[], infra_vms=[],
                hosts=[host("A", datacore="parent"), host("B", datacore="parent")])
    plan = build_plan(c, inventory(vms=[Vm("web", "A")]))
    assert steps(plan) == [[("vm", "web")], [("cluster", "Prod")], [("datacore", "A")], [("hote", "A")],
                           [("datacore", "B")], [("hote", "B")]]


def test_partial_sequence_only_touches_the_threatened_host():
    plan = build_plan(cluster(failover_cluster=True), inventory(), {"B"})
    assert steps(plan) == [[("vm", "sql2")], [("vm", "vcenter")], [("datacore", "SSV-B")], [("vm", "SSV-B")],
                           [("hote", "B")]]


def test_overnut_vm_is_never_stopped_by_itself():
    i = inventory()
    i.vms.append(Vm("OverNUT", "A", storage="local"))
    plan = build_plan(cluster(overnut_vm="overnut"), i)
    assert plan.problems == []
    assert not any(a.target == "OverNUT" for s in plan.stages for a in s.actions)
    assert "porte OverNUT" in plan.stages[-1].actions[0].note


@pytest.mark.parametrize("vm, expected", [
    (Vm("overnut", "B", storage="local"), "OverNUT tourne sur B"),
    (Vm("overnut", "A", storage="datacore"), "disque virtuel DataCore"),
    (Vm("autre", "A"), "introuvable"),
])
def test_overnut_placement_is_checked(vm, expected):
    i = inventory()
    i.vms.append(vm)
    assert expected in blocking(cluster(overnut_vm="overnut"), i)


def test_unknown_storage_of_overnut_is_a_warning():
    i = inventory()
    i.vms.append(Vm("overnut", "A", storage="partagé"))
    assert [level for level, _ in messages(cluster(overnut_vm="overnut"), i)] == ["attention"]


def test_last_host_rules():
    assert "Choisissez le dernier hôte" in blocking(cluster(last_host=""), inventory())
    assert "ne porte pas de serveur DataCore" in blocking(cluster(last_host="C"), inventory())


def test_datacore_health_is_checked():
    bad = DatacoreInfo(state="Online", disks={"vd1": "FailedRedundancy"})
    assert "vd1 (FailedRedundancy)" in blocking(cluster(), inventory(datacore={"A": bad}))
    assert "n'est pas en ligne" in blocking(cluster(), inventory(datacore={"A": DatacoreInfo(state="Offline")}))
    assert "illisible" in blocking(cluster(), inventory(datacore={"A": DatacoreInfo(error="x")}))


def test_other_warnings():
    i = inventory(errors={"C": "connexion impossible."})
    assert "Hôte C illisible" in blocking(cluster(), i)
    i = inventory()
    i.vms[0].tools = False
    c = cluster(hosts=[dc("A"), dc("B"), host("C", ups_ids=[])], infra_vms=["absente"])
    text = " ".join(m for _, m in messages(c, i))
    assert "VM introuvable : absente" in text and "outils invités absents ou muets : web" in text
    assert "relié à aucun onduleur" in text
    notes = {a.target: a.note for stage in build_plan(c, i).stages for a in stage.actions}
    assert "restera allumée" in notes["web"] and notes["sql1"] == ""


def test_inventory_never_read():
    assert "pas encore été lu" in blocking(cluster(), Inventory())
    assert "Aucun hôte" in blocking(cluster(hosts=[], last_host=""), Inventory())


@pytest.mark.parametrize("change", [
    {"overnut_vm": "SQL1"}, {"infra_vms": ["sql1"]}, {"overnut_vm": "ssv-a"}, {"last_host": "Z"},
    {"hosts": [host("A"), host("a")], "last_host": ""}, {"name": ""},
])
def test_incoherent_clusters_are_refused(change):
    with pytest.raises(ValidationError):
        cluster(**change)


@pytest.mark.parametrize("change", [
    {"min_ups": 2}, {"datacore": "vm"}, {"name": "a/b"}, {"fingerprint": "abc"}, {"address": "a b"}, {"password": ""},
])
def test_invalid_hosts_are_refused(change):
    with pytest.raises(ValidationError):
        host("A", **{k: v for k, v in change.items() if k != "name"}) if "name" not in change else host(change["name"])


def test_fingerprint_is_normalised():
    assert host("A", fingerprint="AB:" * 31 + "AB").fingerprint == "ab" * 32

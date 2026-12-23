# OverNUT

OverNUT surveille des onduleurs en SNMP et prépare l'arrêt ordonné d'infrastructures virtualisées
(vSphere, Hyper-V, Proxmox, XCP-NG), avec prise en charge de DataCore SANsymphony.

**Version 0.2 : supervision et simulation.** Un seuil atteint produit une alerte critique et déroule la séquence
d'arrêt en simulation. OverNUT n'arrête encore aucune VM ni aucun hôte : le code ne contient aucune commande d'arrêt.

## Ce qui fonctionne

- Lecture des onduleurs par [NUT](https://networkupstools.org) en SNMPv3, v2c ou v1.
- MIB RFC 1628 par défaut (Eaton Network-MS, M2, M3), autres MIB au choix ou détectées.
- Tableau de bord, historique de 90 jours, journal.
- Seuils : durée sur batterie, charge, autonomie, batterie faible, perte de communication.
- Alertes par courriel, webhook et syslog, avec des règles : niveau, cibles (onduleurs, infrastructures, hôtes), actions
  et rappels tant que le problème dure.
- Calcul de la séquence d'arrêt pour vSphere et Hyper-V, avec DataCore, et contrôle quotidien du plan.
- Simulation à la demande, ou déclenchée par une vraie coupure.
- Comptes avec rôle lecture ou administration, HTTPS, secrets chiffrés.

## Installation

Il faut Docker avec Compose, et l'accès au port UDP 161 des cartes réseau des onduleurs.

```sh
git clone https://github.com/HubC-OCI68/OverNUT.git
cd OverNUT
./init.sh                      # crée la clé de chiffrement
docker compose up -d --build
docker compose logs overnut    # affiche le code d'installation
```

Ouvrez ensuite `https://<adresse>:8443`, puis créez le premier compte avec ce code. Le certificat est
auto-signé. Pour utiliser le vôtre, remplacez `tls/cert.pem` et `tls/key.pem` dans le volume `donnees`.

Gardez une copie de `secrets/overnut.key` : sans elle, les données enregistrées sont inutilisables.

Dans un cluster DataCore, placez la VM qui porte OverNUT sur un stockage local de l'hôte, jamais sur un disque
virtuel DataCore.

## Préparer un plan d'arrêt

1. Dans « Infrastructures », ajoutez votre cluster, puis chaque hôte avec les onduleurs qui l'alimentent.
2. Au premier essai, OverNUT affiche l'empreinte du certificat de l'hôte. Comparez-la, puis enregistrez-la.
3. Choisissez l'hôte arrêté en dernier. Avec DataCore, c'est celui du dernier serveur DataCore.
4. Corrigez les problèmes signalés, puis lancez « Simuler l'arrêt complet ».

| Cible | Accès nécessaire |
| --- | --- |
| ESXi | Compte local en lecture seule, HTTPS 443. OverNUT parle à chaque hôte ESXi, pas à vCenter. |
| Hyper-V | WinRM en HTTPS 5986, compte membre de « Administrateurs Hyper-V » et « Utilisateurs de gestion à distance ». |
| DataCore | WinRM en HTTPS 5986 sur le serveur DataCore, compte autorisé dans SANsymphony. |

Les droits exacts pour Hyper-V et DataCore restent à confirmer sur maquette.

## Essayer sans onduleur

```sh
docker compose --profile essai up -d --build
```

Ajoutez un onduleur avec l'adresse `simulateur`, l'utilisateur `essai`, l'authentification SHA256
`essai-auth-1628` et le chiffrement AES `essai-priv-1628`. Puis :

```sh
docker compose exec simulateur ups-sim panne 80 10   # coupure à 80 % de charge, perte de 10 % par minute
docker compose exec simulateur ups-sim retour        # retour du courant
```

Un faux hôte ESXi est aussi disponible à l'adresse `esxi`, avec n'importe quel compte.

## Architecture

| Conteneur | Rôle |
| --- | --- |
| `nut` | Un pilote `snmp-ups` par onduleur et le serveur `upsd`. NUT n'est pas modifié. |
| `overnut` | Collecte, seuils, historique, alertes et interface web (Python, FastAPI, SQLite). |

OverNUT écrit la configuration de NUT dans un volume en mémoire partagé par les deux conteneurs. Un changement
d'état est vu en 15 secondes environ.

| Variable | Effet |
| --- | --- |
| `OVERNUT_HTTPS_PORT` | Port publié, 8443 par défaut |
| `OVERNUT_KEY_FILE` | Emplacement de la clé, `./secrets/overnut.key` par défaut |

## Développement

```sh
pip install -r requirements-dev.txt
ruff check . && pytest   # les essais de connecteurs demandent les images vmware/vcsim et mcr.microsoft.com/powershell
docker compose --profile essai build && python tests/essai_complet.py   # essai complet, 4 minutes environ
```

## Licences

OverNUT est sous licence MIT. Il dialogue avec NUT par le réseau et n'intègre pas son code. L'image `nut`
contient NUT, distribué sous GPL : si vous la redistribuez, respectez cette licence.

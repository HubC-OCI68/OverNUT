# OverNUT

OverNUT surveille des onduleurs en SNMP et prépare l'arrêt ordonné d'infrastructures virtualisées
(vSphere, Hyper-V, Proxmox, XCP-NG), avec prise en charge de DataCore SANsymphony.

**Version 0.1 : supervision seule.** Un seuil atteint produit une alerte critique. OverNUT n'arrête encore
aucune VM ni aucun hôte.

## Ce qui fonctionne

- Lecture des onduleurs par [NUT](https://networkupstools.org) en SNMPv3, v2c ou v1.
- MIB RFC 1628 par défaut (Eaton Network-MS, M2, M3), autres MIB au choix ou détectées.
- Tableau de bord, historique de 90 jours, journal.
- Seuils : durée sur batterie, charge, autonomie, batterie faible, perte de communication.
- Alertes par courriel, webhook et syslog.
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
ruff check . && pytest
docker compose --profile essai build && python tests/essai_complet.py   # essai complet, 3 minutes environ
```

## Licences

OverNUT est sous licence MIT. Il dialogue avec NUT par le réseau et n'intègre pas son code. L'image `nut`
contient NUT, distribué sous GPL : si vous la redistribuez, respectez cette licence.

# OverNUT

OverNUT surveille des onduleurs en SNMP et prépare l'arrêt ordonné d'infrastructures virtualisées
(vSphere, Hyper-V, Proxmox, XCP-NG), avec prise en charge de DataCore SANsymphony.

**Version 0.3 : supervision, simulation, et arrêt réel pour vSphere sans DataCore.** Par défaut, un seuil atteint
produit une alerte critique et déroule la séquence en simulation. L'arrêt réel est bloqué par deux verrous. Il n'a pas
encore été essayé sur de vrais hôtes : commencez par une maquette.

## Ce qui fonctionne

- Lecture des onduleurs par [NUT](https://networkupstools.org) en SNMPv3, v2c ou v1.
- MIB RFC 1628 par défaut (Eaton Network-MS, M2, M3), autres MIB au choix ou détectées.
- Tableau de bord des onduleurs, hôtes et VM, schéma du flux d'énergie, historique de 90 jours, journal.
- Seuils : durée sur batterie, charge, autonomie, batterie faible, perte de communication.
- Seuils propres à chaque infrastructure, pour arrêter les moins importantes en premier.
- Alertes par courriel, webhook et syslog, avec des règles : niveau, cibles (onduleurs, infrastructures, hôtes), actions
  et rappels tant que le problème dure.
- Calcul de la séquence d'arrêt pour vSphere et Hyper-V, avec DataCore, et contrôle quotidien du plan.
- Simulation à la demande, ou déclenchée par une vraie coupure.
- Arrêt réel des VM puis des hôtes ESXi, avec annulation, une fois les deux verrous ouverts.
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
| ESXi | Compte local en lecture seule pour la simulation, HTTPS 443. OverNUT parle à chaque hôte ESXi, pas à vCenter. |
| ESXi, arrêt réel | En plus : `VirtualMachine.Interact.PowerOff` et `Host.Config.Maintenance`. |
| Hyper-V | WinRM en HTTPS 5986, compte membre de « Administrateurs Hyper-V » et « Utilisateurs de gestion à distance ». |
| DataCore | WinRM en HTTPS 5986 sur le serveur DataCore, compte autorisé dans SANsymphony. |

Les droits exacts pour Hyper-V et DataCore restent à confirmer sur maquette.

## Arrêt réel (vSphere sans DataCore)

1. Mettez `OVERNUT_ALLOW_SHUTDOWN=oui` dans le fichier `.env`, puis relancez `docker compose up -d`.
2. Sur la page de l'infrastructure, armez l'arrêt réel en recopiant son nom. C'est refusé si le plan est bloqué.
3. La même page permet alors de lancer l'arrêt complet à la main, avec la même confirmation.

À savoir :

- Toute modification de l'infrastructure la désarme et envoie une alerte.
- Le retour du courant ou le bouton « Annuler » arrête la séquence jusqu'au premier ordre à un hôte. Les VM déjà
  arrêtées restent éteintes. Un arrêt lancé à la main n'est pas annulé par la présence du courant.
- Une VM qui ne s'arrête pas n'est coupée de force avant l'hôte que si vous l'avez demandé. Dans tous les cas, l'hôte
  s'éteint ensuite avec les VM encore allumées.
- Une VM déplacée entre-temps est suivie, mais seulement parmi les hôtes à arrêter.
- Si OverNUT est dans une VM, indiquez-la, sinon il s'arrêterait lui-même. Réglez aussi l'arrêt automatique d'ESXi
  sur « Guest Shutdown » pour cette VM, car OverNUT ne peut pas l'arrêter proprement.
- OverNUT ne rallume rien. Réglez le démarrage automatique dans le BIOS et dans ESXi.
- Le comportement avec vSphere HA ou DRS actif n'a pas été essayé.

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
| `OVERNUT_ALLOW_SHUTDOWN` | `oui` autorise les arrêts réels des infrastructures armées, `non` par défaut |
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

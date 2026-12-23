#!/bin/sh
# Crée la clé qui chiffre les secrets d'OverNUT. Ne remplace jamais une clé existante.
set -eu
cd "$(dirname "$0")"
if [ -e secrets/overnut.key ]; then
  echo "secrets/overnut.key existe déjà : rien n'est modifié."
  exit 0
fi
mkdir -p secrets
chmod 700 secrets
openssl rand -base64 48 > secrets/overnut.key
# Lisible par l'utilisateur du conteneur. Le dossier reste fermé aux autres comptes.
chmod 444 secrets/overnut.key
echo "Clé créée : secrets/overnut.key. Gardez-en une copie hors de cette machine."

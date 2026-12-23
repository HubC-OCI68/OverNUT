import logging
import sys

import uvicorn

from .crypto import SecretKeyError, ensure_certificate
from .settings import Settings
from .web import create_app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # n'écrit pas l'adresse du webhook
    settings = Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        app = create_app(settings)
    except SecretKeyError as exc:
        sys.exit(f"Démarrage impossible : {exc}")
    cert, key = ensure_certificate(settings.data_dir / "tls")
    uvicorn.run(app, host="0.0.0.0", port=settings.port, ssl_certfile=str(cert), ssl_keyfile=str(key),
                access_log=False, proxy_headers=False, server_header=False)


if __name__ == "__main__":
    main()

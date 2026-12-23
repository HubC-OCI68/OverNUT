"""Vérification des certificats des hôtes, souvent auto-signés."""

import hashlib
import hmac
import socket
import ssl


class CertificateChanged(ssl.SSLError):
    """Le certificat présenté n'est pas celui dont l'empreinte est enregistrée."""


class PinnedContext(ssl.SSLContext):
    """N'accepte que le certificat attendu, même si un autre est signé par une autorité connue."""

    fingerprint: str

    def wrap_socket(self, *args, **kwargs):
        sock = super().wrap_socket(*args, **kwargs)
        shown = hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest()
        if not hmac.compare_digest(shown, self.fingerprint):
            sock.close()
            raise CertificateChanged("empreinte inattendue")
        return sock


def client_context(fingerprint: str) -> ssl.SSLContext:
    """Contrôle par empreinte si elle est enregistrée, sinon par les autorités connues."""
    if not fingerprint:
        return ssl.create_default_context()
    context = PinnedContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # remplacé par la comparaison d'empreinte
    context.fingerprint = fingerprint
    return context


def server_fingerprint(address: str, port: int, timeout: float = 10) -> str:
    """Empreinte SHA-256 du certificat présenté, sans le valider."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    host = address.strip("[]")
    with socket.create_connection((host, port), timeout) as raw, context.wrap_socket(raw, server_hostname=host) as tls:
        return hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()


def pretty(fingerprint: str) -> str:
    return ":".join(fingerprint[i : i + 2] for i in range(0, len(fingerprint), 2)).upper()


def is_certificate_error(error: BaseException | None) -> bool:
    while error is not None:
        if isinstance(error, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(error):
            return True
        error = error.__cause__ or error.__context__
    return False


def certificate_help(address: str, port: int) -> str:
    try:
        shown = pretty(server_fingerprint(address, port))
    except OSError:
        return "certificat non reconnu."
    return f"certificat non reconnu. Si cette empreinte est bien celle du serveur, enregistrez-la : {shown}"

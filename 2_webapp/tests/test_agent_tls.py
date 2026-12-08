"""
test_agent_tls.py - L'agent ne confie son jeton qu'au vrai contrôleur.

Un faux contrôleur HTTPS écoute sur la boucle locale et note les jetons reçus.
Les poignées de main sont réelles : on vérifie que l'agent refuse un
certificat inconnu ou émis pour une autre adresse AVANT d'envoyer quoi que ce
soit.
"""

import datetime
import ipaddress
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import worker_agent

JETON = "jeton-agent-de-test"


def emettre_certificat(dossier, nom, adresse="127.0.0.1"):
    """Certificat auto-signé ECDSA, de même forme que celui du rôle tls_cert."""
    cle = ec.generate_private_key(ec.SECP256R1())
    sujet = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, adresse)])
    maintenant = datetime.datetime.now(datetime.timezone.utc)
    identifiant = x509.SubjectKeyIdentifier.from_public_key(cle.public_key())
    certificat = (
        x509.CertificateBuilder()
        .subject_name(sujet)
        .issuer_name(sujet)
        .public_key(cle.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(maintenant - datetime.timedelta(minutes=5))
        .not_valid_after(maintenant + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName(
            [x509.IPAddress(ipaddress.ip_address(adresse))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(identifiant, critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
            identifiant), critical=False)
        .sign(cle, hashes.SHA256())
    )
    chemin_cert = dossier / f"{nom}.pem"
    chemin_cle = dossier / f"{nom}.key"
    chemin_cert.write_bytes(certificat.public_bytes(serialization.Encoding.PEM))
    chemin_cle.write_bytes(cle.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    return str(chemin_cert), str(chemin_cle)


@pytest.fixture
def faux_controleur(monkeypatch):
    """Démarre un contrôleur HTTPS ; retourne la liste des jetons qu'il reçoit."""
    serveurs = []
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(worker_agent, "TOKEN", JETON)

    def demarrer(certificat, cle):
        jetons = []

        class Reponse(BaseHTTPRequestHandler):
            def do_POST(self):
                jetons.append(self.headers.get("X-Agent-Token"))
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        contexte = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        contexte.load_cert_chain(certificat, cle)
        serveur = ThreadingHTTPServer(("127.0.0.1", 0), Reponse)
        serveur.socket = contexte.wrap_socket(serveur.socket, server_side=True)
        threading.Thread(target=serveur.serve_forever, daemon=True).start()
        serveurs.append(serveur)
        monkeypatch.setattr(worker_agent, "CONTROLLER",
                            f"https://127.0.0.1:{serveur.server_port}")
        return jetons

    yield demarrer
    for serveur in serveurs:
        serveur.shutdown()
        serveur.server_close()


@pytest.mark.parametrize("avec_fichier", [True, False])
def test_la_verification_est_toujours_active(tmp_path, monkeypatch, avec_fichier):
    fichier = emettre_certificat(tmp_path, "controleur")[0] if avec_fichier else ""
    monkeypatch.setattr(worker_agent, "CA_FILE", fichier)
    monkeypatch.setattr(worker_agent, "CONTROLLER", "https://127.0.0.1")
    # L'ancien réglage, resté dans un fichier d'environnement, est sans effet.
    monkeypatch.setenv("INSACLOUD_AGENT_INSECURE", "1")

    contexte = worker_agent._contexte_ssl()

    assert contexte.verify_mode == ssl.CERT_REQUIRED
    assert contexte.check_hostname is True


def test_le_certificat_depose_est_accepte(tmp_path, monkeypatch, faux_controleur):
    certificat, cle = emettre_certificat(tmp_path, "controleur")
    jetons = faux_controleur(certificat, cle)
    monkeypatch.setattr(worker_agent, "CA_FILE", certificat)

    assert worker_agent.appeler("/workers/heartbeat", {}) == (200, {})
    assert jetons == [JETON]


@pytest.mark.parametrize("cas", ["imposteur", "sans_fichier", "mauvaise_adresse",
                                 "fichier_absent"])
def test_le_jeton_ne_part_pas_vers_un_controleur_non_verifie(
        tmp_path, monkeypatch, faux_controleur, cas):
    adresse = "10.0.0.1" if cas == "mauvaise_adresse" else "127.0.0.1"
    certificat, cle = emettre_certificat(tmp_path, "serveur", adresse)
    attendu = {
        # Un autre certificat pour la même adresse que le vrai contrôleur.
        "imposteur": emettre_certificat(tmp_path, "controleur")[0],
        "sans_fichier": "",
        # Certificat de confiance, mais émis pour une autre adresse.
        "mauvaise_adresse": certificat,
        "fichier_absent": str(tmp_path / "absent.pem"),
    }[cas]
    jetons = faux_controleur(certificat, cle)
    monkeypatch.setattr(worker_agent, "CA_FILE", attendu)

    code, corps = worker_agent.appeler("/workers/heartbeat", {})

    assert code is None
    assert corps["error"]
    assert jetons == []


def test_l_agent_s_arrete_si_le_certificat_manque(tmp_path, monkeypatch, caplog):
    absent = str(tmp_path / "absent.pem")
    monkeypatch.setattr(worker_agent, "TOKEN", JETON)
    monkeypatch.setattr(worker_agent, "CONTROLLER", "https://127.0.0.1")
    monkeypatch.setattr(worker_agent, "CA_FILE", absent)

    assert worker_agent.tourner() == 2
    assert absent in caplog.text

import datetime
import ipaddress
import os
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def setup_all():
    os.makedirs("certs", exist_ok=True)
    os.makedirs("mqtt_config", exist_ok=True)

    # 1. Konfiguracja Mosquitto (port 8883 + TLS + brak dostępu anonimowego)
    mosquitto_conf = (
        "listener 8883\n"
        "allow_anonymous false\n"
        "password_file /tmp/passwd\n"
        "acl_file /mosquitto/config/acl\n"
        "cafile /mosquitto/certs/ca.crt\n"
        "certfile /mosquitto/certs/server.crt\n"
        "keyfile /mosquitto/certs/server.key\n"
        "tls_version tlsv1.2\n"
    )
    with open("mqtt_config/mosquitto.conf", "w", encoding="utf-8", newline="\n") as f:
        f.write(mosquitto_conf)

    # 2. Reguły ACL (osobne uprawnienia dla węzła brzegowego i API)
    acl_conf = (
        "user edge_lab_01\n"
        "topic write labs/lab_01/hardware/#\n"
        "topic write labs/lab_01/events/#\n"
        "topic write labs/lab_01/response/#\n"
        "topic read labs/lab_01/control\n\n"
        "topic read labs/lab_01/ingest/ack/#\n\n"
        "user backend_api\n"
        "topic read labs/+/hardware/#\n"
        "topic read labs/+/events/#\n"
        "topic read labs/+/response/#\n"
        "topic write labs/+/control\n"
        "topic write labs/+/ingest/ack/#\n"
    )
    with open("mqtt_config/acl", "w", encoding="utf-8", newline="\n") as f:
        f.write(acl_conf)

    # 3. Certyfikaty TLS (CA + certyfikat serwera dla 'mqtt' i 'localhost')
    if all(os.path.exists(f"certs/{name}") for name in ("ca.crt", "server.crt", "server.key")):
        print("Certyfikaty TLS już istnieją.")
        return

    now = datetime.datetime.now(datetime.timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "LabSentinel-CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mqtt")])
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_name)
        .issuer_name(ca_name)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName("mqtt"),
                x509.DNSName("localhost"),
                x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
            ]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    with open("certs/ca.crt", "wb") as f:
        f.write(ca_cert.public_bytes(serialization.Encoding.PEM))
    with open("certs/server.crt", "wb") as f:
        f.write(srv_cert.public_bytes(serialization.Encoding.PEM))
    with open("certs/server.key", "wb") as f:
        f.write(srv_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))

    print("Wygenerowano konfigurację MQTT i certyfikaty TLS.")


if __name__ == "__main__":
    setup_all()
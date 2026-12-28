import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app import storage


@pytest.fixture
def key_file(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "oracle.pem"
    formats = (serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    path.write_bytes(key.private_bytes(*formats))
    return path


def test_a_server_outside_oracle_signs_in_with_its_key(monkeypatch, key_file):
    settings = {
        "REGION": "eu-paris-1",
        "ORACLE_TENANCY": "ocid1.tenancy.oc1..a",
        "ORACLE_USER": "ocid1.user.oc1..b",
        "ORACLE_FINGERPRINT": "aa:aa:aa:aa:aa:aa:aa:aa:aa:aa:aa:aa:aa:aa:aa:aa",
        "ORACLE_KEY_FILE": str(key_file),
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    client = storage.connect()
    assert client.base_client.signer.api_key == "/".join(list(settings.values())[1:4])
    assert "eu-paris-1" in client.base_client.endpoint


def test_an_oracle_server_signs_in_as_itself(monkeypatch):
    class Itself(Exception):
        pass

    def signer():
        raise Itself

    monkeypatch.setenv("REGION", "eu-paris-1")
    monkeypatch.setenv("ORACLE_USER", "")
    monkeypatch.setattr(storage.oci.auth.signers, "InstancePrincipalsSecurityTokenSigner", signer)
    with pytest.raises(Itself):
        storage.connect()

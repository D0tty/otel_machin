"""Generate an RSA keypair + JWKS used by the auth proxy (Envoy) to validate JWTs."""
import base64, json, pathlib
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

out = pathlib.Path(__file__).resolve().parent.parent / "keys"
out.mkdir(exist_ok=True)
key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
(out / "private.pem").write_bytes(key.private_bytes(
    serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))

def b64(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()

pub = key.public_key().public_numbers()
jwks = {"keys": [{"kty": "RSA", "alg": "RS256", "use": "sig", "kid": "poc-key", "n": b64(pub.n), "e": b64(pub.e)}]}
(out / "jwks.json").write_text(json.dumps(jwks, indent=2))
print(f"wrote {out}/private.pem and {out}/jwks.json")

"""Mint a JWT accepted by the auth proxy. Usage: gen_jwt.py [subject] [ttl_seconds]"""
import pathlib, sys, time
import jwt

key = (pathlib.Path(__file__).resolve().parent.parent / "keys" / "private.pem").read_text()
sub = sys.argv[1] if len(sys.argv) > 1 else "poc-user"
ttl = int(sys.argv[2]) if len(sys.argv) > 2 else 3600
now = int(time.time())
print(jwt.encode({"iss": "poc-issuer", "aud": "mlflow", "sub": sub, "iat": now, "exp": now + ttl},
                 key, algorithm="RS256", headers={"kid": "poc-key"}))

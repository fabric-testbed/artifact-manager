# Vendored verbatim from fabric-testbed/system-service-utils, python/fss_utils/mldsa.py at
# f9ddebcf10fbd61fe095f5181678ee4429281574 (merge commit of system-service-utils#41).
# Everything below this header is the upstream file, unmodified: do not edit it here. To update,
# take the new upstream version whole and change the commit above. To check it:
#   git -C system-service-utils show f9ddebc:python/fss_utils/mldsa.py | diff - <(tail -n +9 this file)
# Publication Tracker vendors the identical copy; keep the two in step. Artifact Manager does not
# depend on fabric_fss_utils, which would bring Flask and joserfc into the pip-audit surface.
# Importing this module registers the ML-DSA algorithms with PyJWT.
#!/usr/bin/env python3
# MIT License
#
# Copyright (c) 2020 FABRIC Testbed
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
#
# Author Komal Thareja (kthare10@renci.org)
"""
ML-DSA (FIPS 204) signatures for JWTs.

PyJWT has no post-quantum algorithms, so this registers them. The JOSE
representation follows draft-ietf-cose-dilithium: the JWS ``alg`` is
``ML-DSA-44``, ``ML-DSA-65`` or ``ML-DSA-87``, the signature is pure ML-DSA
with an empty context over the JWS signing input, and a public key is a JWK
of type ``AKP`` carrying its ``alg`` and the raw key in ``pub``.

Credential Manager signs Fabric tokens with the same module
(``fabric_cm/credmgr/token/mldsa.py``). Keep the two in step.
"""
import base64
import functools
import hashlib
import json
from typing import Any, Optional, Union

import jwt
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization

try:
    from cryptography.hazmat.primitives.asymmetric import mldsa as _mldsa
except ImportError:  # cryptography < 48
    _mldsa = None

KTY = "AKP"

# alg -> (private key class, public key class). Empty when cryptography is too old.
_KEY_TYPES = {} if _mldsa is None else {
    "ML-DSA-44": (_mldsa.MLDSA44PrivateKey, _mldsa.MLDSA44PublicKey),
    "ML-DSA-65": (_mldsa.MLDSA65PrivateKey, _mldsa.MLDSA65PublicKey),
    "ML-DSA-87": (_mldsa.MLDSA87PrivateKey, _mldsa.MLDSA87PublicKey),
}

ALGORITHMS = ("ML-DSA-44", "ML-DSA-65", "ML-DSA-87")


@functools.lru_cache(maxsize=None)
def is_supported() -> bool:
    """True when the installed cryptography and its OpenSSL can do ML-DSA.

    Asked through the public key interface rather than a backend internal:
    loading a key raises UnsupportedAlgorithm when ML-DSA is unavailable, and
    anything else (success, or a complaint about the bytes) means it is there.
    """
    if _mldsa is None:
        return False
    try:
        _mldsa.MLDSA44PublicKey.from_public_bytes(bytes(1312))
    except UnsupportedAlgorithm:
        return False
    except Exception:
        pass
    return True


def algorithm_for_key(key: Any) -> Optional[str]:
    """The JOSE alg an ML-DSA key object belongs to, or None for any other key."""
    for alg, types in _KEY_TYPES.items():
        if isinstance(key, types):
            return alg
    return None


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _public(key: Any) -> Any:
    return key.public_key() if hasattr(key, "public_key") else key


def to_jwk(key: Any) -> dict:
    """The AKP public JWK for an ML-DSA key. A private key yields its public half."""
    alg = algorithm_for_key(key)
    if alg is None:
        raise jwt.InvalidKeyError("Not an ML-DSA key")
    return {"kty": KTY, "alg": alg, "pub": _b64url(_public(key).public_bytes_raw())}


def from_jwk(jwk: Union[str, dict]) -> Any:
    """The ML-DSA public key an AKP JWK describes."""
    if isinstance(jwk, str):
        jwk = json.loads(jwk)
    if not isinstance(jwk, dict) or jwk.get("kty") != KTY:
        raise jwt.InvalidKeyError("Not an AKP key")
    alg = jwk.get("alg")
    if alg not in _KEY_TYPES:
        raise jwt.InvalidKeyError(f"Unsupported AKP algorithm: {alg}")
    if "priv" in jwk:
        raise jwt.InvalidKeyError("Refusing a JWK that carries private key material")
    try:
        return _KEY_TYPES[alg][1].from_public_bytes(_b64url_decode(jwk["pub"]))
    except Exception as e:
        raise jwt.InvalidKeyError(f"Invalid {alg} public key") from e


def thumbprint(jwk: dict) -> str:
    """RFC 7638 thumbprint of an AKP JWK: SHA-256 over its alg, kty and pub members."""
    required = {name: jwk[name] for name in ("alg", "kty", "pub")}
    canonical = json.dumps(required, sort_keys=True, separators=(",", ":"))
    return _b64url(hashlib.sha256(canonical.encode("utf-8")).digest())


class MLDSAAlgorithm(jwt.algorithms.Algorithm):
    """One ML-DSA parameter set as a PyJWT algorithm.

    A key of any other type, or of another parameter set, is rejected in
    prepare_key, so a token cannot be checked against the wrong kind of key.
    """

    def __init__(self, alg: str):
        self.alg = alg
        self._private_type, self._public_type = _KEY_TYPES[alg]

    def prepare_key(self, key: Any) -> Any:
        if isinstance(key, (bytes, str)):
            pem = key.encode("utf-8") if isinstance(key, str) else key
            try:
                if b"PRIVATE KEY" in pem:
                    key = serialization.load_pem_private_key(pem, password=None)
                else:
                    key = serialization.load_pem_public_key(pem)
            except Exception as e:
                raise jwt.InvalidKeyError(f"Could not parse the {self.alg} key") from e
        if not isinstance(key, (self._private_type, self._public_type)):
            raise jwt.InvalidKeyError(f"Expected an {self.alg} key, got {type(key).__name__}")
        return key

    def sign(self, msg: bytes, key: Any) -> bytes:
        if not isinstance(key, self._private_type):
            raise jwt.InvalidKeyError(f"Signing needs an {self.alg} private key")
        return key.sign(msg)

    def verify(self, msg: bytes, key: Any, sig: bytes) -> bool:
        try:
            _public(key).verify(sig, msg)
            return True
        except InvalidSignature:
            return False

    @staticmethod
    def to_jwk(key_obj: Any, as_dict: bool = False) -> Union[dict, str]:
        jwk = to_jwk(key_obj)
        return jwk if as_dict else json.dumps(jwk)

    @staticmethod
    def from_jwk(jwk: Union[str, dict]) -> Any:
        return from_jwk(jwk)


def register() -> bool:
    """Make the ML-DSA algorithms known to PyJWT. Safe to call more than once.

    Returns False, and registers nothing, when ML-DSA is not available.
    """
    if not is_supported():
        return False
    registered = jwt.get_algorithm_by_name
    for alg in _KEY_TYPES:
        try:
            registered(alg)
        except NotImplementedError:
            jwt.register_algorithm(alg, MLDSAAlgorithm(alg))
    return True


register()

#!/usr/bin/env python3
"""Lock and unlock the SSH private key that the workflow makes when no
SSH_PUBLIC_KEY secret is set.

The key is locked with the PUBLIC half of your Oracle API key, so only the
matching Oracle private key (the .pem you already have) can unlock it. That is
why the locked file can safely sit in a public repo's run as an artifact.

Unlock it on your own computer:
    python3 key_box.py unlock oracle-ssh-key.locked ~/.oci/oci_api_key.pem > oracle_ssh_key
    chmod 600 oracle_ssh_key
    ssh -i oracle_ssh_key ubuntu@<public-ip>

Needs the 'cryptography' package (installed with: python3 -m pip install oci).
"""
import base64
import json
import os
import sys

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

OAEP = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def _private_key(pem_path):
    with open(os.path.expanduser(pem_path), "rb") as f:
        return serialization.load_pem_private_key(f.read(), password=None)


def lock(in_path, pem_path, out_path):
    data = open(in_path, "rb").read()
    aes_key, nonce = AESGCM.generate_key(256), os.urandom(12)
    box = {
        "v": 1,
        "key": base64.b64encode(_private_key(pem_path).public_key().encrypt(aes_key, OAEP)).decode(),
        "nonce": base64.b64encode(nonce).decode(),
        "data": base64.b64encode(AESGCM(aes_key).encrypt(nonce, data, None)).decode(),
    }
    with open(out_path, "w") as f:
        json.dump(box, f)


def unlock(in_path, pem_path):
    box = json.load(open(in_path))
    aes_key = _private_key(pem_path).decrypt(base64.b64decode(box["key"]), OAEP)
    sys.stdout.buffer.write(AESGCM(aes_key).decrypt(base64.b64decode(box["nonce"]),
                                                    base64.b64decode(box["data"]), None))


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "lock":
        lock(sys.argv[2], sys.argv[3], sys.argv[4])
    elif len(sys.argv) == 4 and sys.argv[1] == "unlock":
        unlock(sys.argv[2], sys.argv[3])
    else:
        print(__doc__)
        sys.exit(1)

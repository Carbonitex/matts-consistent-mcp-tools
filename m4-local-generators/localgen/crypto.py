"""Encryption at rest for the libraries.

One 256-bit master key lives in the macOS login Keychain (service "localgen", account "library-master-key"). Per
library, HKDF derives:
  - the SQLCipher key for library.db (every page, the WAL and the journal are encrypted), and
  - an AES-256-GCM key for the media blobs (blobs/xx/<random>.lge).

Blob format: b"LGE1" | 12-byte random nonce | ciphertext | 16-byte tag. The blob's name is bound in as associated
data, so a blob swapped onto another name fails authentication instead of decrypting as the wrong file.

Losing the Keychain item makes the libraries unreadable: back the key up with `localgen-admin key export`.
"""

from __future__ import annotations

import os
import secrets
import subprocess

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SERVICE = "localgen"
ACCOUNT = "library-master-key"
SECURITY = "/usr/bin/security"
MAGIC = b"LGE1"
NONCE = 12
NOT_FOUND = 44  # security(1) exit code for "item could not be found"


class CryptoError(RuntimeError):
    pass


def _security(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([SECURITY, *args], capture_output=True, text=True)


def keychain_key() -> bytes | None:
    """The master key from the Keychain, or None if there is no item. Other failures (locked keychain, denied) raise."""
    r = _security("find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w")
    if r.returncode == NOT_FOUND:
        return None
    if r.returncode != 0:
        raise CryptoError(f"cannot read the library key from the Keychain ({r.stderr.strip() or r.returncode}); "
                          "is the login keychain unlocked?")
    try:
        key = bytes.fromhex(r.stdout.strip())
    except ValueError:
        raise CryptoError("the Keychain item localgen/library-master-key is not a hex key") from None
    if len(key) != 32:
        raise CryptoError("the Keychain item localgen/library-master-key is not a 256-bit key")
    return key


def store_keychain_key(key: bytes, replace: bool = False) -> None:
    args = ["add-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-l", "localgen library key",
            "-j", "Encrypts the localgen libraries. Back it up: localgen-admin key export", "-w", key.hex()]
    if replace:
        args.insert(1, "-U")
    r = _security(*args)
    if r.returncode != 0:
        raise CryptoError(f"cannot write the library key to the Keychain: {r.stderr.strip()}")


def master_key(create: bool) -> bytes:
    """Load the master key; with create=True a missing key is generated and stored (only safe when no encrypted
    library exists yet, otherwise that data would become unreadable)."""
    key = keychain_key()
    if key is not None:
        return key
    if not create:
        raise CryptoError("encrypted libraries exist but the Keychain has no localgen/library-master-key item; "
                          "restore it with `localgen-admin key import`")
    store_keychain_key(secrets.token_bytes(32))
    key = keychain_key()
    if key is None:
        raise CryptoError("stored a new library key but could not read it back from the Keychain")
    return key


def derive(master: bytes, purpose: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=f"localgen/{purpose}".encode()).derive(master)


class LibraryKeys:
    """Keys for one library (domain)."""

    def __init__(self, master: bytes, domain: str):
        self.db_key = derive(master, f"{domain}/sqlcipher")
        self._aead = AESGCM(derive(master, f"{domain}/blobs"))

    def seal(self, name: str, data: bytes) -> bytes:
        nonce = os.urandom(NONCE)
        return MAGIC + nonce + self._aead.encrypt(nonce, data, MAGIC + name.encode())

    def open(self, name: str, blob: bytes) -> bytes:
        if blob[:4] != MAGIC:
            raise CryptoError(f"blob {name} is not a localgen encrypted blob")
        try:
            return self._aead.decrypt(blob[4:4 + NONCE], blob[4 + NONCE:], MAGIC + name.encode())
        except InvalidTag:
            raise CryptoError(f"blob {name} failed authentication (wrong key, or the file was modified)") from None

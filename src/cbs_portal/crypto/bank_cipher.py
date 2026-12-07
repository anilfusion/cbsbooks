"""Encryption and masking for bank account numbers.

Ciphertext layout stored in the database: nonce (12 bytes) || AES-256-GCM ciphertext+tag.
The key id is stored in its own column (bank_accounts.encryption_key_id) and is also bound
to the ciphertext as associated data, so a row cannot be decrypted under the wrong key id.
"""

from __future__ import annotations

import base64
import binascii
import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

NONCE_SIZE = 12
KEY_SIZE = 32
_ACCOUNT_NUMBER_RE = re.compile(r"^[A-Za-z0-9]{4,34}$")


class BankCipherError(ValueError):
    """Raised when a bank value cannot be encrypted or decrypted."""


def normalize_account_number(raw: str) -> str:
    """Strip spaces and dashes, then validate. Raises ValueError on bad input."""
    cleaned = re.sub(r"[\s-]", "", raw)
    if not _ACCOUNT_NUMBER_RE.fullmatch(cleaned):
        raise ValueError("Account number must be 4 to 34 letters or digits")
    return cleaned


def last4(account_number: str) -> str:
    return account_number[-4:]


def mask(last_four: str) -> str:
    """Masked display form, e.g. '•••• 4521'. The full number is never needed for display."""
    return f"•••• {last_four}"


class BankCipher:
    def __init__(self, key_b64: str, key_id: str) -> None:
        try:
            key = base64.b64decode(key_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise BankCipherError("Bank data key is not valid base64") from exc
        if len(key) != KEY_SIZE:
            raise BankCipherError("Bank data key must decode to exactly 32 bytes")
        if not key_id:
            raise BankCipherError("Bank data key id must not be empty")
        self._aead = AESGCM(key)
        self.key_id = key_id

    def encrypt(self, plaintext: str) -> bytes:
        nonce = os.urandom(NONCE_SIZE)
        ciphertext = self._aead.encrypt(nonce, plaintext.encode("utf-8"), self.key_id.encode())
        return nonce + ciphertext

    def decrypt(self, blob: bytes, key_id: str) -> str:
        if key_id != self.key_id:
            raise BankCipherError(f"Value was encrypted under key '{key_id}', not '{self.key_id}'")
        if len(blob) <= NONCE_SIZE:
            raise BankCipherError("Encrypted value is too short")
        nonce, ciphertext = blob[:NONCE_SIZE], blob[NONCE_SIZE:]
        try:
            plaintext = self._aead.decrypt(nonce, ciphertext, key_id.encode())
        except InvalidTag as exc:
            raise BankCipherError("Encrypted value failed authentication") from exc
        return plaintext.decode("utf-8")


def generate_key_b64() -> str:
    """Generate a new random 32-byte key, base64-encoded, for CBS_BANK_DATA_KEY."""
    return base64.b64encode(os.urandom(KEY_SIZE)).decode("ascii")

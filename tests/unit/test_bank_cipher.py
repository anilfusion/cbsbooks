import base64

import pytest

from cbs_portal.crypto.bank_cipher import (
    BankCipher,
    BankCipherError,
    generate_key_b64,
    last4,
    mask,
    normalize_account_number,
)

KEY = generate_key_b64()
OTHER_KEY = generate_key_b64()


def test_round_trip_returns_original_number():
    cipher = BankCipher(KEY, "local-1")
    blob = cipher.encrypt("12345678904521")
    assert cipher.decrypt(blob, "local-1") == "12345678904521"


def test_ciphertext_does_not_contain_plaintext():
    cipher = BankCipher(KEY, "local-1")
    blob = cipher.encrypt("12345678904521")
    assert b"12345678904521" not in blob


def test_same_plaintext_encrypts_differently_each_time():
    cipher = BankCipher(KEY, "local-1")
    assert cipher.encrypt("12345678") != cipher.encrypt("12345678")


def test_wrong_key_fails_to_decrypt():
    blob = BankCipher(KEY, "local-1").encrypt("12345678")
    with pytest.raises(BankCipherError):
        BankCipher(OTHER_KEY, "local-1").decrypt(blob, "local-1")


def test_key_id_mismatch_is_rejected():
    cipher = BankCipher(KEY, "local-1")
    blob = cipher.encrypt("12345678")
    with pytest.raises(BankCipherError):
        cipher.decrypt(blob, "local-2")


def test_tampered_ciphertext_is_rejected():
    cipher = BankCipher(KEY, "local-1")
    blob = bytearray(cipher.encrypt("12345678"))
    blob[-1] ^= 0x01
    with pytest.raises(BankCipherError):
        cipher.decrypt(bytes(blob), "local-1")


def test_key_must_be_32_bytes():
    short = base64.b64encode(b"too-short").decode()
    with pytest.raises(BankCipherError):
        BankCipher(short, "local-1")


def test_key_must_be_valid_base64():
    with pytest.raises(BankCipherError):
        BankCipher("not base64 !!!", "local-1")


def test_normalize_strips_spaces_and_dashes():
    assert normalize_account_number("1234-5678 9045 21") == "12345678904521"


@pytest.mark.parametrize("bad", ["123", "12 34!", "x" * 35, ""])
def test_normalize_rejects_bad_numbers(bad):
    with pytest.raises(ValueError):
        normalize_account_number(bad)


def test_mask_shows_only_last_four():
    assert last4("12345678904521") == "4521"
    assert mask("4521") == "•••• 4521"

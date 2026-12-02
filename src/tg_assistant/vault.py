"""Password-encrypted credential storage; passwords are never persisted.

Python cannot guarantee zeroization of immutable password or plaintext objects.
"""
import json
import os
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b'TGVAULT\x01'
SALT_SIZE = 16
NONCE_SIZE = 12
HEADER_SIZE = len(MAGIC) + SALT_SIZE + NONCE_SIZE
TAG_SIZE = 16
MAX_FILE_SIZE = 1024 * 1024
MAX_PAYLOAD_SIZE = MAX_FILE_SIZE - HEADER_SIZE - TAG_SIZE
MIN_PASSWORD_LENGTH = 12
_UNLOCK_ERROR = 'Unable to unlock vault. Check the password and that the vault file is intact and supported.'


class VaultError(Exception):
    """A user-facing error that does not expose credentials or passwords."""


def validate_new_password(password: str) -> None:
    """New-password UI policy; unlocking retains exact original whitespace."""
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
        raise VaultError('Use a password with at least 12 characters.')


def _derive_key(password: str, salt: bytes) -> bytes:
    if not isinstance(password, str) or not password:
        raise VaultError('A vault password is required.')
    # Parameters are fixed in code, never accepted from an untrusted file.
    return Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(password.encode('utf-8'))


def _make_parent(parent: Path) -> None:
    missing = []
    current = parent
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            if not directory.is_dir():
                raise


def save(path: Path, payload: dict, password: str) -> None:
    """Atomically replace a vault; only ciphertext is ever written to disk."""
    if not isinstance(payload, dict):
        raise VaultError('Vault payload must be a JSON object.')
    try:
        plaintext = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise VaultError('Vault payload must be a JSON object with serializable values.') from None
    if len(plaintext) > MAX_PAYLOAD_SIZE:
        raise VaultError('Vault payload exceeds the size limit.')
    try:
        salt = os.urandom(SALT_SIZE)
        nonce = os.urandom(NONCE_SIZE)
        header = MAGIC + salt + nonce
        ciphertext = AESGCM(_derive_key(password, salt)).encrypt(nonce, plaintext, header)
    except VaultError:
        raise
    except (ValueError, UnicodeError, MemoryError):
        raise VaultError('Unable to encrypt vault.') from None
    path = Path(path)
    temporary = None
    replaced = False
    try:
        _make_parent(path.parent)
        fd, name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
        temporary = Path(name)
        with os.fdopen(fd, 'wb') as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(header + ciphertext)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        replaced = True
        # Persist the directory entry before callers retire plaintext sources.
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError:
        if replaced:
            raise VaultError('Vault was written, but durability could not be confirmed; keep original credential files and retry.') from None
        raise VaultError('Unable to save vault; the previous vault was not replaced.') from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load(path: Path, password: str) -> dict:
    """Unlock a bounded, versioned vault with fixed KDF parameters."""
    try:
        with Path(path).open('rb') as source:
            encrypted = source.read(MAX_FILE_SIZE + 1)
    except OSError:
        raise VaultError('Unable to read vault.') from None
    if (len(encrypted) > MAX_FILE_SIZE or len(encrypted) < HEADER_SIZE + TAG_SIZE + 2
            or encrypted[:len(MAGIC)] != MAGIC):
        raise VaultError(_UNLOCK_ERROR)
    header = encrypted[:HEADER_SIZE]
    salt = header[len(MAGIC):len(MAGIC) + SALT_SIZE]
    nonce = header[-NONCE_SIZE:]
    try:
        plaintext = AESGCM(_derive_key(password, salt)).decrypt(nonce, encrypted[HEADER_SIZE:], header)
        payload = json.loads(plaintext)
        if not isinstance(payload, dict):
            raise ValueError('Not a JSON object')
        return payload
    except (InvalidTag, ValueError, UnicodeError, TypeError, VaultError, RecursionError, MemoryError):
        raise VaultError(_UNLOCK_ERROR) from None

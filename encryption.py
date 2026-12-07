"""Encrypt and decrypt files with a key derived from the Django SECRET_KEY.

Meant for packages and backups that leave the server: whoever holds the
project's SECRET_KEY (or an old one still listed in SECRET_KEY_FALLBACKS)
can read them; nobody else can.

Key handling
------------
* Every file gets its **own key**: HKDF-SHA256 over the SECRET_KEY with a
  random 16-byte salt stored in the file header. Two encryptions of the same
  content never share a key or a ciphertext.
* The header also carries a short **key id** (an HMAC of the base secret),
  so decryption picks the right base secret without trial and error.
* **Rotation**: encryption always uses the current SECRET_KEY; decryption
  tries SECRET_KEY and then every entry of SECRET_KEY_FALLBACKS -- Django's
  own rotation setting. Keep an old key in the fallbacks for as long as files
  encrypted under it must stay readable. A key removed from both is gone:
  files encrypted under it cannot be recovered.

Format (version 1)
------------------
    header  = MAGIC (8) | key_id (8) | salt (16)
    chunk   = final_flag (1) | length (4, big endian) | AES-256-GCM ciphertext+tag
    nonce   = chunk_index (11, big endian) | final_flag (1)
    AAD     = header

The plaintext is streamed in chunks (1 MiB by default), so memory use does
not grow with the file. The chunk index and the final flag are bound into
each nonce, which makes reordering, truncation (missing final chunk) and
trailing data detectable; the header is bound as associated data, so a
modified salt or key id fails too. Nonces can be deterministic because every
file key is used for exactly one file.

Dependency
----------
Needs `cryptography` (the `[encryption]` extra). It is imported lazily, so
the rest of this app keeps Django as its only dependency.
"""

import hashlib
import hmac
import os
import struct
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

MAGIC = b'DBPENC1\n'
KEY_ID_LEN = 8
SALT_LEN = 16
TAG_LEN = 16
FRAME_LEN = 5  # final flag (1) + length (4)
HEADER_LEN = len(MAGIC) + KEY_ID_LEN + SALT_LEN
CHUNK_SIZE = 1024 * 1024
MAX_CHUNK = 64 * 1024 * 1024  # refuse absurd lengths from a damaged header

HKDF_INFO = b'db_portability/file-encryption/v1'
KEY_ID_INFO = b'db_portability/key-id/v1'
INSTALL_HINT = (
    "File encryption needs the 'cryptography' package: install this app with "
    "its [encryption] extra (e.g. pip install 'django-db-portability[encryption]')."
)


class EncryptionError(Exception):
    """Encryption could not run (configuration problem)."""


class EncryptionUnavailable(EncryptionError):
    """The optional `cryptography` dependency is missing."""


class DecryptionError(EncryptionError):
    """The file is not ours, was damaged/tampered with, or its key is gone."""


def _load_crypto():
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError as exc:  # pragma: no cover - exercised via mock
        raise EncryptionUnavailable(INSTALL_HINT) from exc
    return AESGCM, HKDF, hashes, InvalidTag


def available():
    """True when the optional dependency is installed."""
    try:
        _load_crypto()
    except EncryptionUnavailable:
        return False
    return True


def _secret_bytes(secret):
    return secret.encode() if isinstance(secret, str) else bytes(secret)


def _setting(name, default):
    # Django raises ImproperlyConfigured on access to an empty SECRET_KEY.
    try:
        return getattr(settings, name, default)
    except ImproperlyConfigured:
        return default


def _current_secret():
    secret = _setting('SECRET_KEY', '') or ''
    if not secret:
        raise EncryptionError('SECRET_KEY is empty: refusing to encrypt with no key.')
    return secret


def _candidate_secrets():
    secrets = [_setting('SECRET_KEY', '') or '']
    secrets += list(_setting('SECRET_KEY_FALLBACKS', []) or [])
    return [s for s in secrets if s]


def key_id(secret):
    """Short public fingerprint of a base secret (reveals nothing usable)."""
    return hmac.new(_secret_bytes(secret), KEY_ID_INFO, hashlib.sha256).digest()[:KEY_ID_LEN]


def _file_key(secret, salt, crypto):
    _, HKDF, hashes, _ = crypto
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=HKDF_INFO).derive(
        _secret_bytes(secret)
    )


def _nonce(index, final):
    return index.to_bytes(11, 'big') + (b'\x01' if final else b'\x00')


def _parse_header(raw):
    """(key_id, salt) from the first HEADER_LEN bytes; DecryptionError if not ours."""
    if len(raw) < HEADER_LEN or not raw.startswith(MAGIC):
        raise DecryptionError('Not a file encrypted by db_portability (missing header).')
    start = len(MAGIC)
    return raw[start:start + KEY_ID_LEN], raw[start + KEY_ID_LEN:HEADER_LEN]


def is_encrypted(path):
    with open(path, 'rb') as fh:
        return fh.read(len(MAGIC)) == MAGIC


def _private_temp(dst):
    """A 0600 temp file next to `dst`, so the final rename is atomic."""
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f'.{dst.name}.', suffix='.part', dir=dst.parent)
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, 'wb'), Path(tmp)


def _finish(fh, tmp, dst):
    fh.flush()
    os.fsync(fh.fileno())
    fh.close()
    os.replace(tmp, dst)
    return Path(dst)


def _abort(fh, tmp):
    fh.close()
    tmp.unlink(missing_ok=True)


def encrypt_file(src, dst, *, chunk_size=CHUNK_SIZE):
    """Encrypt `src` into `dst` (mode 0600, written atomically). Returns `dst`."""
    crypto = _load_crypto()
    AESGCM = crypto[0]
    secret = _current_secret()
    salt = os.urandom(SALT_LEN)
    header = MAGIC + key_id(secret) + salt
    aead = AESGCM(_file_key(secret, salt, crypto))

    out, tmp = _private_temp(dst)
    try:
        out.write(header)
        with open(src, 'rb') as fh:
            index = 0
            current = fh.read(chunk_size)
            while True:
                following = fh.read(chunk_size)
                final = not following
                sealed = aead.encrypt(_nonce(index, final), current, header)
                out.write(struct.pack('>BI', 1 if final else 0, len(sealed)))
                out.write(sealed)
                if final:
                    break
                current = following
                index += 1
    except BaseException:
        _abort(out, tmp)
        raise
    return _finish(out, tmp, dst)


def decrypt_file(src, dst):
    """Decrypt `src` into `dst` (mode 0600, written atomically). Returns `dst`.

    Nothing is left at `dst` when the file is damaged, tampered with, or was
    encrypted under a key that is neither SECRET_KEY nor in
    SECRET_KEY_FALLBACKS.
    """
    crypto = _load_crypto()
    AESGCM, _, _, InvalidTag = crypto

    with open(src, 'rb') as fh:
        header = fh.read(HEADER_LEN)
        file_key_id, salt = _parse_header(header)
        secret = next((s for s in _candidate_secrets() if hmac.compare_digest(key_id(s), file_key_id)), None)
        if secret is None:
            raise DecryptionError(
                'This file was encrypted with a key that is neither the current '
                'SECRET_KEY nor in SECRET_KEY_FALLBACKS. Add the old key to '
                'SECRET_KEY_FALLBACKS to read it.'
            )
        aead = AESGCM(_file_key(secret, salt, crypto))

        out, tmp = _private_temp(dst)
        try:
            index = 0
            while True:
                frame = fh.read(FRAME_LEN)
                if len(frame) < FRAME_LEN:
                    raise DecryptionError('Encrypted file is truncated (final chunk missing).')
                flag, length = struct.unpack('>BI', frame)
                if flag not in (0, 1) or length < TAG_LEN or length > MAX_CHUNK + TAG_LEN:
                    raise DecryptionError('Encrypted file is damaged (bad chunk header).')
                sealed = fh.read(length)
                if len(sealed) < length:
                    raise DecryptionError('Encrypted file is truncated.')
                try:
                    out.write(aead.decrypt(_nonce(index, flag == 1), sealed, header))
                except InvalidTag as exc:
                    raise DecryptionError(
                        'Encrypted file is damaged or was modified (authentication failed).'
                    ) from exc
                if flag == 1:
                    break
                index += 1
            if fh.read(1):
                raise DecryptionError('Encrypted file has unexpected data after its end.')
        except BaseException:
            _abort(out, tmp)
            raise
    return _finish(out, tmp, dst)

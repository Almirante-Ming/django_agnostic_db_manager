"""File encryption keyed off the Django SECRET_KEY (encryption.py).

Needs the optional `cryptography` dependency (`[encryption]` extra); the
tests skip without it, except the one that checks the error is clear.
"""

import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings

from db_portability import encryption as enc

requires_crypto = unittest.skipUnless(enc.available(), 'cryptography not installed')

KEY_A = 'secret-key-a-for-tests-only'
KEY_B = 'secret-key-b-for-tests-only'


class _TmpDirMixin:
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix='dbp-enc-')
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()
        super().tearDown()

    def write(self, name, data):
        path = self.dir / name
        path.write_bytes(data)
        return path


@requires_crypto
@override_settings(SECRET_KEY=KEY_A, SECRET_KEY_FALLBACKS=[])
class RoundTripTests(_TmpDirMixin, SimpleTestCase):

    def roundtrip(self, data, chunk_size=enc.CHUNK_SIZE):
        src = self.write('plain.bin', data)
        out = enc.encrypt_file(src, self.dir / 'plain.bin.enc', chunk_size=chunk_size)
        back = enc.decrypt_file(out, self.dir / 'back.bin')
        return out, back.read_bytes()

    def test_small_file_round_trips(self):
        _, back = self.roundtrip(b'hello world')
        self.assertEqual(back, b'hello world')

    def test_empty_file_round_trips(self):
        _, back = self.roundtrip(b'')
        self.assertEqual(back, b'')

    def test_multi_chunk_file_round_trips(self):
        data = bytes(range(256)) * 50  # 12800 bytes over 1 KiB chunks
        _, back = self.roundtrip(data, chunk_size=1024)
        self.assertEqual(back, data)

    def test_exact_multiple_of_chunk_size_round_trips(self):
        data = b'x' * 4096
        _, back = self.roundtrip(data, chunk_size=1024)
        self.assertEqual(back, data)

    def test_ciphertext_hides_the_plaintext_and_is_marked(self):
        out, _ = self.roundtrip(b'CPF 123.456.789-09 ' * 20)
        raw = out.read_bytes()
        self.assertTrue(raw.startswith(enc.MAGIC))
        self.assertNotIn(b'123.456.789-09', raw)
        self.assertTrue(enc.is_encrypted(out))

    def test_every_file_gets_its_own_key(self):
        src = self.write('plain.bin', b'same content')
        one = enc.encrypt_file(src, self.dir / 'one.enc').read_bytes()
        two = enc.encrypt_file(src, self.dir / 'two.enc').read_bytes()
        self.assertNotEqual(one, two)
        # Same base key (same key id), different salt -> different file key.
        self.assertEqual(enc._parse_header(one)[0], enc._parse_header(two)[0])
        self.assertNotEqual(enc._parse_header(one)[1], enc._parse_header(two)[1])

    def test_output_is_private(self):
        out, _ = self.roundtrip(b'data')
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.dir / 'back.bin').stat().st_mode & 0o777, 0o600)


@requires_crypto
class KeyRotationTests(_TmpDirMixin, SimpleTestCase):

    def encrypted_under_a(self):
        src = self.write('plain.bin', b'rotated payload')
        with override_settings(SECRET_KEY=KEY_A, SECRET_KEY_FALLBACKS=[]):
            return enc.encrypt_file(src, self.dir / 'plain.bin.enc')

    def test_old_key_in_fallbacks_still_decrypts(self):
        out = self.encrypted_under_a()
        with override_settings(SECRET_KEY=KEY_B, SECRET_KEY_FALLBACKS=[KEY_A]):
            back = enc.decrypt_file(out, self.dir / 'back.bin')
        self.assertEqual(back.read_bytes(), b'rotated payload')

    def test_key_no_longer_configured_fails_clearly(self):
        out = self.encrypted_under_a()
        with override_settings(SECRET_KEY=KEY_B, SECRET_KEY_FALLBACKS=[]):
            with self.assertRaisesMessage(enc.DecryptionError, 'SECRET_KEY_FALLBACKS'):
                enc.decrypt_file(out, self.dir / 'back.bin')
        self.assertFalse((self.dir / 'back.bin').exists())

    def test_new_files_use_the_current_key(self):
        src = self.write('plain.bin', b'x')
        with override_settings(SECRET_KEY=KEY_B, SECRET_KEY_FALLBACKS=[KEY_A]):
            out = enc.encrypt_file(src, self.dir / 'new.enc')
        with override_settings(SECRET_KEY=KEY_B, SECRET_KEY_FALLBACKS=[]):
            enc.decrypt_file(out, self.dir / 'back.bin')  # no fallback needed

    def test_empty_secret_key_is_refused(self):
        src = self.write('plain.bin', b'x')
        with override_settings(SECRET_KEY='', SECRET_KEY_FALLBACKS=[]):
            with self.assertRaises(enc.EncryptionError):
                enc.encrypt_file(src, self.dir / 'x.enc')


@requires_crypto
@override_settings(SECRET_KEY=KEY_A, SECRET_KEY_FALLBACKS=[])
class TamperingTests(_TmpDirMixin, SimpleTestCase):

    def encrypted(self, data=b'a' * 5000):
        src = self.write('plain.bin', data)
        return enc.encrypt_file(src, self.dir / 'plain.bin.enc', chunk_size=1024)

    def assert_rejected(self, raw):
        bad = self.write('bad.enc', raw)
        with self.assertRaises(enc.DecryptionError):
            enc.decrypt_file(bad, self.dir / 'out.bin')
        self.assertFalse((self.dir / 'out.bin').exists())
        self.assertEqual([p.name for p in self.dir.iterdir() if p.name.startswith('.out.bin')], [])

    def test_flipped_byte_is_rejected(self):
        raw = bytearray(self.encrypted().read_bytes())
        raw[len(raw) // 2] ^= 0x01
        self.assert_rejected(bytes(raw))

    def test_flipped_header_byte_is_rejected(self):
        raw = bytearray(self.encrypted().read_bytes())
        raw[len(enc.MAGIC) + enc.KEY_ID_LEN + 2] ^= 0x01  # inside the salt
        self.assert_rejected(bytes(raw))

    def test_truncated_file_is_rejected(self):
        raw = self.encrypted().read_bytes()
        self.assert_rejected(raw[:-200])

    def test_dropped_final_chunk_is_rejected(self):
        raw = self.encrypted().read_bytes()
        # 5000 bytes / 1024 -> 5 chunks; the last one is 904 + 16 tag + 5 framing.
        self.assert_rejected(raw[:-(904 + enc.TAG_LEN + enc.FRAME_LEN)])

    def test_trailing_data_is_rejected(self):
        self.assert_rejected(self.encrypted().read_bytes() + b'extra')

    def test_plain_file_is_rejected(self):
        self.assert_rejected(b'just a plain file, not encrypted')


class WithoutCryptographyTests(_TmpDirMixin, SimpleTestCase):

    def test_missing_dependency_names_the_extra(self):
        src = self.write('plain.bin', b'x')
        with mock.patch.object(enc, '_load_crypto', side_effect=enc.EncryptionUnavailable(enc.INSTALL_HINT)):
            with self.assertRaisesMessage(enc.EncryptionUnavailable, 'encryption'):
                enc.encrypt_file(src, self.dir / 'x.enc')


@requires_crypto
@override_settings(SECRET_KEY=KEY_A, SECRET_KEY_FALLBACKS=[])
class CommandTests(_TmpDirMixin, SimpleTestCase):

    def run_cmd(self, *args):
        out = io.StringIO()
        call_command(*args, stdout=out)
        return out.getvalue()

    def test_encrypt_then_decrypt_by_command(self):
        src = self.write('dump.bin', b'payload')
        printed = self.run_cmd('encrypt_file', str(src))
        enc_path = self.dir / 'dump.bin.enc'
        self.assertIn(str(enc_path), printed)
        self.assertTrue(enc.is_encrypted(enc_path))

        src.unlink()
        self.run_cmd('decrypt_file', str(enc_path))
        self.assertEqual(src.read_bytes(), b'payload')

    def test_decrypt_refuses_to_overwrite_without_force(self):
        src = self.write('dump.bin', b'payload')
        self.run_cmd('encrypt_file', str(src))
        with self.assertRaises(CommandError):
            self.run_cmd('decrypt_file', str(self.dir / 'dump.bin.enc'))
        self.run_cmd('decrypt_file', str(self.dir / 'dump.bin.enc'), '--force')

    def test_explicit_output_and_remove_source(self):
        src = self.write('dump.bin', b'payload')
        target = self.dir / 'elsewhere.enc'
        self.run_cmd('encrypt_file', str(src), '--output', str(target), '--remove-source')
        self.assertTrue(target.exists())
        self.assertFalse(src.exists())

    def test_wrong_key_is_a_command_error(self):
        src = self.write('dump.bin', b'payload')
        self.run_cmd('encrypt_file', str(src))
        with override_settings(SECRET_KEY=KEY_B):
            with self.assertRaises(CommandError):
                self.run_cmd('decrypt_file', str(self.dir / 'dump.bin.enc'), '--output', str(self.dir / 'o'))

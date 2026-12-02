import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from tg_assistant import vault


class Vault(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.path = self.base / 'private/vault.enc'
        self.password = '  пароль with spaces  '
        self.payload = {'session': 'synthetic-session-secret', 'token': 'synthetic-token-secret', 'unicode': 'Привет 🌍', 'nested': {'items': [1, True, None]}}

    def fast_kdf(self):
        # Most tests exercise genuine AES-GCM, replacing only expensive scrypt.
        return patch.object(vault, '_derive_key', side_effect=lambda password, salt: hashlib.sha256(password.encode() + salt).digest())

    def test_real_scrypt_unicode_and_exact_password_spaces(self):
        vault.validate_new_password(self.password)
        vault.save(self.path, self.payload, self.password)
        self.assertEqual(vault.load(self.path, self.password), self.payload)

    def test_randomized_ciphertext_and_no_plaintext_even_in_temp(self):
        original_replace = os.replace
        snapshots = []
        def observe(source, destination):
            content = Path(source).read_bytes()
            snapshots.append(content)
            self.assertTrue(content.startswith(vault.MAGIC))
            self.assertEqual(Path(source).stat().st_mode & 0o777, 0o600)
            self.assertFalse(any(value.encode() in content for value in self.payload.values() if isinstance(value, str)))
            return original_replace(source, destination)
        with self.fast_kdf(), patch.object(vault.os, 'replace', side_effect=observe):
            vault.save(self.path, self.payload, self.password)
            vault.save(self.path, self.payload, self.password)
        self.assertNotEqual(snapshots[0], snapshots[1])
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)

    def test_wrong_password_and_corruption_uniform_error(self):
        with self.fast_kdf():
            vault.save(self.path, self.payload, self.password)
            original = self.path.read_bytes()
            messages = []
            for password, offset in ((self.password.strip(), None), ('incorrect-password', None), (self.password, len(vault.MAGIC)), (self.password, vault.HEADER_SIZE - 1), (self.password, -1)):
                damaged = bytearray(original)
                if offset is not None:
                    damaged[offset] ^= 1
                self.path.write_bytes(damaged)
                with self.assertRaises(vault.VaultError) as error:
                    vault.load(self.path, password)
                messages.append(str(error.exception))
            self.assertEqual(len(set(messages)), 1)
            self.assertNotIn(self.password, messages[0])

    def test_malformed_version_truncated_oversize_rejected_before_kdf(self):
        self.path.parent.mkdir()
        cases = (b'', b'TGVAULT\x02' + b'x' * 100, vault.MAGIC + b'x' * 10, vault.MAGIC + b'x' * vault.MAX_FILE_SIZE)
        with patch.object(vault, '_derive_key') as derive:
            for content in cases:
                with self.subTest(length=len(content)):
                    self.path.write_bytes(content)
                    with self.assertRaises(vault.VaultError):
                        vault.load(self.path, self.password)
            derive.assert_not_called()

    def test_failed_replace_preserves_existing_and_removes_ciphertext_temp(self):
        with self.fast_kdf():
            vault.save(self.path, self.payload, self.password)
            original = self.path.read_bytes()
            with patch.object(vault.os, 'replace', side_effect=OSError('synthetic-secret in low-level failure')):
                with self.assertRaises(vault.VaultError) as error:
                    vault.save(self.path, {'changed': 'new-synthetic-secret'}, self.password)
            self.assertNotIn('synthetic-secret', str(error.exception))
            self.assertEqual(self.path.read_bytes(), original)
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])
            self.assertEqual(vault.load(self.path, self.password), self.payload)

    def test_failed_fsync_preserves_existing_vault(self):
        with self.fast_kdf():
            vault.save(self.path, self.payload, self.password)
            original = self.path.read_bytes()
            with patch.object(vault.os, 'fsync', side_effect=OSError('synthetic write failure')), patch.object(vault.os, 'replace') as replace:
                with self.assertRaises(vault.VaultError):
                    vault.save(self.path, {'changed': 'synthetic-secret'}, self.password)
                replace.assert_not_called()
            self.assertEqual(self.path.read_bytes(), original)
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_directory_fsync_failure_reports_uncertain_durability(self):
        with self.fast_kdf():
            vault.save(self.path, self.payload, self.password)
            original = self.path.read_bytes()
            source = self.base / 'synthetic-source.txt'
            source.write_text('synthetic-original-credential')
            real_fsync = os.fsync
            calls = []
            def fail_directory(fd):
                calls.append(fd)
                if len(calls) == 2:
                    raise OSError('synthetic directory fsync failure')
                real_fsync(fd)
            changed = {'changed': 'synthetic-new-credential'}
            with patch.object(vault.os, 'fsync', side_effect=fail_directory):
                with self.assertRaisesRegex(vault.VaultError, 'durability could not be confirmed') as error:
                    vault.save(self.path, changed, self.password)
            self.assertNotIn('previous vault was not replaced', str(error.exception))
            self.assertEqual(len(calls), 2)
            self.assertNotEqual(self.path.read_bytes(), original)
            self.assertEqual(vault.load(self.path, self.password), changed)
            self.assertEqual(source.read_text(), 'synthetic-original-credential')
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_payload_and_password_policy(self):
        with patch.object(vault, '_derive_key') as derive:
            for payload in ([], {'bad': object()}, {'bad': float('nan')}, {'large': 'x' * vault.MAX_FILE_SIZE}):
                with self.subTest(kind=type(payload).__name__), self.assertRaises(vault.VaultError):
                    vault.save(self.path, payload, self.password)
            derive.assert_not_called()
        with self.assertRaises(vault.VaultError):
            vault.validate_new_password('short')
        vault.validate_new_password(' twelve chars ')

    def test_new_nested_parents_private_existing_parent_unchanged(self):
        self.base.chmod(0o755)
        path = self.base / 'one/two/three/vault.enc'
        with self.fast_kdf():
            vault.save(path, {}, self.password)
        self.assertEqual(self.base.stat().st_mode & 0o777, 0o755)
        for parent in (path.parent, path.parent.parent, path.parent.parent.parent):
            self.assertEqual(parent.stat().st_mode & 0o777, 0o700)

    def test_authenticated_non_object_payload_rejected(self):
        salt = b'a' * vault.SALT_SIZE; nonce = b'b' * vault.NONCE_SIZE
        header = vault.MAGIC + salt + nonce
        self.path.parent.mkdir()
        with self.fast_kdf():
            for content in (b'[]', b'not-json'):
                ciphertext = AESGCM(vault._derive_key(self.password, salt)).encrypt(nonce, content, header)
                self.path.write_bytes(header + ciphertext)
                with self.assertRaises(vault.VaultError):
                    vault.load(self.path, self.password)


if __name__ == '__main__':
    unittest.main()

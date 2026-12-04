import base64
import errno
import hashlib
import io
import stat

from odoo.tests import BaseCase, tagged

from odoo.addons.arcigy_invoice_archive.models.invoice_archive import remote_file_name
from odoo.addons.arcigy_invoice_archive.models.storage import (
    RemoteFileExists,
    SftpStorage,
    StorageError,
    StorageNotConfigured,
    config_from_env,
    host_key_fingerprint,
)


class _Attrs:
    def __init__(self, mode):
        self.st_mode = mode


class _Handle(io.BytesIO):
    def __init__(self, sftp, path, mode):
        super().__init__(sftp.files.get(path, b"") if "r" in mode else b"")
        self.sftp, self.path, self.mode = sftp, path, mode

    def close(self):
        if "w" in self.mode and not self.closed:
            self.sftp.files[self.path] = self.getvalue()
        super().close()


class FakeSftpClient:
    """The paramiko.SFTPClient calls SftpStorage makes, with SFTP v3 rename (never replaces a file)."""

    def __init__(self):
        self.files = {}
        self.dirs = set()

    def stat(self, path):
        if path in self.dirs:
            return _Attrs(stat.S_IFDIR | 0o755)
        if path in self.files:
            return _Attrs(stat.S_IFREG | 0o644)
        raise OSError(errno.ENOENT, "No such file")

    def mkdir(self, path):
        self.dirs.add(path)

    def open(self, path, mode="r"):
        if "r" in mode and path not in self.files:
            raise OSError(errno.ENOENT, "No such file")
        return _Handle(self, path, mode)

    def rename(self, old, new):
        if new in self.files:
            raise OSError("Failure")
        self.files[new] = self.files.pop(old)

    def remove(self, path):
        self.files.pop(path, None)


@tagged("post_install", "-at_install")
class TestSftpStorage(BaseCase):
    def _storage(self, root=""):
        storage = SftpStorage({"root": root})
        storage.sftp = FakeSftpClient()
        return storage

    def test_new_file_is_written_into_created_folders_without_leftovers(self):
        storage = self._storage(root="faktury/vydane")

        storage.put_new("2026/20260003.pdf", b"%PDF-1")

        self.assertEqual(storage.sftp.files, {"faktury/vydane/2026/20260003.pdf": b"%PDF-1"})
        self.assertEqual(storage.sftp.dirs, {"faktury", "faktury/vydane", "faktury/vydane/2026"})
        self.assertEqual(storage.location("2026/20260003.pdf"), "faktury/vydane/2026/20260003.pdf")
        self.assertEqual(storage.read("2026/20260003.pdf"), b"%PDF-1")
        self.assertIsNone(storage.read("2026/missing.pdf"))

    def test_existing_file_is_never_replaced(self):
        storage = self._storage()
        storage.put_new("2026/20260003.pdf", b"first")

        with self.assertRaises(RemoteFileExists):
            storage.put_new("2026/20260003.pdf", b"second")

        self.assertEqual(storage.sftp.files, {"2026/20260003.pdf": b"first"})

    def test_replace_swaps_the_unchanged_file_without_leftovers(self):
        storage = self._storage(root="faktury/vydane")
        storage.put_new("2026/20260003.pdf", b"not sent")

        storage.replace("2026/20260003.pdf", b"issued", hashlib.sha256(b"not sent").hexdigest())

        self.assertEqual(storage.sftp.files, {"faktury/vydane/2026/20260003.pdf": b"issued"})

    def test_replace_refuses_a_file_that_changed_meanwhile(self):
        storage = self._storage()
        storage.put_new("2026/20260003.pdf", b"someone else's")

        with self.assertRaises(StorageError):
            storage.replace("2026/20260003.pdf", b"issued", hashlib.sha256(b"not sent").hexdigest())

        self.assertEqual(storage.sftp.files, {"2026/20260003.pdf": b"someone else's"})

    def test_replace_puts_the_old_file_back_when_the_swap_fails(self):
        storage = self._storage()
        storage.put_new("2026/20260003.pdf", b"not sent")
        original_rename = storage.sftp.rename

        def rename_fails_on_part(old, new):
            if old.endswith(".part"):
                raise OSError("Failure")
            return original_rename(old, new)

        storage.sftp.rename = rename_fails_on_part
        with self.assertRaises(StorageError):
            storage.replace("2026/20260003.pdf", b"issued", hashlib.sha256(b"not sent").hexdigest())

        self.assertEqual(storage.sftp.files, {"2026/20260003.pdf": b"not sent"}, "Old file back, nothing left over.")

    def test_rename_refused_because_of_a_concurrent_writer_reports_the_existing_file(self):
        storage = self._storage()
        original_open = storage.sftp.open

        def open_and_race(path, mode="r"):
            if path.endswith(".part"):
                storage.sftp.files["2026/20260003.pdf"] = b"other writer"
            return original_open(path, mode)

        storage.sftp.open = open_and_race
        with self.assertRaises(RemoteFileExists):
            storage.put_new("2026/20260003.pdf", b"mine")

        self.assertEqual(storage.sftp.files, {"2026/20260003.pdf": b"other writer"}, "The temporary file is removed.")

    def test_a_file_in_place_of_a_folder_is_an_error(self):
        storage = self._storage()
        storage.sftp.files["2026"] = b"not a folder"

        with self.assertRaises(StorageError):
            storage.put_new("2026/20260003.pdf", b"x")

    def test_configuration_comes_only_from_the_environment(self):
        with self.assertRaises(StorageNotConfigured) as missing:
            config_from_env({"ARCIGY_INVOICE_ARCHIVE_SFTP_HOST": "storagebox.example"})
        self.assertIn("ARCIGY_INVOICE_ARCHIVE_SFTP_KEY_B64", str(missing.exception))

        config = config_from_env({
            "ARCIGY_INVOICE_ARCHIVE_SFTP_HOST": "storagebox.example",
            "ARCIGY_INVOICE_ARCHIVE_SFTP_USER": "archive-user",
            "ARCIGY_INVOICE_ARCHIVE_SFTP_KEY_B64": "a2V5",
            "ARCIGY_INVOICE_ARCHIVE_SFTP_HOSTKEY_SHA256": "SHA256:Qm9ndXNGaW5nZXJwcmludEZvclRlc3RzT25seTEyMzQ",
            "ARCIGY_INVOICE_ARCHIVE_ROOT": "/skuska/",
        })
        self.assertEqual(config["port"], 23)
        self.assertEqual(config["hostkey"], "Qm9ndXNGaW5nZXJwcmludEZvclRlc3RzT25seTEyMzQ")
        self.assertEqual(config["root"], "skuska")

    def test_host_key_fingerprint_matches_ssh_keygen(self):
        key = b"\x00\x00\x00\x0bssh-ed25519" + b"\x01" * 36
        expected = base64.b64encode(hashlib.sha256(key).digest()).decode().rstrip("=")
        self.assertEqual(host_key_fingerprint(key), expected)
        self.assertNotIn("=", host_key_fingerprint(key))

    def test_remote_file_names(self):
        self.assertEqual(remote_file_name("20260003", 1), "20260003.pdf")
        self.assertEqual(remote_file_name("20260003", 2), "20260003_v2.pdf")
        self.assertEqual(remote_file_name("RINV/2026/00001", 1), "RINV-2026-00001.pdf")

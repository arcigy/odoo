"""The invoice folder on the Hetzner Storage Box, over SFTP (port 23, key only, pinned host key).

The connection is configured only in the environment of the Odoo container (CapRover app variables),
never in the database or in git:

    ARCIGY_INVOICE_ARCHIVE_SFTP_HOST            uXXXXXX.your-storagebox.de
    ARCIGY_INVOICE_ARCHIVE_SFTP_PORT            23 (default)
    ARCIGY_INVOICE_ARCHIVE_SFTP_USER            the sub-account whose home directory is the invoice folder
    ARCIGY_INVOICE_ARCHIVE_SFTP_KEY_B64         base64 of the OpenSSH private key (one line)
    ARCIGY_INVOICE_ARCHIVE_SFTP_HOSTKEY_SHA256  host key fingerprint as `ssh-keygen -lf` prints it, without "SHA256:"
    ARCIGY_INVOICE_ARCHIVE_ROOT                 folder inside the home directory, `faktury/vydane` in production

Files are written once: a new file goes to a temporary name and is renamed to its final name only when no
file of that name exists, so an archived invoice is never overwritten by accident. The one exception is
``replace``: a PDF that never reached the client gives way to its corrected version (see invoice_archive).
"""
import base64
import hashlib
import io
import os
import posixpath
import socket
import stat
import uuid

ENV_PREFIX = "ARCIGY_INVOICE_ARCHIVE_"
REQUIRED = ("SFTP_HOST", "SFTP_USER", "SFTP_KEY_B64", "SFTP_HOSTKEY_SHA256")


class StorageError(Exception):
    """The Storage Box could not be reached or refused the operation."""


class StorageNotConfigured(StorageError):
    pass


class RemoteFileExists(StorageError):
    def __init__(self, path):
        super().__init__("Súbor %s už na Storage Boxe existuje." % path)
        self.path = path


def config_from_env(environ=None):
    env = os.environ if environ is None else environ

    def get(name):
        return (env.get(ENV_PREFIX + name) or "").strip()

    missing = [ENV_PREFIX + name for name in REQUIRED if not get(name)]
    if missing:
        raise StorageNotConfigured("Storage Box nie je nastavený, chýba %s." % ", ".join(missing))
    hostkey = get("SFTP_HOSTKEY_SHA256")
    if hostkey.startswith("SHA256:"):
        hostkey = hostkey[len("SHA256:"):]
    return {
        "host": get("SFTP_HOST"),
        "port": int(get("SFTP_PORT") or 23),
        "user": get("SFTP_USER"),
        "key_b64": get("SFTP_KEY_B64"),
        "hostkey": hostkey.rstrip("="),
        "root": get("ROOT").strip("/"),
    }


def host_key_fingerprint(key_bytes):
    """SHA256 fingerprint in the form ssh-keygen prints it (base64 without padding)."""
    return base64.b64encode(hashlib.sha256(key_bytes).digest()).decode().rstrip("=")


def _load_private_key(key_b64):
    import paramiko

    text = base64.b64decode(key_b64).decode()
    errors = []
    for key_class in (paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey):
        try:
            return key_class.from_private_key(io.StringIO(text))
        except (paramiko.SSHException, ValueError) as error:
            errors.append(str(error))
    raise StorageError("Súkromný kľúč pre Storage Box sa nedá načítať (%s)." % "; ".join(errors))


class SftpStorage:
    """Write-once file store on the Storage Box. Use as a context manager; one connection per cron run."""

    def __init__(self, config, timeout=30):
        self.config = config
        self.timeout = timeout
        self._transport = None
        self.sftp = None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        self.close()

    def connect(self):
        import paramiko

        cfg = self.config
        pkey = _load_private_key(cfg["key_b64"])
        try:
            sock = socket.create_connection((cfg["host"], cfg["port"]), timeout=self.timeout)
            transport = paramiko.Transport(sock)
            transport.banner_timeout = self.timeout
            transport.handshake_timeout = self.timeout
            transport.auth_timeout = self.timeout
            self._transport = transport
            transport.start_client(timeout=self.timeout)
            fingerprint = host_key_fingerprint(transport.get_remote_server_key().asbytes())
            if fingerprint != cfg["hostkey"]:
                raise StorageError(
                    "Storage Box %s poslal iný kľúč servera (SHA256:%s), spojenie som odmietol." % (cfg["host"], fingerprint)
                )
            transport.auth_publickey(cfg["user"], pkey)
            self.sftp = paramiko.SFTPClient.from_transport(transport)
            self.sftp.get_channel().settimeout(self.timeout)
        except StorageError:
            self.close()
            raise
        except (OSError, EOFError, paramiko.SSHException) as error:
            self.close()
            raise StorageError("Storage Box %s:%s nedostupný: %s" % (cfg["host"], cfg["port"], error or type(error).__name__)) from error

    def close(self):
        for closable in (self.sftp, self._transport):
            try:
                if closable is not None:
                    closable.close()
            except Exception:  # noqa: BLE001 - closing a broken connection must not hide the real error
                pass
        self.sftp = None
        self._transport = None

    # -- paths ---------------------------------------------------------------------------------------------

    def _full(self, path):
        root = self.config.get("root")
        return posixpath.join(root, path) if root else path

    def location(self, path):
        """Where path is stored, relative to the sub-account home (shown in Odoo)."""
        return self._full(path)

    def _exists(self, full):
        try:
            self.sftp.stat(full)
            return True
        except FileNotFoundError:
            return False

    def _makedirs(self, full_dir):
        current = ""
        for part in [p for p in full_dir.split("/") if p]:
            current = posixpath.join(current, part) if current else part
            try:
                attrs = self.sftp.stat(current)
            except FileNotFoundError:
                self.sftp.mkdir(current)
                continue
            if not stat.S_ISDIR(attrs.st_mode or 0):
                raise StorageError("%s na Storage Boxe nie je priečinok." % current)

    # -- operations ----------------------------------------------------------------------------------------

    def read(self, path):
        """Content of the file, or None when it does not exist."""
        full = self._full(path)
        try:
            with self.sftp.open(full, "rb") as handle:
                return handle.read()
        except FileNotFoundError:
            return None

    def put_new(self, path, data):
        """Store data under path; raise RemoteFileExists instead of replacing an existing file."""
        full = self._full(path)
        directory, name = posixpath.split(full)
        try:
            if directory:
                self._makedirs(directory)
            if self._exists(full):
                raise RemoteFileExists(path)
            temporary = posixpath.join(directory, ".%s.%s.part" % (name, uuid.uuid4().hex))
            with self.sftp.open(temporary, "wb") as handle:
                handle.write(data)
            try:
                # SFTP rename never replaces an existing target, unlike posix-rename.
                self.sftp.rename(temporary, full)
            except OSError:
                self._remove_quietly(temporary)
                if self._exists(full):
                    raise RemoteFileExists(path) from None
                raise
            stored = self.read(path)
        except StorageError:
            raise
        except (OSError, EOFError) as error:
            raise StorageError("Zápis %s na Storage Box zlyhal: %s" % (path, error or type(error).__name__)) from error
        if stored is None or hashlib.sha256(stored).hexdigest() != hashlib.sha256(data).hexdigest():
            raise StorageError("Súbor %s na Storage Boxe sa po zápise nezhoduje s PDF v Odoo." % path)

    def replace(self, path, data, expected_sha256):
        """Replace the file at path, but only while it still holds the bytes with expected_sha256.

        Used for an invoice PDF that never reached the client: the corrected PDF takes its place. The new
        content is written next to it first; the old file is moved aside and put back if anything fails.
        """
        full = self._full(path)
        directory, name = posixpath.split(full)
        current = self.read(path)
        if current is None or hashlib.sha256(current).hexdigest() != expected_sha256:
            raise StorageError("Súbor %s na Storage Boxe sa zmenil, nenahradil som ho." % path)
        token = uuid.uuid4().hex
        temporary = posixpath.join(directory, ".%s.%s.part" % (name, token))
        aside = posixpath.join(directory, ".%s.%s.old" % (name, token))
        try:
            with self.sftp.open(temporary, "wb") as handle:
                handle.write(data)
            self.sftp.rename(full, aside)
            try:
                self.sftp.rename(temporary, full)
            except OSError:
                self.sftp.rename(aside, full)
                raise
            self._remove_quietly(aside)
            stored = self.read(path)
        except StorageError:
            raise
        except (OSError, EOFError) as error:
            self._remove_quietly(temporary)
            raise StorageError("Nahradenie %s na Storage Boxe zlyhalo: %s" % (path, error or type(error).__name__)) from error
        if stored is None or hashlib.sha256(stored).hexdigest() != hashlib.sha256(data).hexdigest():
            raise StorageError("Súbor %s na Storage Boxe sa po zápise nezhoduje s PDF v Odoo." % path)

    def _remove_quietly(self, full):
        try:
            self.sftp.remove(full)
        except OSError:
            pass

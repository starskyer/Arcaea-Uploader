"""Real SSH/SFTP wire tests against an isolated in-process server."""

from contextlib import contextmanager
import errno
from hashlib import sha256
from pathlib import Path
import os
import shlex
import socket
import threading
import time
from tempfile import TemporaryDirectory
import unittest

import paramiko

from arcaea_uploader.planner import PlanError, digest
from arcaea_uploader.settings import default_settings
from arcaea_uploader.ssh_upload import SSHUpload


class Auth(paramiko.ServerInterface):
    def __init__(self, key, *, root=None, commands=None, corrupt=False, wrong_path=False, delay=0.03):
        self.key = key
        self.root, self.commands, self.corrupt = root, commands, corrupt
        self.wrong_path = wrong_path
        self.delay = delay

    def check_auth_publickey(self, username, key):
        return paramiko.AUTH_SUCCESSFUL if username == "fixture" and key == self.key else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "publickey"

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == "session" else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_exec_request(self, channel, command):
        if self.root is None:
            return False
        # Interpret only the hash protocol in this isolated fixture, never run a shell.
        args = shlex.split(command.decode('utf-8'))
        if args[:4] != ['LC_ALL=C', 'sha256sum', '--zero', '--']:
            return False
        self.commands.append(args[4:])
        def respond():
            try:
                # Let the transport acknowledge exec before this tiny fake
                # command can finish and close its channel.
                time.sleep(self.delay)
                for name in args[4:]:
                    if name == '/dev/null':
                        content = b''
                    else:
                        path = self.root / name.lstrip('/')
                        if not path.resolve().is_relative_to(self.root):
                            raise OSError('outside fixture')
                        content = path.read_bytes()
                    value = '0' * 64 if self.corrupt and name.endswith('.part') else sha256(content).hexdigest()
                    emitted = name + '.wrong' if self.wrong_path and name != '/dev/null' else name
                    channel.sendall(value.encode() + b'  ' + emitted.encode('utf-8') + b'\0')
                channel.send_exit_status(0)
            except OSError:
                try:
                    channel.send_exit_status(1)
                except (OSError, EOFError, paramiko.SSHException):
                    pass
            finally:
                channel.close()
        threading.Thread(target=respond, daemon=True).start()
        return True


class CountingHandle(paramiko.SFTPHandle):
    def __init__(self, flags, counter):
        super().__init__(flags)
        self.counter = counter

    def read(self, offset, length):
        result = super().read(offset, length)
        if isinstance(result, bytes):
            self.counter[0] += len(result)
        return result


class Files(paramiko.SFTPServerInterface):
    def __init__(self, server, *, root, counter):
        super().__init__(server)
        self.root = root
        self.counter = counter

    def path(self, name):
        path = self.root / name.lstrip("/")
        if not path.resolve().is_relative_to(self.root):
            raise OSError(errno.EACCES, "outside fixture")
        return path

    def lstat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(self.path(path).lstat())
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    stat = lstat

    def list_folder(self, path):
        try:
            values = []
            for file in self.path(path).iterdir():
                item = paramiko.SFTPAttributes.from_stat(file.lstat())
                item.filename = file.name
                values.append(item)
            return values
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def open(self, path, flags, attr):
        try:
            fd = os.open(self.path(path), flags, 0o644)
            stream = os.fdopen(fd, "r+b" if flags & os.O_RDWR else "wb" if flags & os.O_WRONLY else "rb")
            handle = CountingHandle(flags, self.counter)
            handle.readfile = handle.writefile = stream
            return handle
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def _operate(self, action, *args):
        try:
            action(*args)
            return paramiko.SFTP_OK
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def mkdir(self, path, attr):
        return self._operate(self.path(path).mkdir)

    def rmdir(self, path):
        return self._operate(self.path(path).rmdir)

    def remove(self, path):
        return self._operate(self.path(path).unlink)

    def rename(self, old, new):
        if self.path(new).exists():
            return paramiko.SFTP_FAILURE
        return self._operate(self.path(old).rename, self.path(new))

    def posix_rename(self, old, new):
        return self._operate(self.path(old).replace, self.path(new))

    def chattr(self, path, attr):
        return paramiko.SFTP_OK


class SSHUploadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.host_key = paramiko.RSAKey.generate(2048)
        cls.client_key = paramiko.RSAKey.generate(2048)

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.remote = self.root / "remote"
        self.database = self.remote / "srv/server/latest version/database"
        self.database.mkdir(parents=True)
        self.settings = default_settings()
        self.settings["ssh"].update(host="127.0.0.1", username="fixture", server_project_root="/srv/server",
            private_key_path=str(self.root / "client.pem"), known_hosts_path=str(self.root / "known_hosts"))
        self.client_key.write_private_key_file(self.settings["ssh"]["private_key_path"])
        self.source = self.root / "song.aff"
        self.source.write_bytes(b"chart fixture")
        self.entry = {"source": str(self.source), "path": "songs/example/2.aff",
                      "sha256": digest(self.source), "existing_sha256": None}
        self.commands, self.read_bytes = [], [0]

    def tearDown(self):
        self.temp.cleanup()

    @contextmanager
    def server(self, *, trust=True, exec_hashes=False, corrupt=False, wrong_path=False, delay=0.03):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(10)
        port = listener.getsockname()[1]
        self.settings["ssh"]["port"] = port
        if trust:
            known = paramiko.HostKeys()
            known.add(f"[127.0.0.1]:{port}", self.host_key.get_name(), self.host_key)
            known.save(self.settings["ssh"]["known_hosts_path"])
        finished = threading.Event()
        active = []
        def serve():
            try:
                connection, _ = listener.accept()
                transport = paramiko.Transport(connection)
                active.append(transport)
                transport.add_server_key(self.host_key)
                transport.set_subsystem_handler("sftp", paramiko.SFTPServer, Files, root=self.remote, counter=self.read_bytes)
                transport.start_server(server=Auth(self.client_key, root=self.remote if exec_hashes else None,
                                                   commands=self.commands, corrupt=corrupt, wrong_path=wrong_path, delay=delay))
                finished.wait(15)
            except (OSError, EOFError, paramiko.SSHException):
                pass
        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        try:
            yield
        finally:
            finished.set()
            for transport in active:
                transport.close()
            listener.close()
            worker.join(timeout=5)

    def test_real_sftp_upload_space_paths_hashes_and_idempotent_retry(self):
        unrelated = self.database / "preserve.db"
        unrelated.write_bytes(b"never touch")
        with self.server(), SSHUpload(self.settings) as transport:
            transport.publish("batch", [self.entry])
            transport.publish("batch", [self.entry])
        self.assertEqual((self.database / self.entry["path"]).read_bytes(), self.source.read_bytes())
        self.assertEqual(unrelated.read_bytes(), b"never touch")
        self.assertFalse((self.database / ".arcaea-uploader.lock").exists())
        self.assertFalse(list(self.database.rglob("*.part")))

    def test_remote_snapshot_reads_only_requested_song_resources(self):
        folder = self.database / 'songs/fixture'
        folder.mkdir(parents=True)
        (folder / '2.aff').write_bytes(b'chart')
        (folder / 'base.ogg').write_bytes(b'full audio')
        (folder / 'desktop.ini').write_bytes(b'ignored')
        (self.database / 'users.db').write_bytes(b'private data')
        destination = self.root / 'snapshot'
        with self.server(exec_hashes=True), SSHUpload(self.settings) as transport:
            hashes = transport.snapshot_songs(['fixture', 'new_song'], destination)
        self.assertEqual(set(hashes), {'songs/fixture/2.aff', 'songs/fixture/base.ogg'})
        self.assertEqual((destination / 'songs/fixture/base.ogg').read_bytes(), b'full audio')
        self.assertFalse((destination / 'users.db').exists())
        self.assertFalse((destination / 'songs/fixture/desktop.ini').exists())

    def test_conflict_aborts_entire_manifest_before_any_file_upload(self):
        conflict = self.database / self.entry["path"]
        conflict.parent.mkdir(parents=True)
        conflict.write_bytes(b"remote exclusive chart")
        other = dict(self.entry, path="songs/another/2.aff")
        with self.server(), SSHUpload(self.settings) as transport:
            with self.assertRaisesRegex(PlanError, "已有不同"):
                transport.publish("batch", [other, self.entry])
        self.assertFalse((self.database / other["path"]).exists())
        self.assertEqual(conflict.read_bytes(), b"remote exclusive chart")

    def test_known_placeholder_can_be_atomically_replaced(self):
        target = self.database / self.entry["path"]
        target.parent.mkdir(parents=True)
        target.write_bytes(b"placeholder")
        entry = dict(self.entry, existing_sha256=digest(target))
        with self.server(), SSHUpload(self.settings) as transport:
            transport.publish("batch", [entry])
        self.assertEqual(target.read_bytes(), self.source.read_bytes())

    def test_server_hashing_handles_quoted_unicode_paths_without_sftp_readback(self):
        self.source.write_bytes(b'full audio fixture' * 65536)
        entry = dict(self.entry, sha256=digest(self.source), path="songs/quoted '; $() 曲目/2.aff")
        logs = []
        with self.server(exec_hashes=True), SSHUpload(self.settings) as transport:
            transport.publish('batch', [entry], on_log=lambda level, message: logs.append((level, message)))
            transport.publish('batch', [entry])
            self.assertEqual(transport._hash_backend, 'server')
        self.assertEqual((self.database / entry['path']).read_bytes(), self.source.read_bytes())
        self.assertEqual(self.read_bytes[0], 0, 'Server hashing must not download file content over SFTP')
        self.assertTrue(any('服务器端 SHA-256' in message for _, message in logs))
        self.assertTrue(any('100.0%' in message and 'KiB/s' in message for _, message in logs))
        self.assertTrue(any('核验回读 0.00 MiB' in message for _, message in logs))
        self.assertTrue(any(name.endswith(entry['path']) for group in self.commands for name in group))

    def test_pure_sftp_fallback_uses_prefetch_and_logs_its_network_cost(self):
        self.source.write_bytes(b'fixture' * 16384)
        entry = dict(self.entry, sha256=digest(self.source))
        logs, prefetches = [], []
        from unittest.mock import patch
        original = paramiko.SFTPFile.prefetch
        def prefetch(stream, *args, **kwargs):
            prefetches.append(kwargs)
            return original(stream, *args, **kwargs)
        with self.server(), SSHUpload(self.settings) as transport, patch.object(paramiko.SFTPFile, 'prefetch', prefetch):
            transport.publish('batch', [entry], on_log=lambda level, message: logs.append((level, message)))
            self.assertEqual(transport._hash_backend, 'sftp')
        self.assertEqual(self.read_bytes[0], 2 * self.source.stat().st_size,
                         'Read the uploaded temporary file and final manifest once each')
        self.assertTrue(prefetches)
        self.assertTrue(all(p['max_concurrent_requests'] == 16 for p in prefetches))
        self.assertTrue(any(level == 'warning' and '兼容核验' in message for level, message in logs))

    def test_existing_manifest_is_checked_in_bounded_batches_without_reupload(self):
        entries = [dict(self.entry, path=f'songs/existing{i}/2.aff') for i in range(35)]
        for entry in entries:
            target = self.database / entry['path']
            target.parent.mkdir(parents=True)
            target.write_bytes(self.source.read_bytes())
        logs = []
        with self.server(exec_hashes=True), SSHUpload(self.settings) as transport:
            transport.publish('batch', entries, on_log=lambda level, message: logs.append(message))
        self.assertEqual(len(self.commands), 5, 'One probe plus two batches each for preflight and final verification')
        self.assertTrue(all(len(group) <= 32 for group in self.commands))
        self.assertEqual(self.read_bytes[0], 0)
        self.assertTrue(any('上传 0 个文件' in message and '复用 35 个' in message for message in logs))

    def test_a_well_formed_digest_for_the_wrong_path_is_rejected(self):
        target = self.database / self.entry['path']
        target.parent.mkdir(parents=True)
        target.write_bytes(b'known remote file')
        entry = dict(self.entry, existing_sha256=digest(target))
        with self.server(exec_hashes=True, wrong_path=True), SSHUpload(self.settings) as transport:
            with self.assertRaisesRegex(PlanError, '文件路径或 SHA-256 无效'):
                transport.publish('batch', [entry])
            self.assertEqual(transport._hash_backend, 'server')
        self.assertEqual(target.read_bytes(), b'known remote file')
        self.assertEqual(self.read_bytes[0], 0)

    def test_a_stalled_hash_logs_waiting_and_times_out_without_sftp_fallback(self):
        target = self.database / self.entry['path']
        target.parent.mkdir(parents=True)
        target.write_bytes(self.source.read_bytes())
        logs = []
        with self.server(exec_hashes=True, delay=0.2), SSHUpload(self.settings) as transport:
            transport._hash_backend = 'server'
            transport.HASH_TIMEOUT, transport.LOG_INTERVAL = 0.06, 0.01
            transport._log = lambda level, message: logs.append(message)
            with self.assertRaisesRegex(PlanError, '超时'):
                transport._digest(transport._path(self.entry['path']))
            self.assertEqual(transport._hash_backend, 'server')
        self.assertTrue(any('等待服务器计算摘要' in message for message in logs))
        self.assertEqual(self.read_bytes[0], 0)

    def test_wrong_server_hash_stops_before_atomic_install_without_falling_back(self):
        target = self.database / self.entry['path']
        target.parent.mkdir(parents=True)
        target.write_bytes(b'known old chart')
        entry = dict(self.entry, existing_sha256=digest(target))
        with self.server(exec_hashes=True, corrupt=True), SSHUpload(self.settings) as transport:
            with self.assertRaisesRegex(PlanError, '暂存文件 SHA-256'):
                transport.publish('batch', [entry])
            self.assertEqual(transport._hash_backend, 'server')
        self.assertEqual(target.read_bytes(), b'known old chart')
        self.assertEqual(self.read_bytes[0], 0)
        self.assertFalse(list(self.database.rglob('*.part')))

    def test_remote_change_during_transfer_is_preserved(self):
        target = self.database / self.entry['path']
        target.parent.mkdir(parents=True)
        target.write_bytes(b'known old chart')
        entry = dict(self.entry, existing_sha256=digest(target))
        def edit_remote(level, message):
            if '开始传输' in message:
                target.write_bytes(b'new authoritative remote edit')
        with self.server(exec_hashes=True), SSHUpload(self.settings) as transport:
            with self.assertRaisesRegex(PlanError, '上传期间目标变化'):
                transport.publish('batch', [entry], on_log=edit_remote)
        self.assertEqual(target.read_bytes(), b'new authoritative remote edit')

    def test_final_manifest_still_detects_a_change_after_install(self):
        target = self.database / self.entry['path']
        def edit_remote(level, message):
            if '文件已就位' in message:
                target.write_bytes(b'changed after rename')
        with self.server(exec_hashes=True), SSHUpload(self.settings) as transport:
            with self.assertRaisesRegex(PlanError, '最终清单'):
                transport.publish('batch', [self.entry], on_log=edit_remote)
        self.assertEqual(target.read_bytes(), b'changed after rename')

    def test_first_connection_requires_explicit_fingerprint_acceptance(self):
        with self.server(trust=False):
            with self.assertRaisesRegex(PlanError, "未信任"):
                with SSHUpload(self.settings):
                    self.fail("must reject")
        calls = []
        with self.server(trust=False):
            with SSHUpload(self.settings, on_host_key=lambda *args: calls.append(args) or True) as transport:
                transport.publish("batch", [self.entry])
        self.assertTrue(calls[0][2].startswith("SHA256:"))
        self.assertTrue(Path(self.settings["ssh"]["known_hosts_path"]).is_file())

    def test_changed_host_key_is_never_accepted_by_unknown_key_callback(self):
        with self.server():
            hosts = paramiko.HostKeys()
            hosts.add(f"[127.0.0.1]:{self.settings['ssh']['port']}", "ssh-rsa", self.client_key)
            hosts.save(self.settings["ssh"]["known_hosts_path"])
            with self.assertRaises(paramiko.BadHostKeyException):
                with SSHUpload(self.settings, on_host_key=lambda *_: self.fail("changed key must reject")):
                    pass

    def test_missing_database_path_fails_instead_of_creating_wrong_deployment(self):
        self.settings["ssh"]["server_project_root"] = "/wrong"
        with self.server():
            with self.assertRaises(PlanError):
                with SSHUpload(self.settings):
                    pass
        self.assertFalse((self.remote / "wrong").exists())

    def test_preparation_bundle_local_install_and_real_ssh_publish_together(self):
        from test_publishing import PublishingTests
        from arcaea_uploader.publishing import publish_update
        from arcaea_uploader.server_tasks import load_task
        case = PublishingTests("test_complete_two_stage_workflow_with_final_review_preview_and_task")
        case.setUp()
        try:
            plan, batch = case.prepare()
            with self.server():
                case.settings["ssh"] = self.settings["ssh"].copy()
                result = publish_update(case.settings, case.root, batch)
            self.assertTrue(batch.exists(), "SSH upload does not finalize the workspace")
            self.assertTrue((self.database / "songs/validid/2.aff").is_file())
            self.assertEqual((self.database / "bundle/7.0.256.5.cb").read_bytes(),
                             (case.database / "bundle/7.0.256.5.cb").read_bytes())
            self.assertEqual(load_task(result["server_task_file"])["publication"]["kind"], "verified")
        finally:
            case.doCleanups()
            case.tearDown()


if __name__ == "__main__":
    unittest.main()

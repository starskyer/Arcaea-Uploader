"""Verified SFTP publication with read-only remote SHA-256 and visible progress."""

from base64 import b64encode
from contextlib import contextmanager
import errno
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
from time import monotonic, sleep
from uuid import uuid4

from .planner import PlanError, digest


def remote_database(settings):
    ssh = settings["ssh"]
    for key in ("host", "username", "server_project_root"):
        if not ssh.get(key) or any(ord(c) < 32 for c in ssh[key]):
            raise PlanError(f"请填写 SSH {key}；仅本机使用时请在配置页选择“仅本机部署”。")
    project = PurePosixPath(ssh["server_project_root"])
    relative = PurePosixPath(ssh["database_relative_path"])
    if (not project.is_absolute() or ".." in project.parts or relative.is_absolute()
            or ".." in relative.parts or not relative.parts):
        raise PlanError("远端项目须为绝对路径，database 须为项目内的相对路径。")
    return str(project / relative)


class SSHUpload:
    HASH_TIMEOUT = 120
    LOG_INTERVAL = 2
    HASH_BATCH_SIZE = 32

    def __init__(self, settings, *, on_host_key=None):
        self.settings = settings
        self.root = remote_database(settings)
        self.on_host_key = on_host_key
        self.client = self.sftp = None
        self._hash_backend = None
        self._log = lambda *_: None
        self._readback_bytes = 0
        self._connect_seconds = 0

    def __enter__(self):
        import paramiko
        ssh = self.settings["ssh"]
        known = Path(ssh["known_hosts_path"]).expanduser()
        key = Path(ssh["private_key_path"]).expanduser()
        if not ssh["known_hosts_path"] or not key.is_file():
            raise PlanError("请配置已知主机文件和有效的 SSH 私钥。")
        client = self.client = paramiko.SSHClient()
        if known.is_file():
            client.load_host_keys(str(known))
        callback = self.on_host_key

        class ConfirmKey(paramiko.MissingHostKeyPolicy):
            def missing_host_key(self, connection, hostname, server_key):
                fingerprint = "SHA256:" + b64encode(sha256(server_key.asbytes()).digest()).decode().rstrip("=")
                if callback is None or not callback(hostname, server_key.get_name(), fingerprint):
                    raise PlanError("未信任 SSH 主机密钥，未上传文件。请核对指纹或配置 known_hosts 后重试。")
                # Do not replace another process's host-key entry.
                if known.is_file():
                    connection.load_host_keys(str(known))
                current = connection.get_host_keys().lookup(hostname)
                if current and server_key.get_name() in current and current[server_key.get_name()] != server_key:
                    raise PlanError("SSH 主机密钥已变更，请人工核对。")
                connection.get_host_keys().add(hostname, server_key.get_name(), server_key)
                known.parent.mkdir(parents=True, exist_ok=True)
                connection.save_host_keys(str(known))

        client.set_missing_host_key_policy(ConfirmKey())
        try:
            started = monotonic()
            client.connect(ssh["host"], port=ssh["port"], username=ssh["username"], key_filename=str(key),
                           allow_agent=False, look_for_keys=False, timeout=20, auth_timeout=30, banner_timeout=30)
            client.get_transport().set_keepalive(30)
            self.sftp = client.open_sftp()
            self.sftp.get_channel().settimeout(120)
            # Require an existing database; do not silently create a wrong deployment.
            self._directory(self.root, create=False)
            self._connect_seconds = monotonic() - started
            return self
        except Exception:
            client.close()
            raise

    def __exit__(self, *_):
        if self.sftp:
            self.sftp.close()
        if self.client:
            self.client.close()

    def _stat(self, path):
        try:
            return self.sftp.lstat(path)
        except OSError as error:
            if error.errno == errno.ENOENT:
                return None
            raise

    def _directory(self, path, *, create=True):
        cursor = PurePosixPath("/")
        for part in PurePosixPath(path).parts[1:]:
            cursor /= part
            info = self._stat(str(cursor))
            if info is None and create:
                self.sftp.mkdir(str(cursor))
                info = self._stat(str(cursor))
            if info is None or not stat.S_ISDIR(info.st_mode):
                raise PlanError(f"远端目录不存在或包含链接：{cursor}")

    def _path(self, relative):
        path = PurePosixPath(relative)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise PlanError("上传清单路径越界。")
        return str(PurePosixPath(self.root) / path)

    def _label(self, path):
        relative = path[len(self.root) + 1:] if path.startswith(self.root + "/") else path
        return re.sub(r'\.uploader-[0-9a-f]{32}\.part$', '', relative)

    def song_hashes(self, ids, *, on_log=None):
        """Inventory supported download files, without reading unrelated server data."""
        from .import_rules import portable_id
        self._log = on_log or (lambda *_: None)
        paths = []
        for sid in sorted(set(ids)):
            if not portable_id(sid):
                raise PlanError("远端曲目 ID 无效。")
            folder = self._path("songs/" + sid)
            info = self._stat(folder)
            if info is None:
                continue
            self._directory(folder, create=False)
            for entry in self.sftp.listdir_attr(folder):
                if not re.fullmatch(r"(?:[0-4]\.aff|(?:base|[0-4])\.ogg|video_1080\.mp4)", entry.filename):
                    continue
                if not stat.S_ISREG(entry.st_mode):
                    raise PlanError(f"远端下载资源不是普通文件：{sid}/{entry.filename}")
                paths.append(folder + "/" + entry.filename)
        hashes = self._digests(paths, phase="读取远端曲目基线")
        return {path[len(self.root) + 1:]: value for path, value in hashes.items()}

    def snapshot_songs(self, ids, destination, *, on_log=None):
        """Fetch a coherent, scoped baseline for remote-only 01 or rebase."""
        before = self.song_hashes(ids, on_log=on_log)
        for relative, expected in before.items():
            target = Path(destination).joinpath(*PurePosixPath(relative).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            self._log('info', '准备远端基线：读取 ' + relative + '（仅本批曲目）。')
            self.sftp.get(self._path(relative), str(target), callback=self._progress('读取基线 / ' + relative),
                          max_concurrent_prefetch_requests=16)
            if digest(target) != expected:
                raise PlanError('读取期间远端资源发生变化，请重试 01。')
        if self.song_hashes(ids, on_log=on_log) != before:
            raise PlanError('读取期间远端曲目清单发生变化，请重试 01。')
        return before

    def _command(self, command, *, timeout, context):
        """Only callers constructing the fixed sha256sum commands use this channel."""
        stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout)
        channel = stdout.channel
        data, errors = bytearray(), bytearray()
        started = last_log = monotonic()
        try:
            stdin.close()
            while True:
                if channel.recv_ready():
                    data.extend(channel.recv(65536))
                if channel.recv_stderr_ready():
                    errors.extend(channel.recv_stderr(65536))
                if len(data) > 1024 * 1024 or len(errors) > 65536:
                    raise PlanError('服务器摘要响应过大，停止核验。')
                if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                    break
                now = monotonic()
                if now - started >= timeout:
                    raise PlanError(f'{context}超时（{timeout} 秒）；尚未确认核验结果。')
                if now - last_log >= self.LOG_INTERVAL:
                    self._log('info', f'{context}：等待服务器计算摘要，已用 {now-started:.1f} 秒；不回传文件内容。')
                    last_log = now
                sleep(0.02)
            status = channel.recv_exit_status()
            # A closed/disconnected channel without an exit status is not success.
            if status < 0:
                raise PlanError(f'{context}连接中断，未收到完整结果。')
            return bytes(data), bytes(errors), status
        finally:
            channel.close()

    def _choose_hash_backend(self):
        if self._hash_backend is not None:
            return
        import paramiko
        try:
            output, _, status = self._command('LC_ALL=C sha256sum --zero -- /dev/null',
                timeout=15, context='核验能力检测')
            available = status == 0 and output == (sha256(b'').hexdigest() + '  /dev/null\0').encode()
        except (OSError, paramiko.SSHException, PlanError):
            transport = self.client.get_transport()
            if transport is None or not transport.is_active():
                raise PlanError('SSH 连接已断开，不能继续核验。') from None
            available = False
        self._hash_backend = 'server' if available else 'sftp'
        if available:
            self._log('info', '核验方式：服务器端 SHA-256，仅回传摘要，不下载文件内容。')
        else:
            self._log('warning', '服务器未提供可用的 SHA-256 命令，使用 SFTP 兼容核验；'
                      '需要下载文件内容，已启用最多 16 个并发预取请求。')

    def _progress(self, label):
        started = monotonic()
        last = [started]
        def report(done, expected):
            now = monotonic()
            if done != expected and now - last[0] < self.LOG_INTERVAL:
                return
            elapsed = max(now - started, 0.001)
            speed = done / elapsed
            percent = 100 * done / expected if expected else 100
            eta = (expected - done) / speed if speed else 0
            self._log('info', f'{label}：{done/1048576:.2f}/{expected/1048576:.2f} MiB '
                      f'({percent:.1f}%)，平均 {speed/1024:.1f} KiB/s，'
                      f'已用 {elapsed:.1f} 秒，预计剩余 {eta:.0f} 秒。')
            last[0] = now
        return report

    def _sftp_digest(self, path, info, phase):
        self._log('info', f'{phase}：SFTP 回读 {self._label(path)}，{info.st_size/1048576:.2f} MiB。')
        progress = self._progress(phase + ' / ' + self._label(path))
        value, size = sha256(), 0
        with self.sftp.open(path, 'rb') as stream:
            stream.prefetch(file_size=info.st_size, max_concurrent_requests=16)
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                value.update(block)
                size += len(block)
                self._readback_bytes += len(block)
                progress(size, info.st_size)
        if size != info.st_size:
            raise PlanError(f'核验期间远端文件大小变化：{self._label(path)}')
        return value.hexdigest()

    def _digests(self, paths, *, phase):
        paths = list(dict.fromkeys(paths))
        result, present = {}, []
        started = monotonic()
        self._log('info', f'{phase}：开始检查 {len(paths)} 个远端文件。')
        last_stat = started
        for number, path in enumerate(paths, 1):
            if not path.startswith(self.root + '/') or '..' in PurePosixPath(path).parts:
                raise PlanError('远端核验路径越界。')
            now = monotonic()
            if number == 1 or now - last_stat >= self.LOG_INTERVAL:
                self._log('info', f'{phase} [{number}/{len(paths)}] 检查文件状态：{self._label(path)}')
                last_stat = now
            info = self._stat(path)
            if info is None:
                result[path] = None
            elif not stat.S_ISREG(info.st_mode):
                raise PlanError(f'远端目标不是普通文件：{self._label(path)}')
            else:
                present.append((path, info))
        if present:
            self._choose_hash_backend()
        if self._hash_backend == 'server':
            for offset in range(0, len(present), self.HASH_BATCH_SIZE):
                group = present[offset:offset + self.HASH_BATCH_SIZE]
                context = f'{phase} [{offset+1}–{offset+len(group)}/{len(present)}]'
                self._log('info', context + '：服务器计算 ' + self._label(group[0][0]) +
                          (f' 等 {len(group)} 个文件' if len(group) > 1 else '') + '。')
                command = 'LC_ALL=C sha256sum --zero -- ' + ' '.join(shlex.quote(p) for p, _ in group)
                output, errors, status = self._command(command, timeout=self.HASH_TIMEOUT, context=context)
                records = output.split(b'\0')
                if status != 0:
                    detail = errors.decode('utf-8', errors='replace').strip()[:300]
                    raise PlanError(f'{context}失败（退出码 {status}）：{detail or "服务器未返回原因"}')
                if records[-1] != b'' or len(records) != len(group) + 1:
                    raise PlanError(f'{context}失败或响应不完整；不采用该核验结果。')
                for number, (record, (path, _)) in enumerate(zip(records[:-1], group), offset + 1):
                    if (not re.fullmatch(b'[0-9a-f]{64}', record[:64]) or record[64:66] != b'  '
                            or record[66:] != path.encode('utf-8')):
                        raise PlanError(f'{context}返回的文件路径或 SHA-256 无效。')
                    result[path] = record[:64].decode('ascii')
                    self._log('info', f'{phase} [{number}/{len(present)}] 摘要完成：{self._label(path)}')
        else:
            for path, info in present:
                result[path] = self._sftp_digest(path, info, phase)
        self._log('info', f'{phase}完成：已有 {len(present)} 个，未存在 {len(paths)-len(present)} 个，'
                  f'耗时 {monotonic()-started:.1f} 秒。')
        return result

    def _digest(self, path, *, phase='远端核验'):
        return self._digests([path], phase=phase)[path]

    @contextmanager
    def _lock(self, batch_id):
        path = self.root + "/.arcaea-uploader.lock"
        try:
            self.sftp.mkdir(path)
        except OSError:
            raise PlanError("远端存在上传锁。若上一任务已中断，请核实没有其他上传进程，再手动删除 database/.arcaea-uploader.lock。") from None
        try:
            with self.sftp.open(path + "/owner", "w") as stream:
                stream.write(batch_id + "\n")
            yield
        finally:
            # A dropped connection intentionally leaves a visible lock.
            self.sftp.remove(path + "/owner")
            self.sftp.rmdir(path)

    def publish(self, batch_id, entries, *, on_log=None):
        log = self._log = on_log or (lambda *_: None)
        entries = list(entries)
        started, uploaded, reused, sent_bytes = monotonic(), 0, 0, 0
        readback_before = self._readback_bytes
        log('info', f'SSH 直连会话已建立（不读取 HTTP 系统代理配置），连接耗时 {self._connect_seconds:.1f} 秒。')
        log('info', f'02 远端处理开始：清单 {len(entries)} 个文件；先核验，匹配的远端文件直接复用。')
        # The caller orders charts/audio first, CB next, bundle JSON last.
        with self._lock(batch_id):
            last_directory = monotonic()
            for number, entry in enumerate(entries, 1):
                now = monotonic()
                if number == 1 or now - last_directory >= self.LOG_INTERVAL:
                    log('info', f'目录检查 [{number}/{len(entries)}]：{entry["path"]}')
                    last_directory = now
                target = self._path(entry["path"])
                self._directory(str(PurePosixPath(target).parent))
            preflight = self._digests([self._path(e['path']) for e in entries], phase='上传前核验')
            for entry in entries:
                current = preflight[self._path(entry['path'])]
                if current not in {None, entry.get("existing_sha256"), entry["sha256"]}:
                    raise PlanError(f"远端已有不同资源，保留并停止：{entry['path']}")
            for number, entry in enumerate(entries, 1):
                source, target = Path(entry["source"]), self._path(entry["path"])
                if digest(source) != entry["sha256"]:
                    raise PlanError("上传源文件发生变化，停止上传。")
                if preflight[target] == entry["sha256"]:
                    log("info", f"远端核验一致，复用 {entry['path']}")
                    reused += 1
                    continue
                temporary = target + ".uploader-" + uuid4().hex + ".part"
                try:
                    size, transfer_started = source.stat().st_size, monotonic()
                    label = f'上传 [{number}/{len(entries)}] {entry["path"]}'
                    log('info', f'{label}：开始传输，{size/1048576:.2f} MiB。')
                    self.sftp.put(str(source), temporary, confirm=True, callback=self._progress(label))
                    log('info', f'{label}：传输结束，耗时 {monotonic()-transfer_started:.1f} 秒；开始核验暂存文件。')
                    self.sftp.chmod(temporary, 0o644)
                    if self._digest(temporary, phase='上传后暂存核验') != entry["sha256"]:
                        raise PlanError("远端暂存文件 SHA-256 不一致。")
                    current = self._digest(target, phase='覆盖前冲突检查')
                    if current not in {None, entry.get("existing_sha256"), entry["sha256"]}:
                        raise PlanError(f"上传期间目标变化：{entry['path']}")
                    if current is None:
                        self.sftp.rename(temporary, target)
                    else:
                        # OpenSSH POSIX rename replaces atomically, never remove first.
                        self.sftp.posix_rename(temporary, target)
                    # Atomic rename preserves the verified bytes; the final
                    # manifest check below also detects later modifications.
                    uploaded += 1
                    sent_bytes += size
                    log("info", f"文件已就位，等待最终清单核验：{entry['path']}")
                finally:
                    if self._stat(temporary) is not None:
                        self.sftp.remove(temporary)
            # Verify the entire manifest again before issuing a receipt.
            final = self._digests([self._path(e['path']) for e in entries], phase='最终清单核验')
            for entry in entries:
                if final[self._path(entry["path"])] != entry["sha256"]:
                    raise PlanError("远端最终清单核验失败，保留批次。")
        log('info', f'02 远端处理完成：上传 {uploaded} 个文件 / {sent_bytes/1048576:.2f} MiB，'
            f'复用 {reused} 个；核验回读 {(self._readback_bytes-readback_before)/1048576:.2f} MiB，'
            f'总耗时 {monotonic()-started:.1f} 秒。')

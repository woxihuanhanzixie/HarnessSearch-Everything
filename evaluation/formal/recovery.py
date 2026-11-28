"""崩溃恢复的文件提交点、Windows 互斥与运行期资源。"""

import atexit
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import time
from uuid import uuid4


def now():
    return datetime.now(timezone.utc).isoformat()


def read(path):
    return json.loads(path.read_text('utf8'))


def atomic_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name('.' + path.name + '.' + uuid4().hex + '.tmp')
    with temp.open('xb') as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
    # Windows readers can briefly hold the old destination without FILE_SHARE_DELETE.
    for retry in range(21):
        try:
            os.replace(temp, path)
            break
        except PermissionError:
            if retry == 20:
                raise
            time.sleep(.01)


def write(path, obj):
    atomic_bytes(path, (json.dumps(obj, ensure_ascii=False, indent=2) + '\n').encode())


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def save(private, state):
    state['updated_at'] = now()
    write(private / 'state.json', state)


BEGIN = b'<!-- HARNESSSEARCH-EXPERIMENT BEGIN -->'
END = b'<!-- HARNESSSEARCH-EXPERIMENT END -->'


class GlobalGuard:
    def __init__(self, path, private, state):
        self.path, self.private, self.state = path, private, state
        self.backup = private / 'AGENTS.md.backup'
        self.info = state.setdefault('global_guard', {})
        if self.info.get('path', str(path)) != str(path):
            raise ValueError('全局文件路径与 state.json 不一致')

    def verify(self):
        digest = sha(self.path)
        if digest != self.info['original_sha256']:
            raise RuntimeError('全局 AGENTS.md SHA-256 不一致，已停止。请核对原件和备份。')
        return digest

    def recover(self):
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            if not self.info.get('modified'):
                raise
            data = b''
        marked = BEGIN in data or END in data
        if self.info.get('modified') or marked:
            digest = self.info.get('original_sha256')
            if not self.backup.is_file() or sha(self.backup) != digest:
                raise RuntimeError('无法恢复全局 AGENTS.md：缺少匹配的备份或 SHA-256 校验失败。')
            original = self.backup.read_bytes()
            # 允许追加或恢复期间被强杀产生的前缀，遇到并发人工编辑保留现场。
            suffix = self.info.get('suffix', '').encode()
            tail = data[len(original):].replace(b'\r\n', b'\n') if data.startswith(original) else b''
            # 标志或注入元数据丢失时，只接受完整、独占文件尾部的实验块。
            marked_tail = (tail.lstrip(b'\n').startswith(BEGIN + b'\n')
                           and tail.rstrip(b'\n').endswith(b'\n' + END)
                           and tail.count(BEGIN) == tail.count(END) == 1)
            if not ((original + suffix).startswith(data) or (not suffix and marked_tail)):
                raise RuntimeError('全局 AGENTS.md 有实验之外的改动，停止覆盖。请对照备份人工核对。')
            if data != original or not self.path.exists():
                with self.path.open('wb') as out:
                    out.write(original)
                    out.flush()
                    os.fsync(out.fileno())
            self.verify()
            self.info['modified'] = False
            save(self.private, self.state)
        elif 'original_sha256' not in self.info:
            self.info.update(path=str(self.path), original_sha256=sha(self.path), modified=False)
            save(self.private, self.state)
        return self.verify()

    @contextmanager
    def injected(self, convention):
        self.recover()
        original = self.path.read_bytes()
        atomic_bytes(self.backup, original)
        if sha(self.backup) != self.info['original_sha256']:
            raise RuntimeError('全局 AGENTS.md 备份校验失败')
        nl = b'\r\n' if b'\r\n' in original else b'\n'
        block = nl.join((b'', BEGIN, convention.encode(), END, b''))
        self.info.update(modified=True, suffix=block.decode())
        save(self.private, self.state)
        atexit.register(self.recover)
        try:
            self.verify()
            with self.path.open('ab') as out:
                out.write(block)
                out.flush()
                os.fsync(out.fileno())
            if self.path.read_bytes() != original + block:
                raise RuntimeError('全局 AGENTS.md 注入后校验失败')
            yield
        finally:
            try:
                self.recover()
            finally:
                atexit.unregister(self.recover)


class Busy(RuntimeError):
    pass


def kernel():
    return ctypes.WinDLL('kernel32', use_last_error=True)


def process_stamp(pid):
    """存活进程的创建时间可区别重启后复用的 PID。"""
    api = kernel()
    api.OpenProcess.restype = wintypes.HANDLE
    handle = api.OpenProcess(0x101000, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER: PID no longer exists
            return None
        raise ctypes.WinError(error)
    h = wintypes.HANDLE(handle)
    try:
        if api.WaitForSingleObject(h, 0) == 0:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not api.GetProcessTimes(h, *(ctypes.byref(t) for t in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime
    finally:
        api.CloseHandle(h)


def live_owner(private):
    try:
        owner = read(private / 'run.lock')
    except FileNotFoundError:
        return None
    stamp = process_stamp(owner['pid'])
    if stamp is not None and owner.get('created', stamp) == stamp:
        return owner['pid']
    return None


@contextmanager
def mutex(path):
    """命名内核互斥量负责所有权，PID 文件只作记录，崩溃后可安全接管。"""
    key = hashlib.sha256(os.path.normcase(str(path.resolve())).encode()).hexdigest()
    api = kernel()
    api.CreateMutexW.restype = wintypes.HANDLE
    handle = api.CreateMutexW(None, False, 'Global\\HarnessSearch-' + key)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    h = wintypes.HANDLE(handle)
    try:
        result = api.WaitForSingleObject(h, 0)
        if result == 258:
            raise Busy(f'已有运行进程占用 {path.name}')
        if result not in (0, 128):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            api.ReleaseMutex(h)
    finally:
        api.CloseHandle(h)


@contextmanager
def ownership(private, global_file, worker=True):
    with mutex(global_file), mutex(private):
        lock = private / 'run.lock'
        if pid := live_owner(private):
            raise Busy(f'实验锁由存活进程 PID {pid} 持有')
        if worker:
            write(lock, dict(pid=os.getpid(), created=process_stamp(os.getpid()), started_at=now()))
        try:
            yield
        finally:
            lock.unlink(missing_ok=True)


@contextmanager
def awake():
    api = kernel()
    if not api.SetThreadExecutionState(0x80000001):
        raise OSError('SetThreadExecutionState 失败')
    try:
        yield
    finally:
        if not api.SetThreadExecutionState(0x80000000):
            raise OSError('解除系统唤醒请求失败')


@contextmanager
def interrupts():
    def stop(signum, frame):
        raise KeyboardInterrupt(f'signal {signum}')
    old = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGBREAK):
            old[sig] = signal.signal(sig, stop)
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def contain_children():
    """让整个工作进程加入随句柄关闭而终止的 Job。硬杀父进程也会关闭客户端和 MCP。"""
    class Basic(ctypes.Structure):
        _fields_ = [('per_process', ctypes.c_longlong), ('per_job', ctypes.c_longlong),
                    ('flags', wintypes.DWORD), ('min_ws', ctypes.c_size_t), ('max_ws', ctypes.c_size_t),
                    ('active', wintypes.DWORD), ('affinity', ctypes.c_size_t),
                    ('priority', wintypes.DWORD), ('scheduling', wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [('basic', Basic), ('io', ctypes.c_ulonglong * 6), ('memory', ctypes.c_size_t * 4)]

    api = kernel()
    api.CreateJobObjectW.restype = wintypes.HANDLE
    handle = api.CreateJobObjectW(None, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    job = wintypes.HANDLE(handle)
    limits = Extended()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (api.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and api.AssignProcessToJobObject(job, wintypes.HANDLE(-1))):
        error = ctypes.get_last_error()
        api.CloseHandle(job)
        raise ctypes.WinError(error)
    # 成功时必须让系统在本进程退出时关闭唯一句柄。

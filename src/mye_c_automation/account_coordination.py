"""Process-owned account locks; kernel release handles crashes, across job roots."""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import hashlib
import os
from pathlib import Path
import time

from mye_c_automation.paths import data_root

_execution_roots = ContextVar('execution_roots', default=None)


@contextmanager
def execution_scope(root):
    # Older scheduled entries used the startup root, even with --data-root.
    roots = tuple(dict.fromkeys((Path(root).resolve(), data_root().resolve())))
    token = _execution_roots.set(roots)
    try:
        yield
    finally:
        _execution_roots.reset(token)


def execution_roots():
    return _execution_roots.get() or (data_root(),)


@contextmanager
def account_lock(account,directory=None,timeout=30):
    directories = [Path(directory)] if directory is not None else sorted(
        root / 'ledger' / 'execution_locks' for root in execution_roots())
    with ExitStack() as locks:
        for lock_directory in directories:
            locks.enter_context(_lock_in(account, lock_directory, timeout))
        yield


@contextmanager
def _lock_in(account, directory, timeout):
    directory.mkdir(parents=True, exist_ok=True)
    path=directory/(hashlib.sha256(str(account).encode()).hexdigest()+'.lock')
    # Never unlink a lock file: a queued handle must continue to refer to the same inode.
    with path.open('a+b') as stream:
        deadline=time.monotonic()+timeout
        while True:
            try:
                stream.seek(0)
                if os.name=='nt':
                    import msvcrt
                    msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except (OSError,BlockingIOError):
                if time.monotonic()>=deadline:raise TimeoutError('ACCOUNT_LOCK_TIMEOUT')
                time.sleep(.05)
        try:
            # Windows can lock a byte beyond EOF. Initialize only while owning that byte.
            stream.seek(0,os.SEEK_END)
            if stream.tell()==0:stream.write(b'0');stream.flush()
            yield
        finally:
            stream.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(stream.fileno(),msvcrt.LK_UNLCK,1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(),fcntl.LOCK_UN)

def account_key(writer,root):
    if callable(getattr(type(writer),'account_fingerprint',None)):
        return writer.account_fingerprint()
    explicit=getattr(writer,'coordination_key',None)
    if isinstance(explicit,str) and explicit:return explicit
    return 'local-root:'+str(Path(root).resolve())

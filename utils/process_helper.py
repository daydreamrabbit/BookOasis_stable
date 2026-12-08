"""Identify scanner processes by their Python entry point and installation directory."""
import os
import re
import sys

import psutil

from utils.env_compat import env


_APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PYTHON = re.compile(r'(?:pythonw?|pypy)(?:\d+(?:\.\d+)*)?t?(?:\.exe)?', re.IGNORECASE)
_PROCESS_GONE = (psutil.NoSuchProcess, psutil.AccessDenied, OSError)


def should_enable_embedded_scanner_worker():
    """Use the same worker ownership policy at startup and queue recovery."""
    raw = env('ENABLE_EMBEDDED_WORKER', '').strip().lower()
    if raw in ('1', 'true', 'yes', 'on'):
        return True
    if raw in ('0', 'false', 'no', 'off'):
        return False
    return not os.path.exists('/.dockerenv')


def _python_script(args):
    """Return the interpreter's script argument. A later argument may be arbitrary user data."""
    args = iter(args[1:])
    for arg in args:
        if arg == '--':
            return next(args, None)
        if arg in ('-W', '-X', '--check-hash-based-pycs'):
            next(args, None)
        elif arg.startswith(('-W', '-X')) or re.fullmatch(r'-[bBdEiIOPqRsSuvx]+', arg):
            continue
        elif arg.startswith('-'):
            return None
        else:
            return arg
    return None


def _is_scanner(process, script_name):
    try:
        if not _PYTHON.fullmatch(os.path.basename(process.exe())):
            return False
        entry = _python_script(process.cmdline())
        if not entry or os.path.normcase(os.path.basename(entry)) != os.path.normcase(script_name):
            return False
        cwd = process.cwd()
        if not os.path.samefile(cwd, _APP_DIR):
            return False
        # A host PID namespace may expose another container with the same '/app' pathname.
        if sys.platform.startswith('linux') and not os.path.samefile(
                f'/proc/{process.pid}/ns/mnt', '/proc/self/ns/mnt'):
            return False
        return os.path.samefile(os.path.join(cwd, entry), os.path.join(_APP_DIR, 'tools', script_name))
    except _PROCESS_GONE + (ValueError,):
        return False


def is_scanner_worker_pid_alive(pid):
    """A PID recorded by the queue must still belong to this installation's scanner."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        return _is_scanner(psutil.Process(pid), 'scanner_worker.py')
    except _PROCESS_GONE:
        return False


def is_scanner_worker_running_os():
    return any(_is_scanner(process, 'scanner_worker.py') for process in psutil.process_iter())


def stop_owned_scanners(worker):
    """Signal just this server's worker and lazy descendants, using PID/creation-time handles."""
    root = psutil.Process()
    try:
        descendants = root.children(recursive=True)
    except _PROCESS_GONE:
        return
    worker_pid = worker.pid if worker is not None and worker.poll() is None else None
    targets = []
    for child in descendants:
        try:
            own_worker = child.pid == worker_pid and child.ppid() == root.pid
            if _is_scanner(child, 'lazy_scanner.py') or (own_worker and _is_scanner(child, 'scanner_worker.py')):
                targets.append(child)
        except _PROCESS_GONE:
            continue

    _stop_processes(targets, timeout=5)


def _stop_processes(targets, timeout, force=False):
    # psutil retains creation time and checks PID reuse on terminate/kill.
    signalled = []
    for child in targets:
        try:
            if child.is_running():
                child.terminate()
                signalled.append(child)
        except _PROCESS_GONE:
            continue
    if signalled:
        _, remaining = psutil.wait_procs(signalled, timeout=timeout)
        if force:
            for child in remaining:
                try:
                    child.kill()
                except _PROCESS_GONE:
                    continue
            psutil.wait_procs(remaining, timeout=2)


def _supervised_child(parent, token):
    # The Linux entrypoint records /proc stat field 22 when it starts each job.
    if not re.fullmatch(r'[1-9][0-9]*:[0-9]+', token):
        return None
    pid, start = token.split(':')
    try:
        child = psutil.Process(int(pid))
        with open(f'/proc/{pid}/stat', encoding='utf8', errors='replace') as stat:
            fields = stat.read().rsplit(') ', 1)[1].split()
        if fields[19] == start and child.ppid() == parent.pid and child.is_running():
            return child
    except _PROCESS_GONE + (IndexError, ValueError):
        pass
    return None


def _container_scanner_kind(child):
    # Docker root often lacks CAP_SYS_PTRACE for /proc/exe, cwd and mount
    # namespaces of a PUID worker. Inspect as that service user, then restore
    # root before sending signals. Only the single-threaded PID-1 helper calls this.
    caller_uid, caller_gid = os.geteuid(), os.getegid()
    try:
        service_uid, service_gid = child.uids().effective, child.gids().effective
        try:
            if caller_uid == 0:
                if service_gid != caller_gid:
                    os.setegid(service_gid)
                if service_uid != caller_uid:
                    os.seteuid(service_uid)
            for script in ('scanner_worker.py', 'lazy_scanner.py'):
                if _is_scanner(child, script):
                    return script
        finally:
            if os.geteuid() != caller_uid:
                os.seteuid(caller_uid)
            if os.getegid() != caller_gid:
                os.setegid(caller_gid)
    except _PROCESS_GONE:
        pass
    return None


def _container_shutdown(watchdog_token, web_token):
    parent = psutil.Process(os.getppid())
    watchdog = _supervised_child(parent, watchdog_token)
    web = _supervised_child(parent, web_token)
    # Freeze the restart loop while the complete process tree is still attached.
    if watchdog:
        try:
            watchdog.suspend()
        except psutil.NoSuchProcess:
            watchdog = None
    try:
        workers, lazy = [], []
        for job in (watchdog, web):
            if job is None:
                continue
            try:
                children = job.children(recursive=True)
            except psutil.NoSuchProcess:
                continue
            for child in children:
                kind = _container_scanner_kind(child)
                if kind == 'scanner_worker.py':
                    workers.append(child)
                elif kind == 'lazy_scanner.py':
                    lazy.append(child)
    finally:
        if watchdog:
            try:
                watchdog.terminate()
            except psutil.NoSuchProcess:
                pass
            finally:
                try:
                    watchdog.resume()
                except psutil.NoSuchProcess:
                    pass
    _stop_processes(workers + lazy, timeout=15, force=True)
    if web is not None:
        # The shipped Gunicorn command can spend 15 seconds draining requests.
        _stop_processes([web], timeout=20, force=True)


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('Expected the scanner supervisor and web process identity tokens')
    _container_shutdown(*sys.argv[1:])

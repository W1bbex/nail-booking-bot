import os
from pathlib import Path

from core.lock import SingleInstanceLock


def test_lock_acquire_and_release(tmp_path: Path):
    lock_file = tmp_path / "test.lock"
    lock = SingleInstanceLock(lock_path=lock_file)

    assert lock.acquire() is True
    assert lock_file.exists()
    assert lock_file.read_text(encoding="utf-8").strip() == str(os.getpid())

    # Second acquire with same running PID (simulating another process with active PID)
    lock2 = SingleInstanceLock(lock_path=lock_file)
    assert lock2.acquire() is False

    # Release first lock; shared lock file stays on disk and becomes immediately acquirable
    lock.release()
    assert lock_file.exists()
    assert lock2.acquire() is True
    lock2.release()


def test_lock_stale_pid_recovery(tmp_path: Path):
    lock_file = tmp_path / "stale.lock"
    # Write a non-existent dead PID (e.g. 99999999)
    lock_file.write_text("99999999", encoding="utf-8")

    lock = SingleInstanceLock(lock_path=lock_file)
    # Stale lock must be detected as dead and successfully overtaken atomically
    assert lock.acquire() is True
    assert lock_file.read_text(encoding="utf-8").strip() == str(os.getpid())
    lock.release()
    assert lock_file.exists()


def test_lock_does_not_release_others(tmp_path: Path):
    lock_file = tmp_path / "other.lock"
    lock = SingleInstanceLock(lock_path=lock_file)
    assert lock.acquire() is True

    # Simulate another PID having taken the lock
    lock_file.write_text("12345", encoding="utf-8")
    lock.release()

    # The file should still exist with 12345 because it didn't belong to current PID
    assert lock_file.exists()
    assert lock_file.read_text(encoding="utf-8").strip() == "12345"
    lock_file.unlink()


def test_lock_stale_pid_concurrent_acquire_only_one_wins(tmp_path: Path):
    import threading

    lock_file = tmp_path / "stale_race.lock"
    lock_file.write_text("99999999", encoding="utf-8")

    workers = 4
    barrier = threading.Barrier(workers)
    locks = [SingleInstanceLock(lock_path=lock_file) for _ in range(workers)]
    results = [False] * workers

    def _run(idx: int) -> None:
        barrier.wait(timeout=5)
        results[idx] = locks[idx].acquire()

    threads = [threading.Thread(target=_run, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    try:
        assert results.count(True) == 1
        assert results.count(False) == workers - 1
    finally:
        for lock_obj in locks:
            lock_obj.release()


def test_single_instance_lock_pid_check():
    current_pid = os.getpid()
    assert SingleInstanceLock._is_pid_running(current_pid) is True
    assert SingleInstanceLock._is_pid_running(0) is False
    assert SingleInstanceLock._is_pid_running(-1) is False


def test_single_instance_lock_windows_process_alive_check():
    assert SingleInstanceLock._is_pid_running(os.getpid()) is True
    assert SingleInstanceLock._is_pid_running(99999999) is False
    assert SingleInstanceLock._is_pid_running(0) is False
    assert SingleInstanceLock._is_pid_running(-5) is False


def test_lock_acquire_is_idempotent_and_unacquired_release_is_noop(tmp_path: Path):
    lock_file = tmp_path / "idem.lock"
    lock = SingleInstanceLock(lock_path=lock_file)
    lock.release()
    assert lock.acquire() is True
    assert lock.acquire() is True
    lock.release()
    assert lock_file.exists()


def test_lock_retries_transient_permission_error_and_handles_open_failure(tmp_path: Path, monkeypatch):
    import core.lock as lock_mod

    lock_file = tmp_path / "retry.lock"
    real_open = os.open
    calls = {"n": 0}

    def _flaky_open(path: str, flags: int, mode: int = 0o777) -> int:
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("transient sharing violation")
        return real_open(path, flags, mode)

    monkeypatch.setattr(lock_mod.os, "open", _flaky_open)
    monkeypatch.setattr(lock_mod.time, "sleep", lambda _s: None)
    lock = SingleInstanceLock(lock_path=lock_file)
    assert lock.acquire() is True
    assert calls["n"] == 2
    lock.release()

    def _broken_open(_path: str, _flags: int, _mode: int = 0o777) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(lock_mod.os, "open", _broken_open)
    broken = SingleInstanceLock(lock_path=tmp_path / "broken.lock")
    assert broken.acquire() is False


def test_lock_release_without_fd_checks_disk_pid_and_handles_missing_file(tmp_path: Path):
    lock_file = tmp_path / "disk.lock"
    lock_file.write_text(str(os.getpid()), encoding="utf-8")
    lock = SingleInstanceLock(lock_path=lock_file)
    lock._acquired = True
    lock.release()
    assert lock_file.exists()

    lock._acquired = True
    lock.release()


def test_lock_acquire_cleans_up_fd_if_pid_write_fails(tmp_path: Path, monkeypatch):
    import core.lock as lock_mod

    lock_file = tmp_path / "fail_write.lock"
    lock = SingleInstanceLock(lock_path=lock_file)

    def _boom(_fd: int, _pid: int) -> None:
        raise OSError("write failed")

    monkeypatch.setattr(lock, "_record_current_pid", _boom)
    monkeypatch.setattr(lock_mod, "_unlock_fd", lambda _fd: None)
    assert lock.acquire() is False
    assert lock._fd is None


def test_lock_release_preserves_shared_lockfile_for_os_lock_safety(tmp_path: Path):
    lock_file = tmp_path / "shared.lock"
    lock1 = SingleInstanceLock(lock_path=lock_file)
    assert lock1.acquire() is True
    stat_before = lock_file.stat()
    lock1.release()
    assert lock_file.exists()
    stat_after = lock_file.stat()
    assert stat_after.st_ino == stat_before.st_ino

    # Next owner immediately acquires the same OS-locked inode cleanly
    lock2 = SingleInstanceLock(lock_path=lock_file)
    assert lock2.acquire() is True
    lock2.release()


def test_lock_two_subprocesses_never_overlap(tmp_path: Path):
    import subprocess
    import sys

    lock_file = tmp_path / "mp.lock"
    active_dir = tmp_path / "active"
    active_dir.mkdir()
    worker_code = (
        "import os, sys, time; from pathlib import Path; "
        "from core.lock import SingleInstanceLock; "
        "lock = SingleInstanceLock(Path(sys.argv[1])); "
        "active = Path(sys.argv[2]); "
        "pid = str(os.getpid()); "
        "acquired_any = False\n"
        "for _ in range(15):\n"
        "    if lock.acquire():\n"
        "        acquired_any = True\n"
        "        marker = active / pid\n"
        "        peers = [p.name for p in active.iterdir()]\n"
        "        if peers:\n"
        "            lock.release(); sys.exit(99)\n"
        "        marker.write_text(pid, encoding='utf-8')\n"
        "        time.sleep(0.03)\n"
        "        marker.unlink(missing_ok=True)\n"
        "        lock.release()\n"
        "    time.sleep(0.01)\n"
        "sys.exit(0 if acquired_any else 2)\n"
    )
    root = Path(__file__).resolve().parent.parent
    procs = [
        subprocess.Popen([sys.executable, "-c", worker_code, str(lock_file), str(active_dir)], cwd=str(root))
        for _ in range(3)
    ]
    rcs = [p.wait(timeout=20) for p in procs]
    assert 99 not in rcs, f"Concurrent lock overlap detected: {rcs}"
    assert 0 in rcs, f"No subprocess acquired the lock: {rcs}"



from __future__ import annotations

import sys
import threading
import time

from py_env_studio.core.runtime_cache import RuntimeCache
from py_env_studio.core.runtime_lifecycle import (
    CancellableSubprocessExecutor,
    LifecycleErrorCode,
    RuntimeIdentity,
    RuntimeLifecycleService,
)
from py_env_studio.core.runtime_providers import PythonRuntime, RuntimeProvider
from py_env_studio.core.database import DatabaseManager


class FakeProvider(RuntimeProvider):
    NAME = "Python Install Manager"

    def __init__(self, runtimes=(), *, fail=False, verify=False):
        self.runtimes = list(runtimes)
        self.fail = fail
        self.verify = verify
        self.calls = []
        self.started = threading.Event()
        self.release = threading.Event()

    def is_available(self): return True
    def list_available(self): return []
    def list_installed(self): return list(self.runtimes)

    def _operate(self, operation, version, log_callback=None):
        self.calls.append((operation, version))
        if self.fail:
            raise RuntimeError("network download failed")
        if self.verify:
            self.started.set()
            self.release.wait(2)
        if operation != "uninstall" and not any(item.version == version for item in self.runtimes):
            self.runtimes.append(PythonRuntime(version, f"Python {version}", architecture="64-bit", installed=True))
        if operation == "uninstall":
            self.runtimes = [item for item in self.runtimes if item.version != version]
        return version

    def install(self, version, log_callback=None): return self._operate("install", version, log_callback)
    def update(self, version, log_callback=None): return self._operate("update", version, log_callback)
    def repair(self, version, log_callback=None): return self._operate("repair", version, log_callback)
    def uninstall(self, version, log_callback=None): return self._operate("uninstall", version, log_callback)

    def uninstall_identity(self, identity, log_callback=None):
        self.calls.append(("uninstall", identity))
        self.runtimes = [
            item for item in self.runtimes
            if RuntimeIdentity.from_runtime(item).key() != identity.key()
        ]
        return identity.version


def test_successful_install_and_post_install_verification():
    provider = FakeProvider()
    result = RuntimeLifecycleService(provider).install(RuntimeIdentity("3.13.2", "64-bit"))
    assert result.success and result.runtime is not None
    assert provider.calls == [("install", "3.13.2")]


def test_failed_install_is_structured_and_does_not_register_runtime():
    provider = FakeProvider(fail=True)
    result = RuntimeLifecycleService(provider).install(RuntimeIdentity("3.13.2"))
    assert result.error and result.error.code is LifecycleErrorCode.NETWORK
    assert not result.success and result.installed == []


def test_verification_failure_is_not_success():
    class NoDiscovery(FakeProvider):
        def _operate(self, operation, version, log_callback=None):
            return version
    result = RuntimeLifecycleService(NoDiscovery()).install(RuntimeIdentity("3.13.2"))
    assert result.error and result.error.code is LifecycleErrorCode.VERIFICATION


def test_duplicate_request_is_rejected_by_canonical_identity():
    provider = FakeProvider(verify=True)
    service = RuntimeLifecycleService(provider)
    identity = RuntimeIdentity("3.13.2", "64-bit", "cpython", "free-threaded")
    worker = threading.Thread(target=lambda: service.install(identity))
    worker.start()
    assert provider.started.wait(1)
    duplicate = service.install(identity)
    provider.release.set()
    worker.join()
    assert duplicate.error and duplicate.error.code is LifecycleErrorCode.DUPLICATE


def test_update_repair_and_variant_specific_removal():
    x64 = PythonRuntime("3.13.2", "Python 3.13.2", architecture="64-bit", installed=True)
    arm = PythonRuntime("3.13.2", "Python 3.13.2", architecture="ARM64", variant="free-threaded", installed=True)
    provider = FakeProvider([x64, arm])
    service = RuntimeLifecycleService(provider, dependency_finder=lambda _: [])
    assert service.update(RuntimeIdentity("3.13.2", "64-bit")).success
    assert service.repair(RuntimeIdentity("3.13.2", "64-bit")).success
    removal = service.uninstall(RuntimeIdentity("3.13.2", "ARM64", variant="free-threaded"), confirm=True)
    assert removal.success
    assert provider.calls[-1][0] == "uninstall"
    assert provider.runtimes == [x64]


def test_removal_requires_confirmation_and_reports_dependencies():
    provider = FakeProvider([PythonRuntime("3.12.1", "Python 3.12.1", installed=True)])
    service = RuntimeLifecycleService(provider, dependency_finder=lambda _: ["project-env"])
    result = service.uninstall(RuntimeIdentity("3.12.1"))
    assert result.error and result.error.code is LifecycleErrorCode.CONFIRMATION_REQUIRED


def test_cancellable_executor_terminates_process():
    cancel = threading.Event()
    executor = CancellableSubprocessExecutor()
    thread = threading.Thread(target=lambda: (time.sleep(.15), cancel.set()))
    thread.start()
    result = executor.run([sys.executable, "-c", "import time; time.sleep(10)"], cancel_event=cancel)
    thread.join()
    assert result.cancelled


def test_failed_operation_does_not_change_sqlite_online_cache(tmp_path):
    cache = RuntimeCache(db_manager=DatabaseManager(tmp_path / "runtime.db"))
    cached = [PythonRuntime("3.13.1", "Python 3.13.1")]
    cache.save(cached)
    result = RuntimeLifecycleService(FakeProvider(fail=True)).install(RuntimeIdentity("3.13.2"))
    after, _ = cache.load_cached()
    assert result.error and [item.version for item in after] == ["3.13.1"]


def test_missing_manager_is_structured():
    class Missing(FakeProvider):
        def is_available(self): return False
    result = RuntimeLifecycleService(Missing()).install(RuntimeIdentity("3.13.2"))
    assert result.error and result.error.code is LifecycleErrorCode.MANAGER_MISSING


def test_offline_operation_does_not_invoke_provider():
    provider = FakeProvider()
    result = RuntimeLifecycleService(provider, online_checker=lambda: False).install(RuntimeIdentity("3.13.2"))
    assert result.error and result.error.code is LifecycleErrorCode.OFFLINE
    assert provider.calls == []


def test_concurrent_cache_reads_and_writes_remain_usable(tmp_path):
    cache = RuntimeCache(db_manager=DatabaseManager(tmp_path / "concurrent.db"))
    failures = []

    def writer():
        try:
            for patch in range(4):
                cache.save([PythonRuntime(f"3.13.{patch}", "Python")])
        except Exception as exc:
            failures.append(exc)

    def reader():
        try:
            for _ in range(10):
                cache.load_cached()
        except Exception as exc:
            failures.append(exc)

    threads = [threading.Thread(target=writer), threading.Thread(target=reader), threading.Thread(target=reader)]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    assert not failures

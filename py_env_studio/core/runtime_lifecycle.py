"""Orchestration for managed Python runtime lifecycle operations.

Providers own manager commands; this module owns coordination, cancellation,
verification and structured outcomes.  It deliberately never persists local
installed-runtime state: discovery remains the source of truth and online
release metadata remains owned by :mod:`runtime_cache`.
"""
from __future__ import annotations

import queue
import subprocess
import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable

from .runtime_providers import PythonRuntime, RuntimeOperationUnsupportedError, RuntimeProvider


@dataclass(frozen=True)
class RuntimeIdentity:
    version: str
    architecture: str | None = None
    implementation: str | None = None
    variant: str | None = None

    @classmethod
    def from_runtime(cls, runtime: PythonRuntime) -> "RuntimeIdentity":
        return cls(runtime.version, runtime.architecture, runtime.implementation, runtime.variant)

    def key(self) -> tuple[str, str, str, str]:
        return (
            RuntimeProvider.normalize_version_static(self.version),
            (self.architecture or "").lower(),
            (self.implementation or "cpython").lower(),
            (self.variant or "").lower(),
        )


class LifecycleErrorCode(str, Enum):
    MANAGER_MISSING = "manager_missing"
    UNSUPPORTED = "unsupported"
    DUPLICATE = "duplicate_operation"
    CANCELLED = "cancelled"
    CONFIRMATION_REQUIRED = "confirmation_required"
    DEPENDENCY_BLOCKED = "dependency_blocked"
    OFFLINE = "offline"
    NETWORK = "network"
    PROXY = "proxy"
    PERMISSION = "permission"
    INSTALLATION = "installation"
    VERIFICATION = "verification"


@dataclass(frozen=True)
class LifecycleError:
    code: LifecycleErrorCode
    message: str
    detail: str | None = None


@dataclass
class LifecycleResult:
    operation: str
    identity: RuntimeIdentity
    success: bool = False
    installed: list[PythonRuntime] = field(default_factory=list)
    runtime: PythonRuntime | None = None
    dependencies: list[str] = field(default_factory=list)
    error: LifecycleError | None = None
    output: str = ""


@dataclass(frozen=True)
class ProcessResult:
    returncode: int | None
    output: str
    cancelled: bool = False


class CancellableSubprocessExecutor:
    """Popen executor which drains output and terminates safely on cancellation."""

    def run(self, command: list[str], *, cancel_event: threading.Event | None = None,
            log_callback: Callable[[str], None] | None = None, timeout: float = 300) -> ProcessResult:
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, encoding="utf-8", errors="replace")
        except OSError as exc:
            raise RuntimeError(f"Unable to start runtime manager: {exc}") from exc
        lines: queue.Queue[str | None] = queue.Queue()

        def drain() -> None:
            try:
                assert process.stdout is not None
                for line in process.stdout:
                    lines.put(line)
            finally:
                lines.put(None)

        threading.Thread(target=drain, daemon=True).start()
        output: list[str] = []
        cancelled = False
        elapsed = 0.0
        done = False
        while not done:
            if cancel_event is not None and cancel_event.is_set() and process.poll() is None:
                cancelled = True
                process.terminate()
            try:
                item = lines.get(timeout=0.1)
                elapsed += 0.1
            except queue.Empty:
                elapsed += 0.1
                item = ""
            if item is None:
                done = True
            elif item:
                output.append(item)
                if log_callback:
                    log_callback(item.rstrip())
            if elapsed >= timeout and process.poll() is None:
                process.terminate()
                cancelled = True
            if cancelled and process.poll() is None and elapsed >= timeout + 5:
                process.kill()
        try:
            code = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            code = process.wait()
        return ProcessResult(code, "".join(output), cancelled)


class RuntimeLifecycleService:
    """Single synchronized lifecycle boundary for runtime management."""
    _operations: set[tuple[str, tuple[str, str, str, str]]] = set()
    _operations_lock = threading.Lock()

    def __init__(self, provider: RuntimeProvider, *, dependency_finder: Callable[[RuntimeIdentity], list[str]] | None = None,
                 executor: CancellableSubprocessExecutor | None = None,
                 online_checker: Callable[[], bool] | None = None):
        self.provider = provider
        self._dependency_finder = dependency_finder or self._default_dependencies
        self._executor = executor or CancellableSubprocessExecutor()
        self._online_checker = online_checker

    @staticmethod
    def _default_dependencies(identity: RuntimeIdentity) -> list[str]:
        from .runtime_cache import find_runtime_usage
        # Legacy environments only store a base version.  They therefore
        # conservatively block removal of any matching variant.
        return find_runtime_usage(identity.version)

    @staticmethod
    def _matches(identity: RuntimeIdentity, runtime: PythonRuntime) -> bool:
        candidate = RuntimeIdentity.from_runtime(runtime)
        if candidate.key()[0] != identity.key()[0]:
            return False
        for expected, actual in zip(identity.key()[1:], candidate.key()[1:]):
            if expected and expected != actual:
                return False
        return True

    @staticmethod
    def _classify(message: str) -> LifecycleErrorCode:
        text = message.lower()
        if "proxy" in text:
            return LifecycleErrorCode.PROXY
        if any(token in text for token in ("network", "internet", "download", "timed out", "connection")):
            return LifecycleErrorCode.NETWORK
        if any(token in text for token in ("access denied", "permission", "elevation", "administrator")):
            return LifecycleErrorCode.PERMISSION
        return LifecycleErrorCode.INSTALLATION

    def _enter(self, operation: str, identity: RuntimeIdentity) -> bool:
        token = (operation, identity.key())
        with self._operations_lock:
            if token in self._operations:
                return False
            self._operations.add(token)
            return True

    def _leave(self, operation: str, identity: RuntimeIdentity) -> None:
        with self._operations_lock:
            self._operations.discard((operation, identity.key()))

    def _run(self, operation: str, identity: RuntimeIdentity, *, confirm: bool = False,
             cancel_event: threading.Event | None = None,
             log_callback: Callable[[str], None] | None = None,
             expected_identity: RuntimeIdentity | None = None) -> LifecycleResult:
        result = LifecycleResult(operation, identity)
        if operation == "uninstall" and not confirm:
            result.error = LifecycleError(LifecycleErrorCode.CONFIRMATION_REQUIRED, "Removal requires explicit confirmation.")
            return result
        if not self._enter(operation, identity):
            result.error = LifecycleError(LifecycleErrorCode.DUPLICATE, "An identical runtime operation is already running.")
            return result
        try:
            if not self.provider.is_available():
                result.error = LifecycleError(LifecycleErrorCode.MANAGER_MISSING, f"{self.provider.NAME} is not available.")
                return result
            if operation in {"install", "update", "repair"} and self._online_checker is not None:
                try:
                    online = self._online_checker()
                except Exception:
                    online = True  # a probe failure must not create a false offline result
                if not online:
                    result.error = LifecycleError(
                        LifecycleErrorCode.OFFLINE,
                        "This lifecycle operation requires a network connection.",
                    )
                    return result
            if operation == "uninstall":
                result.dependencies = self._dependency_finder(identity)
                if result.dependencies and not confirm:
                    result.error = LifecycleError(LifecycleErrorCode.DEPENDENCY_BLOCKED, "Runtime is used by managed environments.")
                    return result
            try:
                if operation == "uninstall":
                    # Providers that understand variants may override this
                    # optional hook; old providers retain version behaviour.
                    self.provider.uninstall_identity(identity, log_callback=log_callback)
                elif cancel_event is not None and hasattr(self.provider, "run_cancellable"):
                    self.provider.run_cancellable(operation, identity.version, self._executor,
                                                  cancel_event, log_callback=log_callback)
                else:
                    method = getattr(self.provider, operation)
                    method(identity.version, log_callback=log_callback)
            except RuntimeOperationUnsupportedError as exc:
                result.error = LifecycleError(LifecycleErrorCode.UNSUPPORTED, str(exc))
                return result
            except Exception as exc:
                code = LifecycleErrorCode.CANCELLED if cancel_event is not None and cancel_event.is_set() else self._classify(str(exc))
                result.error = LifecycleError(code, str(exc))
                return result
            if cancel_event is not None and cancel_event.is_set():
                result.error = LifecycleError(LifecycleErrorCode.CANCELLED, "Runtime operation was cancelled.")
                return result
            installed = self.provider.list_installed()
            result.installed = installed
            verification_identity = expected_identity or identity
            matches = [runtime for runtime in installed if self._matches(verification_identity, runtime)]
            verified = bool(matches) if operation != "uninstall" else not matches
            if not verified:
                result.error = LifecycleError(LifecycleErrorCode.VERIFICATION, "Runtime state could not be verified after the operation.")
                return result
            result.runtime = matches[0] if matches else None
            result.success = True
            return result
        finally:
            self._leave(operation, identity)

    def install(self, identity: RuntimeIdentity, **kwargs) -> LifecycleResult:
        return self._run("install", identity, **kwargs)

    def update(self, identity: RuntimeIdentity, *, expected_identity: RuntimeIdentity | None = None, **kwargs) -> LifecycleResult:
        """Update ``identity`` and, when known, verify the selected release."""
        kwargs["expected_identity"] = expected_identity
        return self._run("update", identity, **kwargs)

    def repair(self, identity: RuntimeIdentity, **kwargs) -> LifecycleResult:
        return self._run("repair", identity, **kwargs)

    def uninstall(self, identity: RuntimeIdentity, **kwargs) -> LifecycleResult:
        return self._run("uninstall", identity, **kwargs)

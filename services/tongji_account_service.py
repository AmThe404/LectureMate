"""Secure per-user Tongji account metadata and transient Look session management."""

import logging
import threading
import time
import uuid
from pathlib import Path

from services.look_service import LookAuthError, LookBrowserUnavailableError, clear_look_service, get_look_service
from services.storage_service import read_json_list, write_json_list
from utils.config import IS_PACKAGED, TONGJI_ACCOUNTS_FILE
from utils.time import now_text


logger = logging.getLogger(__name__)
UNBOUND = "unbound"


class TongjiAccountError(RuntimeError):
    code = "look_login_failed"
    message = "同济账号操作失败"

    def __str__(self):
        return self.message


class AccountNotFoundError(TongjiAccountError):
    code = "account_not_found"
    message = "未找到该同济账号"


class AlreadyBoundError(TongjiAccountError):
    code = "already_bound"
    message = "该同济账号已绑定到当前用户"


class AccountOwnedByAnotherUserError(TongjiAccountError):
    code = "permission_denied"
    message = "该同济账号已绑定到其他 LectureMate 用户"


class InvalidCredentialsError(TongjiAccountError):
    code = "invalid_credentials"
    message = "同济账号或密码错误，或登录验证未完成"


class BrowserUnavailableError(TongjiAccountError):
    code = "look_browser_unavailable"
    message = (
        "同济认证浏览器无法启动，请重新安装 LectureMate 桌面版。" if IS_PACKAGED else
        "同济认证浏览器无法启动，请在项目虚拟环境中运行 python -m playwright install chromium --only-shell。"
    )


class CredentialStoreUnavailableError(TongjiAccountError):
    code = "credential_store_unavailable"
    message = "系统凭据库不可用，无法安全保存同济密码"


class ReauthRequiredError(TongjiAccountError):
    code = "reauth_required"
    message = "同济登录已失效，请重新认证"


class NoBoundAccountError(TongjiAccountError):
    code = "no_bound_account"
    message = "尚未绑定同济账号，请先前往同济账号管理"


class NoActiveAccountError(TongjiAccountError):
    code = "no_active_account"
    message = "尚未选择当前同济账号，请先前往同济账号管理"


class KeyringCredentialStore:
    service_name = "LectureMate-Tongji"

    def _keyring(self):
        try:
            import keyring
            return keyring
        except Exception as exc:
            raise CredentialStoreUnavailableError() from exc

    def set(self, key, password):
        try:
            self._keyring().set_password(self.service_name, key, password)
        except Exception as exc:
            raise CredentialStoreUnavailableError() from exc

    def get(self, key):
        try:
            return self._keyring().get_password(self.service_name, key)
        except Exception as exc:
            raise CredentialStoreUnavailableError() from exc

    def delete(self, key):
        try:
            self._keyring().delete_password(self.service_name, key)
        except Exception as exc:
            raise CredentialStoreUnavailableError() from exc


class TongjiAccountService:
    # One process-wide lock protects JSON read-modify-write account mutations.
    _mutation_lock = threading.RLock()

    def __init__(self, accounts_file=None, credential_store=None, look_service_factory=None):
        self.accounts_file = Path(accounts_file or TONGJI_ACCOUNTS_FILE)
        self.credential_store = credential_store or KeyringCredentialStore()
        self.look_service_factory = look_service_factory or get_look_service
        self._lock = self._mutation_lock
        self._login_locks = {}

    @staticmethod
    def _account_identity(owner_user_id, username):
        return str(owner_user_id), str(username or "").strip().casefold()

    def _find_account(self, accounts, owner_user_id, username):
        owner_user_id, username = self._account_identity(owner_user_id, username)
        return next((
            item for item in accounts
            if self._account_identity(item.get("owner_user_id"), item.get("username")) == (owner_user_id, username)
        ), None)

    @staticmethod
    def _bound_accounts(accounts, owner_user_id):
        return [item for item in accounts
                if item.get("owner_user_id") == str(owner_user_id) and item.get("auth_status") != UNBOUND]

    def _require_bound_account(self, accounts, owner_user_id, account_id):
        account = next((item for item in self._bound_accounts(accounts, owner_user_id)
                        if item.get("id") == account_id), None)
        if account is None:
            raise AccountNotFoundError()
        return account

    @staticmethod
    def _public(account):
        return {
            key: account.get(key)
            for key in ("id", "username", "display_name", "auth_status", "last_login_at", "created_at", "updated_at", "is_default")
        }

    @staticmethod
    def _credential_key(owner_user_id, account_id):
        return f"{owner_user_id}:{account_id}"

    def _read(self):
        if not self.accounts_file.exists():
            return []
        return read_json_list(self.accounts_file, "同济账号数据读取失败")

    def _write(self, accounts):
        write_json_list(self.accounts_file, accounts)

    def _credential_available(self, account):
        try:
            return bool(self.credential_store.get(account.get("credential_key")))
        except CredentialStoreUnavailableError:
            return False

    def deduplicate_accounts(self):
        """Merge historical duplicate metadata without deleting credential entries."""
        with self._lock:
            accounts = self._read()
            groups = {}
            for account in accounts:
                identity = self._account_identity(account.get("owner_user_id"), account.get("username"))
                groups.setdefault(identity, []).append(account)

            removed = 0
            canonical_by_identity = {}
            for identity, duplicates in groups.items():
                canonical = max(
                    duplicates,
                    key=lambda account: (
                        account.get("auth_status") != UNBOUND,
                        bool(account.get("is_default")),
                        self._credential_available(account),
                        account.get("auth_status") == "valid",
                        str(account.get("updated_at") or ""),
                        str(account.get("created_at") or ""),
                        str(account.get("id") or ""),
                    ),
                )
                canonical = dict(canonical)
                canonical["is_default"] = any(
                    account.get("is_default") and account.get("auth_status") != UNBOUND for account in duplicates
                )
                canonical_by_identity[identity] = canonical
                removed += len(duplicates) - 1

            normalized = list(canonical_by_identity.values())
            for owner_user_id in {item.get("owner_user_id") for item in normalized}:
                owned = [item for item in normalized if item.get("owner_user_id") == owner_user_id]
                defaults = [item for item in owned if item.get("is_default")]
                if len(defaults) > 1:
                    current = max(defaults, key=lambda account: (
                        str(account.get("updated_at") or ""), str(account.get("created_at") or ""), str(account.get("id") or ""),
                    ))
                    for account in defaults:
                        account["is_default"] = account is current

            if removed or normalized != accounts:
                self._write(normalized)
            return removed

    def list_accounts(self, owner_user_id):
        with self._lock:
            accounts = self._bound_accounts(self._read(), owner_user_id)
        return [self._public(item) for item in sorted(accounts, key=lambda item: (not item.get("is_default"), item.get("created_at", "")))]

    def get_owned_account(self, owner_user_id, account_id):
        with self._lock:
            return self._require_bound_account(self._read(), owner_user_id, account_id)

    def get_active_account(self, owner_user_id):
        accounts = self.list_accounts(owner_user_id)
        if not accounts:
            raise NoBoundAccountError()
        active = next((account for account in accounts if account.get("is_default")), None)
        if not active:
            raise NoActiveAccountError()
        return active

    def _set_status(self, owner_user_id, account_id, status, logged_in=False):
        with self._lock:
            accounts = self._read()
            account = self._require_bound_account(accounts, owner_user_id, account_id)
            account["auth_status"] = status
            account["updated_at"] = now_text()
            if logged_in:
                account["last_login_at"] = now_text()
            self._write(accounts)
            return account

    def bind(self, owner_user_id, username, password):
        owner_user_id, username, password = str(owner_user_id), str(username or "").strip(), str(password or "")
        if not username or not password or len(username) > 128 or len(password) > 256:
            raise TongjiAccountError()
        with self._lock:
            accounts = self._read()
            existing = self._find_account(accounts, owner_user_id, username)
            was_bound = existing is not None and existing.get("auth_status") != UNBOUND
            account_id = existing["id"] if existing else f"tongji_{uuid.uuid4().hex}"
            service = self.look_service_factory(owner_user_id, account_id)
            try:
                service.login(username=username, password=password)
            except LookAuthError as exc:
                if not was_bound:
                    clear_look_service(owner_user_id, account_id)
                if isinstance(exc, LookBrowserUnavailableError):
                    raise BrowserUnavailableError() from exc
                raise InvalidCredentialsError() from exc

            credential_key = existing["credential_key"] if existing else self._credential_key(owner_user_id, account_id)
            try:
                # Login succeeded, so replacing an existing credential cannot discard a working password on auth failure.
                self.credential_store.set(credential_key, password)
            except CredentialStoreUnavailableError:
                clear_look_service(owner_user_id, account_id)
                raise

            timestamp = now_text()
            default = not any(item.get("is_default") for item in self._bound_accounts(accounts, owner_user_id))
            if existing:
                if not was_bound:
                    existing["is_default"] = default
                existing.update({
                    "username": username, "auth_status": "valid", "last_login_at": timestamp, "updated_at": timestamp,
                })
                account = existing
            else:
                account = {
                    "id": account_id, "owner_user_id": owner_user_id, "username": username, "display_name": None,
                    "credential_key": credential_key, "auth_status": "valid", "last_login_at": timestamp,
                    "created_at": timestamp, "updated_at": timestamp, "is_default": default,
                }
                accounts.append(account)
            self._write(accounts)
        return self._public(account)

    def _login_lock(self, account_id):
        with self._lock:
            return self._login_locks.setdefault(account_id, threading.Lock())

    def call(self, owner_user_id, account_id, operation):
        total_started_at = time.perf_counter()
        try:
            account_started_at = total_started_at
            account = self.get_owned_account(owner_user_id, account_id)
            self._log_timing("account_load", account_started_at)
            session_started_at = time.perf_counter()
            service = self.look_service_factory(str(owner_user_id), account_id)
            self._log_timing("session_restore", session_started_at)
            try:
                return operation(service)
            except LookAuthError:
                pass
            reauth_error = None
            with self._login_lock(account_id):
                try:
                    return operation(service)
                except LookAuthError:
                    credential_started_at = time.perf_counter()
                    password = self.credential_store.get(account["credential_key"])
                    self._log_timing("credential_load", credential_started_at)
                    if password:
                        try:
                            login_started_at = time.perf_counter()
                            service.login(username=account["username"], password=password)
                            self._log_timing("reauthentication", login_started_at)
                            result = operation(service)
                        except LookBrowserUnavailableError as exc:
                            raise BrowserUnavailableError() from exc
                        except LookAuthError as exc:
                            reauth_error = exc
            # Regeneration holds the account lock while checking Look access. Never
            # wait for that lock while still holding the per-account login lock.
            if not password or reauth_error is not None:
                self._set_status(owner_user_id, account_id, "reauth_required")
                if reauth_error is not None:
                    raise ReauthRequiredError() from reauth_error
                raise ReauthRequiredError()
            self._set_status(owner_user_id, account_id, "valid", logged_in=True)
            return result

        finally:
            self._log_timing("total", total_started_at)

    @staticmethod
    def _log_timing(stage, started_at):
        logger.info("[Look Timing] %-24s %.3fs", stage, time.perf_counter() - started_at)

    def get_courses(self, owner_user_id, account_id):
        return self.call(owner_user_id, account_id, lambda service: service.get_courses())

    def reauthenticate(self, owner_user_id, account_id, password):
        with self._lock:
            account = self.get_owned_account(owner_user_id, account_id)
            password = str(password or "")
            if not password or len(password) > 256:
                raise TongjiAccountError()
            service = self.look_service_factory(str(owner_user_id), account_id)
            try:
                service.login(username=account["username"], password=password)
            except LookBrowserUnavailableError as exc:
                raise BrowserUnavailableError() from exc
            except LookAuthError as exc:
                self._set_status(owner_user_id, account_id, "reauth_required")
                raise ReauthRequiredError() from exc
            self.credential_store.set(account["credential_key"], password)
            return self._public(self._set_status(owner_user_id, account_id, "valid", logged_in=True))

    def set_default(self, owner_user_id, account_id):
        with self._lock:
            accounts = self._read()
            selected = self._require_bound_account(accounts, owner_user_id, account_id)
            for account in self._bound_accounts(accounts, owner_user_id):
                account["is_default"] = account is selected
                account["updated_at"] = now_text()
            self._write(accounts)
        return self._public(selected)

    def delete(self, owner_user_id, account_id):
        with self._lock:
            accounts = self._read()
            account = self._require_bound_account(accounts, owner_user_id, account_id)
            with self._login_lock(account_id):
                if self.credential_store.get(account["credential_key"]) is not None:
                    self.credential_store.delete(account["credential_key"])
                clear_look_service(owner_user_id, account_id)
            account.update(auth_status=UNBOUND, is_default=False, updated_at=now_text())
            owned = self._bound_accounts(accounts, owner_user_id)
            if owned and not any(item.get("is_default") for item in owned):
                owned[0]["is_default"] = True
            self._write(accounts)
            try:
                from services.look_cache_service import get_look_cache_service
                get_look_cache_service().clear_account(owner_user_id, account_id)
            except OSError:
                logger.warning("Failed to clear Look cache for account %s", account_id)


_account_service = None


def get_tongji_account_service():
    global _account_service
    if _account_service is None:
        _account_service = TongjiAccountService()
        _account_service.deduplicate_accounts()
    return _account_service

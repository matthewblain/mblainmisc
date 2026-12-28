"""Shared QuickBooks Online OAuth2 session and token manager (keyring backend).

Stores QBO token state (access_token, refresh_token, expires_at, realm_id, env)
in the OS credential store via `keyring` (Windows Credential Manager, macOS
Keychain, or Linux Secret Service) instead of a plaintext JSON file on disk.

Handles automatic access-token refresh, Intuit refresh-token rotation, and
cross-process locking (`msvcrt` on Windows, `fcntl` on POSIX) so multiple CLI
scripts can share one token entry without racing into `invalid_grant`.

Prerequisites:
    pip install intuit-oauth keyring

Environment Variables:
    QBO_CLIENT_ID        Intuit Developer App Client ID (required)
    QBO_CLIENT_SECRET    Intuit Developer App Client Secret (required)
    QBO_REALM_ID         QuickBooks Online Company ID / Realm ID (required
                         unless already saved in keyring)
    QBO_ENV              'sandbox' or 'production' (default: 'sandbox')
    QBO_REDIRECT_URI     OAuth2 redirect URI registered in your Intuit app
                         (default: https://developer.intuit.com/v2/OAuth2Playground/RedirectUrl)
    QBO_KEYRING_SERVICE  Keyring service name (default: 'qbo_auth')
    QBO_KEYRING_USER     Keyring account/username key (default: '<env>:<realm_id>' or '<env>')
    QBO_REFRESH_TOKEN    Optional bootstrap fallback if keyring has no token yet

Usage (Windows CMD):
    :: One-time browser OAuth2 login -> stores tokens in keyring
    python qbo_auth.py login

    :: Check keyring token status (no secrets printed)
    python qbo_auth.py status

    :: Force a refresh now and persist rotated refresh token to keyring
    python qbo_auth.py refresh

    :: Delete stored keyring entry
    python qbo_auth.py logout

Usage (from another script):
    from qbo_auth import get_qbo_session
    base_url, realm_id, access_token = get_qbo_session()
    
    
Created by Gemini on prompting of mblain.
"""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from intuitlib.client import AuthClient
from intuitlib.enums import Scopes
from intuitlib.exceptions import AuthClientError
import keyring

QBO_BASE_URLS = {
    "sandbox": "https://sandbox-quickbooks.api.intuit.com/v3/company",
    "production": "https://quickbooks.api.intuit.com/v3/company",
}

DEFAULT_REDIRECT_URI = "https://developer.intuit.com/v2/OAuth2Playground/RedirectUrl"
DEFAULT_KEYRING_SERVICE = "qbo_auth"


def _get_env_config() -> Tuple[str, str, str, str, str, Optional[str]]:
    env = os.environ.get("QBO_ENV", "sandbox").lower()
    if env not in QBO_BASE_URLS:
        raise ValueError(f"QBO_ENV must be 'sandbox' or 'production', got '{env}'.")

    client_id = os.environ["QBO_CLIENT_ID"]
    client_secret = os.environ["QBO_CLIENT_SECRET"]
    redirect_uri = os.environ.get("QBO_REDIRECT_URI", DEFAULT_REDIRECT_URI)
    service = os.environ.get("QBO_KEYRING_SERVICE", DEFAULT_KEYRING_SERVICE)
    realm_id = os.environ.get("QBO_REALM_ID")
    return env, client_id, client_secret, redirect_uri, service, realm_id


def _keyring_username(env: str, realm_id: Optional[str]) -> str:
    override = os.environ.get("QBO_KEYRING_USER")
    if override:
        return override
    return f"{env}:{realm_id}" if realm_id else env


def _make_auth_client(
    env: str, client_id: str, client_secret: str, redirect_uri: str
) -> AuthClient:
    return AuthClient(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        environment=env,
    )


@contextmanager
def _file_lock(lock_path: Path, timeout: float = 15.0):
    """Cross-process file lock to serialize refresh-token rotation."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+b") as fh:
        if os.name == "nt":
            import msvcrt

            deadline = time.time() + timeout
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.time() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock {lock_path}")
                    time.sleep(0.1)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _lock_path_for(service: str, username: str) -> Path:
    safe_key = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in f"{service}_{username}")
    return Path(tempfile.gettempdir()) / f"{safe_key}.lock"


def _read_keyring_tokens(service: str, username: str) -> Dict[str, Any]:
    raw = keyring.get_password(service, username)
    if not raw:
        return {}
    return json.loads(raw)


def _write_keyring_tokens(service: str, username: str, data: Dict[str, Any]) -> None:
    keyring.set_password(service, username, json.dumps(data))


def get_qbo_session(force_refresh: bool = False) -> Tuple[str, str, str]:
    """Returns (base_url, realm_id, access_token), refreshing keyring tokens if needed."""
    env, client_id, client_secret, redirect_uri, service, env_realm_id = _get_env_config()
    username = _keyring_username(env, env_realm_id)
    lock_path = _lock_path_for(service, username)

    with _file_lock(lock_path):
        data = _read_keyring_tokens(service, username)
        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token") or os.environ.get("QBO_REFRESH_TOKEN")
        realm_id = data.get("realm_id") or env_realm_id
        expires_at = float(data.get("expires_at") or 0)

        if not realm_id:
            raise KeyError(
                "QBO_REALM_ID is not set and no realm_id found in keyring "
                f"({service}/{username}). Run: python qbo_auth.py login"
            )

        if not force_refresh and access_token and time.time() < (expires_at - 120):
            return QBO_BASE_URLS[env], str(realm_id), str(access_token)

        if not refresh_token:
            raise RuntimeError(
                f"No refresh token found in keyring ({service}/{username}) or "
                "QBO_REFRESH_TOKEN. Run: python qbo_auth.py login"
            )

        auth_client = _make_auth_client(env, client_id, client_secret, redirect_uri)
        try:
            auth_client.refresh(refresh_token=refresh_token)
        except AuthClientError as exc:
            if "invalid_grant" in str(exc):
                raise RuntimeError(
                    "QBO refresh token is invalid or was rotated elsewhere (invalid_grant).\n"
                    "Re-authenticate once by running:\n"
                    "  python qbo_auth.py login"
                ) from exc
            raise

        expires_in = int(getattr(auth_client, "expires_in", 3600) or 3600)
        new_data = {
            "env": env,
            "realm_id": str(realm_id),
            "access_token": auth_client.access_token,
            "refresh_token": auth_client.refresh_token or refresh_token,
            "expires_at": time.time() + expires_in,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        _write_keyring_tokens(service, username, new_data)
        return QBO_BASE_URLS[env], str(realm_id), new_data["access_token"]


def cmd_login() -> None:
    """Runs an interactive browser-based OAuth2 authorization-code flow into keyring."""
    env, client_id, client_secret, redirect_uri, service, env_realm_id = _get_env_config()
    auth_client = _make_auth_client(env, client_id, client_secret, redirect_uri)

    auth_url = auth_client.get_authorization_url([Scopes.ACCOUNTING])
    print("\n1. Open this URL in your browser and authorize your QBO company:\n")
    print(f"   {auth_url}\n")
    print("2. After redirecting, copy the FULL redirect URL from your browser address bar")
    print("   (or just paste the 'code' query parameter value).\n")

    raw = input("Paste redirect URL or auth code: ").strip()
    if not raw:
        raise ValueError("No URL or authorization code provided.")

    realm_id = env_realm_id
    if raw.startswith("http"):
        parsed = urlparse(raw)
        qs = parse_qs(parsed.query)
        code = (qs.get("code") or [None])[0]
        realm_id = (qs.get("realmId") or [realm_id])[0]
        if not code:
            raise ValueError("Could not find 'code=' in the pasted redirect URL.")
    else:
        code = raw

    if not realm_id:
        realm_id = input("Enter QBO Realm ID (Company ID): ").strip()
    if not realm_id:
        raise ValueError("Realm ID is required.")

    auth_client.get_bearer_token(code, realm_id=realm_id)
    expires_in = int(getattr(auth_client, "expires_in", 3600) or 3600)
    data = {
        "env": env,
        "realm_id": str(realm_id),
        "access_token": auth_client.access_token,
        "refresh_token": auth_client.refresh_token,
        "expires_at": time.time() + expires_in,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    username = _keyring_username(env, str(realm_id))
    lock_path = _lock_path_for(service, username)
    with _file_lock(lock_path):
        _write_keyring_tokens(service, username, data)

    print(f"\nSaved tokens to keyring ({service}/{username}, realm_id={realm_id}).")


def cmd_status() -> None:
    """Prints metadata about the keyring entry without exposing secrets."""
    env, _, _, _, service, env_realm_id = _get_env_config()
    username = _keyring_username(env, env_realm_id)
    data = _read_keyring_tokens(service, username)
    if not data:
        print(f"No keyring entry found for {service}/{username}.")
        return

    expires_at = float(data.get("expires_at") or 0)
    remaining = expires_at - time.time()
    print(f"Keyring    : {service}/{username}")
    print(f"Environment: {data.get('env')}")
    print(f"Realm ID   : {data.get('realm_id')}")
    print(f"Updated at : {data.get('updated_at')}")
    if remaining > 0:
        print(f"Access tok : valid for ~{int(remaining // 60)} min {int(remaining % 60)} sec")
    else:
        print("Access tok : expired (will refresh on next run)")
    print(f"Refresh tok: {'present' if data.get('refresh_token') else 'MISSING'}")


def cmd_logout() -> None:
    """Removes the stored QBO token entry from keyring."""
    env, _, _, _, service, env_realm_id = _get_env_config()
    username = _keyring_username(env, env_realm_id)
    lock_path = _lock_path_for(service, username)
    with _file_lock(lock_path):
        keyring.delete_password(service, username)
    print(f"Deleted keyring entry {service}/{username}.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Shared QuickBooks Online OAuth2 token manager (keyring backend)."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="Run one-time browser OAuth2 login into keyring.")
    sub.add_parser("status", help="Show status of saved keyring entry.")
    sub.add_parser("refresh", help="Force a token refresh and persist rotated tokens.")
    sub.add_parser("logout", help="Delete saved keyring entry.")
    args = parser.parse_args()

    try:
        if args.command == "login":
            cmd_login()
        elif args.command == "status":
            cmd_status()
        elif args.command == "refresh":
            _, realm_id, _ = get_qbo_session(force_refresh=True)
            print(f"Refreshed and persisted tokens for realm_id={realm_id}.")
        elif args.command == "logout":
            cmd_logout()
    except (KeyError, ValueError, RuntimeError, TimeoutError, AuthClientError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

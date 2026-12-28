from __future__ import annotations

import logging
import os
import secrets
import stat
import subprocess
from pathlib import Path

logger = logging.getLogger("axora.setup.private_files")


class PrivateFileError(RuntimeError):
    """Raised when a protected local configuration file cannot be handled safely."""


def is_windows() -> bool:
    return os.name == "nt"


def default_state_dir() -> Path:
    """Return the default per-user installations directory for the current OS."""
    if is_windows():
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "axora" / "installations"
        return Path.home() / ".axora" / "installations"
    return Path.home() / ".config" / "axora" / "installations"


def _is_under_user_profile(path: Path) -> bool:
    """Check that ``path`` lives under the current user's profile directory."""
    try:
        resolved = path.resolve()
        home = Path.home().resolve()
        return resolved == home or home in resolved.parents
    except OSError:
        return False


def _windows_username() -> str | None:
    for var in ("USERNAME", "USER", "LOGNAME"):
        value = os.environ.get(var)
        if value:
            return value
    try:
        import getpass

        return getpass.getuser()
    except Exception:  # noqa: BLE001 - best-effort identity lookup
        return None


def _harden_windows_acl(path: Path) -> None:
    """Best-effort ACL hardening: remove inheritance, grant only the current user.

    Failures are logged but never raised: the per-user state directory is
    already the primary isolation boundary on Windows.
    """
    username = _windows_username()
    if not username:
        logger.warning("ACL Windows : nom d'utilisateur introuvable pour %s", path)
        return
    grant = f"{username}:(OI)(CI)F"
    try:
        result = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", grant],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", errors="replace").strip()[:200]
            logger.warning("ACL Windows non appliquée sur %s : %s", path, detail or "icacls a échoué")
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("ACL Windows non appliquée sur %s : %s", path, exc)


def ensure_private_dir(directory: Path) -> None:
    """Create ``directory`` privately.

    On POSIX systems the directory must end up with mode 0700 and a
    pre-existing loose permission is rejected. On Windows the directory must
    live under the user's profile and ACL hardening is attempted on a
    best-effort basis.
    """
    existed = directory.exists()
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise PrivateFileError(
            f"Impossible de créer le dossier de configuration : {directory}"
        ) from exc

    if is_windows():
        if not _is_under_user_profile(directory):
            raise PrivateFileError(
                f"Le dossier de configuration doit être situé sous le profil "
                f"utilisateur pour garantir sa confidentialité : {directory}"
            )
        _harden_windows_acl(directory)
        return

    try:
        directory_mode = stat.S_IMODE(directory.stat().st_mode)
    except OSError as exc:
        raise PrivateFileError(
            f"Impossible de créer le dossier de configuration : {directory}"
        ) from exc
    if directory_mode & 0o077:
        reason = "existant" if existed else "créé"
        raise PrivateFileError(
            f"Le dossier de configuration {reason} n'est pas privé "
            f"(permissions {directory_mode:04o}) : {directory}. "
            "Restreignez ses permissions à l'utilisateur courant."
        )


def write_private_file(path: Path, content: str) -> None:
    """Atomically write ``content`` to ``path`` with owner-only permissions."""
    temporary_path = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        descriptor = os.open(temporary_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(content)
        os.replace(temporary_path, path)
        if not is_windows():
            os.chmod(path, 0o600)
        else:
            _harden_windows_acl(path.parent)
    except OSError as exc:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise PrivateFileError(f"Impossible d'écrire le fichier privé : {path}") from exc

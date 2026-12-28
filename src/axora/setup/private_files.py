from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path


class PrivateFileError(RuntimeError):
    """Raised when a protected local configuration file cannot be handled safely."""


def ensure_private_dir(directory: Path) -> None:
    """Create ``directory`` with mode 0700 and reject pre-existing loose permissions."""
    existed = directory.exists()
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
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
    """Atomically write ``content`` to ``path`` with mode 0600."""
    temporary_path = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        descriptor = os.open(temporary_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(content)
        os.replace(temporary_path, path)
        os.chmod(path, 0o600)
    except OSError as exc:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise PrivateFileError(f"Impossible d'écrire le fichier privé : {path}") from exc

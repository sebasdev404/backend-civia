"""Initialize the mounted media volume, then run the API as civia."""

import os
import pwd
import sys
from pathlib import Path


def main() -> None:
    account = pwd.getpwnam("civia")
    media = Path("/app/static")
    if not media.is_mount():
        sys.exit(f"Falta montar el disco persistente en {media}.")

    for directory in (media, media / "covers", media / "thumbnails"):
        directory.mkdir(exist_ok=True)
        os.chown(directory, account.pw_uid, account.pw_gid)

    os.initgroups(account.pw_name, account.pw_gid)
    os.setgid(account.pw_gid)
    os.setuid(account.pw_uid)
    os.execvp(
        "uvicorn",
        [
            "uvicorn", "main:app", "--host", "0.0.0.0",
            "--port", os.environ.get("PORT", "8000"), "--workers", "1",
            "--no-access-log", "--no-proxy-headers",
        ],
    )


if __name__ == "__main__":
    main()

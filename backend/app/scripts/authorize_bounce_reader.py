"""Create a verified Gmail read-only token for a dashboard sender."""

import argparse
from contextlib import closing
from functools import partial
import json
import os
from pathlib import Path

import httplib2
from google.auth.transport.requests import Request
from google_auth_httplib2 import AuthorizedHttp
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from backend.app.services.campaign_bounces import (
    GMAIL_BOUNCE_READ_SCOPE,
    resolve_bounce_reader_token_path,
)


class BounceAuthorizationError(Exception):
    """An actionable enrollment error safe to show in the terminal."""


def authorize_sender(client: Path, mailbox: str, destination: Path) -> None:
    if destination.exists():
        raise BounceAuthorizationError("El archivo de autorización ya existe. Usa otra carpeta de salida.")
    config = json.loads(client.read_text(encoding="utf-8-sig"))
    installed = config.get("installed")
    if (
        not isinstance(installed, dict)
        or installed.get("auth_uri") not in {
            "https://accounts.google.com/o/oauth2/auth",
            "https://accounts.google.com/o/oauth2/v2/auth",
        }
        or installed.get("token_uri") != "https://oauth2.googleapis.com/token"
    ):
        raise BounceAuthorizationError("Descarga un cliente OAuth de tipo Desktop app de Google Cloud.")

    flow = InstalledAppFlow.from_client_config(
        config, [GMAIL_BOUNCE_READ_SCOPE], autogenerate_code_verifier=True,
    )
    credentials = flow.run_local_server(
        host="127.0.0.1",
        port=0,
        timeout_seconds=300,
        login_hint=mailbox,
        access_type="offline",
        prompt="consent",
        authorization_prompt_message=f"Autoriza el permiso de lectura en Google con {mailbox}.",
        success_message="Autorización recibida. Puedes volver a la terminal.",
        redirect_uri_trailing_slash=True,
    )
    if not credentials.refresh_token:
        raise BounceAuthorizationError("Google no devolvió un permiso de lectura persistente.")
    credentials.refresh(partial(Request(), timeout=10))
    with closing(build(
        "gmail", "v1", cache_discovery=False,
        http=AuthorizedHttp(credentials, http=httplib2.Http(timeout=10)),
    )) as gmail:
        profile = gmail.users().getProfile(userId="me", fields="emailAddress").execute()
        if profile.get("emailAddress", "").casefold() != mailbox.casefold():
            raise BounceAuthorizationError("Google autorizó otra cuenta. Vuelve a abrir el flujo con la dirección indicada.")
        gmail.users().messages().list(
            userId="me", q="{from:mailer-daemon from:postmaster}", maxResults=1, fields="messages(id)",
        ).execute()

    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(credentials.to_json(strip=["token", "expiry"]))
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", type=Path, required=True, help="Google Desktop OAuth client JSON")
    parser.add_argument("--sender", type=int, choices=range(1, 17), required=True)
    parser.add_argument("--mailbox", required=True, help="Expected Gmail or Google Workspace mailbox")
    parser.add_argument("--output-dir", type=Path, required=True, help="Private folder for the browser authorization")
    args = parser.parse_args()
    credential = args.output_dir / f"credentials_account{args.sender}.json"
    destination = resolve_bounce_reader_token_path(str(credential))
    try:
        authorize_sender(args.client, args.mailbox.strip(), destination)
    except BounceAuthorizationError as error:
        parser.exit(1, f"{error}\n")
    except Exception as error:
        parser.exit(1, f"No se completó la autorización ({type(error).__name__}).\n")
    print(f"Lectura de Gmail verificada para {args.mailbox}. Archivo guardado en {destination}.")


if __name__ == "__main__":
    main()

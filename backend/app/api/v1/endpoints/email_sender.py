# --- Archivo: backend/app/api/v1/endpoints/email_sender.py ---
import csv
import logging
import os
import time
import random
import json
import traceback
from fastapi import APIRouter, BackgroundTasks, HTTPException, UploadFile, File
from pydantic import BaseModel, Field, StrictBool
import pandas as pd
from datetime import datetime
from typing import List, Dict, Any, Optional, Union, Literal
import threading
import queue
from uuid import uuid4
from urllib.parse import quote, urlsplit


from backend.app.services.airtable_service import AirtableCampaignQueryError, AirtableService
from backend.app.services.campaign_audiences import normalize_audiences
from backend.app.services.campaign_audiences import serialize_audiences
from backend.app.services.gmail_service import GmailService
from backend.app.services.credentials_manager import credentials_manager_instance
from backend.app.services.email_sender_service import get_email_sender_service
from backend.app.services.campaign_csv import read_csv_preview_rows, read_mapped_contacts
from backend.app.services.campaign_bounces import CampaignBounceReports, scan_campaign_bounces
from backend.app.services.campaign_delivery_report import build_campaign_delivery_report, read_sender_mailboxes
from backend.app.services.campaign_storage import (
    CampaignFileStorage,
    CampaignMutationLockedError,
    InvalidCampaignIdError,
)
from backend.app.services.email_test_delivery import deliver_test_emails
from backend.app.services.donor_personalization import (
    DonorPhrase,
    DonorPhraseFields,
    donor_phrase_for_contact,
    has_day_token,
    personalize_donor_html,
    preview_donor_html,
    validate_campaign_personalization,
)
from backend.app.services.email_tracking import (
    append_unsubscribe_footer,
    get_email_tracking_service,
)


from fastapi import Depends, Query, status
from backend.app.core.security import get_current_user


logger = logging.getLogger(__name__)


def _email_public_api_base_url() -> str:
    value = os.getenv("EMAIL_PUBLIC_API_BASE_URL", "").strip().rstrip("/")
    if not value:
        raise ValueError("EMAIL_PUBLIC_API_BASE_URL is required")
    parsed = urlsplit(value)
    development_hosts = {"localhost", "127.0.0.1", "::1"}
    if (
        parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or parsed.scheme.casefold() not in {"http", "https"}
        or (
            parsed.scheme.casefold() != "https"
            and parsed.hostname.casefold() not in development_hosts
        )
    ):
        raise ValueError(
            "EMAIL_PUBLIC_API_BASE_URL must be an absolute safe HTTPS root origin"
        )
    return value


def _update_campaign_status(campaign_id: str, new_status: str) -> Dict[str, Any]:
    """Lee el config de la campaña, actualiza el estado y guarda el archivo."""
    storage = _get_campaign_storage()
    if not storage.campaign_exists(campaign_id):
        raise HTTPException(status_code=404, detail=f"Campaign '{campaign_id}' not found.")

    try:
        config = storage.load_campaign(campaign_id)
    except Exception as e:
        print(f"[{campaign_id}] Error leyendo config para actualizar estado: {e}")
        raise HTTPException(status_code=500, detail="Could not read campaign configuration.")

    # Validaciones opcionales (ej: no pausar si ya está completada)
    # current_status = config.get('status', 'Unknown')
    # if current_status in ['Completed', 'Cancelled']:
    #     raise HTTPException(status_code=400, detail=f"Campaign is already {current_status}.")

    config['status'] = new_status
    config['last_updated'] = datetime.now().isoformat() # Opcional: guardar cuándo se actualizó

    try:
        storage.save_campaign(campaign_id, config)
        print(f"[{campaign_id}] Estado actualizado a: {new_status}")
        return config # Devuelve la configuración actualizada
    except Exception as e:
        print(f"[{campaign_id}] Error guardando config tras actualizar estado: {e}")
        # Revierte el cambio en memoria si falla el guardado? Opcional.
        raise HTTPException(status_code=500, detail="Could not save updated campaign status.")





router = APIRouter()

class AudienceBranchRequest(BaseModel):
    region: Literal["USA", "EUR"]
    is_bounced: bool


class AudiencePreviewRequest(BaseModel):
    audiences: list[AudienceBranchRequest] = Field(min_length=1, max_length=4)
    segment: Literal["standard", "dnr"] = "standard"


@router.post("/sender/audience-preview", response_model=Dict[str, Any])
def preview_audience(
    req: AudiencePreviewRequest,
    current_user: str = Depends(get_current_user),
):
    try:
        audiences = normalize_audiences(
            [audience.model_dump() for audience in req.audiences]
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    try:
        resolution = AirtableService().resolve_campaign_audiences(audiences, req.segment)
    except AirtableCampaignQueryError as error:
        raise HTTPException(
            status_code=502,
            detail="Unable to load Airtable audience. Try again.",
        ) from error

    return {
        "branches": [
            {
                "region": branch.region,
                "is_bounced": branch.is_bounced,
                "count": branch.count,
            }
            for branch in resolution.branches
        ],
        "total_unique": resolution.total_unique,
    }
class CSVMappingPayload(BaseModel):
    email_column: str = Field(..., alias='email') # Nombre columna o índice genérico (ej. "Columna 1") para email
    name_column: str = Field(..., alias='name')   # Nombre columna o índice genérico para nombre
    has_header: bool # Indica si el CSV tiene encabezado (y si los nombres son reales o genéricos)
# --- FIN de la clase ---


CAMPAIGN_DATA_DIR = "campaign_data"
SENT_LOGS_DIR = "sent_logs"
TARGETS_DIR = "campaign_targets"
CREDENTIALS_BASE_DIR = "gmail_credentials"

os.makedirs(CAMPAIGN_DATA_DIR, exist_ok=True)
os.makedirs(SENT_LOGS_DIR, exist_ok=True)
os.makedirs(TARGETS_DIR, exist_ok=True)


def _get_campaign_storage() -> CampaignFileStorage:
    return CampaignFileStorage(CAMPAIGN_DATA_DIR, SENT_LOGS_DIR, TARGETS_DIR)


_ACTIVE_CAMPAIGN_STATUSES = {"Launching", "Sending", "Pausing", "Paused"}
_PAUSE_REQUESTED_STATUSES = {"Pausing", "Paused"}
_TERMINAL_CAMPAIGN_STATUSES = {
    "Cancelled",
    "Completed",
    "Completed - No Contacts",
    "Completed - No Valid Contacts to Send",
}


def _retry_should_yield_to_other_worker(
    contact: Dict[str, Any], *, worker_id: int, worker_count: int
) -> bool:
    """Let another selected sender claim a retry when one is available."""
    return (
        worker_count > 1
        and contact.get("_retry_avoid_worker_id") == worker_id
    )


def _sync_remote_campaign_status(campaign_id: str, status_value: str) -> None:
    try:
        get_email_sender_service().update_campaign(
            campaign_id, {"status": status_value}
        )
    except Exception as error:
        print(f"[{campaign_id}] Remote status sync warning: {error}")


def _finalize_campaign_pause(
    campaign_id: str, storage: CampaignFileStorage
) -> bool:
    """Finish a requested pause without marking pending recipients as failures."""
    latest_config = storage.load_campaign(campaign_id)
    if latest_config.get("status") not in _PAUSE_REQUESTED_STATUSES:
        return False

    latest_config["status"] = "Paused"
    latest_config["last_updated"] = datetime.now().isoformat()
    storage.save_campaign(campaign_id, latest_config, serialize_unknown=True)
    _sync_remote_campaign_status(campaign_id, "Paused")
    print(f"[{campaign_id}] Campaign paused after releasing the execution lock.")
    return True


def _refresh_airtable_campaign_contacts(
    campaign_id: str,
    config: Dict[str, Any],
    storage: CampaignFileStorage,
    *,
    owner_id: str,
) -> List[Dict[str, Any]]:
    """Resolve and atomically persist the Airtable audience under the launch lock."""
    branches = normalize_audiences(
        config.get("audiences") or None,
        legacy_region=config.get("region"),
        legacy_is_bounced=config.get("is_bounced"),
    )
    validate_campaign_personalization(config)
    airtable_service = AirtableService()
    resolution = airtable_service.resolve_campaign_audiences(
        branches, config.get("segment") or "standard"
    )
    contact_data = list(resolution.contacts)
    if has_day_token(config.get("html_body") or ""):
        contact_data = airtable_service.enrich_donor_campaign_contacts(contact_data)
        for contact in contact_data:
            donor_phrase_for_contact(contact, config)
    updated_config = {
        **config,
        "audiences": serialize_audiences(branches),
        "target_count": resolution.total_unique,
        "contacts_fetched_at": datetime.now().isoformat(),
    }
    storage.commit_audience_update(
        campaign_id,
        updated_config,
        contact_data,
        owner_id=owner_id,
    )
    config.update(updated_config)
    return contact_data


def prepare_campaign_launch(
    campaign_id: str,
    *,
    refresh_airtable: bool = True,
    rollback_config: Optional[Dict[str, Any]] = None,
) -> str:
    """Reserve and transition a campaign before a background task is queued."""
    storage = _get_campaign_storage()
    if not storage.campaign_exists(campaign_id):
        raise HTTPException(status_code=404, detail="Campaign not found")

    owner_id = storage.acquire_launch_lock(campaign_id)
    if owner_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Campaign is already running or queued for launch",
        )

    try:
        config = storage.load_campaign(campaign_id)
        current_status = config.get("status", "Unknown")
        if current_status in _ACTIVE_CAMPAIGN_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Campaign cannot be launched from status '{current_status}'",
            )
        if current_status in _TERMINAL_CAMPAIGN_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Campaign is already {current_status}",
            )

        if refresh_airtable and config.get("source_type") == "airtable":
            try:
                contact_data = _refresh_airtable_campaign_contacts(
                    campaign_id,
                    config,
                    storage,
                    owner_id=owner_id,
                )
            except AirtableCampaignQueryError as error:
                raise HTTPException(
                    status_code=502,
                    detail="Unable to load Airtable audience. Try again.",
                ) from error
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
            if not contact_data:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "Campaign has no eligible recipients. "
                        "Recalculate the audience before launching."
                    ),
                )

        if rollback_config is not None:
            rollback_config.clear()
            rollback_config.update(config)

        config["status"] = "Launching"
        config["launch_id"] = owner_id
        config["last_updated"] = datetime.now().isoformat()
        storage.save_campaign(campaign_id, config, serialize_unknown=True)
        return owner_id
    except Exception:
        storage.release_launch_lock(campaign_id, owner_id)
        raise


def recover_interrupted_campaigns() -> list[str]:
    return _get_campaign_storage().recover_interrupted_campaigns()


def _select_unique_pending_contacts(
    contact_data: List[Dict[str, Any]], sent_emails: set[str]
) -> List[Dict[str, Any]]:
    pending: List[Dict[str, Any]] = []
    queued_email_addresses: set[str] = set()
    normalized_sent = {email.strip().lower() for email in sent_emails}
    for contact in contact_data:
        email = contact.get("Email")
        if not isinstance(email, str) or not email.strip():
            continue
        normalized_email = email.strip().lower()
        if (
            normalized_email in normalized_sent
            or normalized_email in queued_email_addresses
        ):
            continue
        queued_email_addresses.add(normalized_email)
        pending.append({**contact, "Email": email.strip()})
    return pending

class CampaignRequest(DonorPhraseFields):
    source_type: str # 'airtable' o 'csv'
    subject: str
    html_body: str
    campaign_name: str = Field(..., min_length=1)
    # Campos específicos para Airtable (opcionales)
    region: Optional[str] = None
    is_bounced: Optional[bool] = None
    # Configuración de remitente
    sender_config: Union[str, List[str]] = Field(default="all", description="Grupo o lista de IDs de cuenta.")
    # ✅ Campo para programar envío
    scheduled_at: Optional[datetime] = Field(default=None, description="Fecha/hora para envío programado. Si es None, la campaña queda en Draft.")
    # ✅ Nuevo campo para Segmento (Standard vs DNR)
    segment: Optional[str] = Field(default="standard", description="Segmento de la campaña: 'standard' o 'dnr'.")
    audiences: Optional[list[AudienceBranchRequest]] = Field(
        default=None, min_length=1, max_length=4
    )
    source_type: Literal["airtable", "csv"]
    segment: Literal["standard", "dnr"] = "standard"
    click_tracking_enabled: StrictBool = False
    send_to_unsubscribed: StrictBool = False

class CampaignUpdateRequest(BaseModel):
    campaign_name: Optional[str] = None
    subject: Optional[str] = None
    html_body: Optional[str] = None
    sender_config: Optional[Union[str, List[str]]] = None
    scheduled_at: Optional[datetime] = None
    region: Optional[str] = None
    is_bounced: Optional[bool] = None
    segment: Optional[str] = None
    audiences: Optional[list[AudienceBranchRequest]] = Field(
        default=None, min_length=1, max_length=4
    )
    segment: Optional[Literal["standard", "dnr"]] = None
    click_tracking_enabled: Optional[StrictBool] = None
    send_to_unsubscribed: Optional[StrictBool] = None
    donor_singular_phrase: Optional[DonorPhrase] = None
    donor_plural_phrase: Optional[DonorPhrase] = None



# --- REEMPLAZA esta función completa ---

def _request_audiences(req: CampaignRequest | CampaignUpdateRequest):
    raw_audiences = (
        [audience.model_dump() for audience in req.audiences]
        if req.audiences is not None
        else None
    )
    return normalize_audiences(
        raw_audiences,
        legacy_region=req.region,
        legacy_is_bounced=req.is_bounced,
    )

def _run_campaign_task_unlocked(campaign_id: str, launch_id: str):
    """
    Tarea en segundo plano: Lee la configuración, obtiene los contactos
    (de Airtable o CSV según source_type) y envía los emails.
    """
    campaign_file_path = os.path.join(CAMPAIGN_DATA_DIR, f"{campaign_id}.json")
    target_csv_path = os.path.join(TARGETS_DIR, f"target_{campaign_id}.csv") # Ruta al CSV (puede estar vacío si es Airtable)
    sent_log_path = os.path.join(SENT_LOGS_DIR, f"sent_{campaign_id}.csv")

    # --- 1. Cargar Configuración ---
    try:
        with open(campaign_file_path, 'r') as f:
            config = json.load(f)
        print(f"[{campaign_id}] Loaded config: {config.get('subject')}, Source: {config.get('source_type')}")
    except FileNotFoundError:
        print(f"[{campaign_id}] ERROR: Campaign config file not found.")
        # Update Supabase to reflect the error
        try:
            service = get_email_sender_service()
            service.update_campaign(campaign_id, {'status': 'Error - Config Missing'})
        except Exception:
            pass
        return
    except Exception as e:
        print(f"[{campaign_id}] ERROR: Could not read campaign config: {e}")
        try:
            service = get_email_sender_service()
            service.update_campaign(campaign_id, {'status': 'Error - Config Invalid'})
        except Exception:
            pass
        return

    storage = _get_campaign_storage()
    contact_data: List[Dict[str, Any]] = []
    source_type = config.get('source_type')

    try:
        validate_campaign_personalization(config)
    except ValueError as error:
        logger.error("[%s] Donor personalization is invalid: %s", campaign_id, error)
        config['status'] = 'Error - Donor Personalization'
        storage.save_campaign(campaign_id, config, serialize_unknown=True)
        _sync_remote_campaign_status(campaign_id, config['status'])
        return

    # Airtable campaigns must refresh and persist their audience before sender
    # setup or any send-loop work. The wrapper already owns this launch lock.
    if source_type == 'airtable':
        print(f"[{campaign_id}] Refreshing contacts from Airtable...")
        try:
            contact_data = _refresh_airtable_campaign_contacts(
                campaign_id,
                config,
                storage,
                owner_id=launch_id,
            )
        except Exception as error:
            print(f"[{campaign_id}] ERROR: Failed to refresh Airtable contacts: {error}")
            config['status'] = 'Error - Airtable Fetch Failed'
            storage.save_campaign(campaign_id, config, serialize_unknown=True)
            _sync_remote_campaign_status(campaign_id, config['status'])
            return

        if not contact_data:
            config['status'] = 'Error - No Airtable Recipients'
            storage.save_campaign(campaign_id, config, serialize_unknown=True)
            _sync_remote_campaign_status(campaign_id, config['status'])
            return

    # --- Actualizar Estado a 'Sending' ---
    latest_config = storage.load_campaign(campaign_id)
    if latest_config.get("status") in _PAUSE_REQUESTED_STATUSES:
        return True
    config = latest_config
    config['status'] = 'Sending'
    try:
        storage.save_campaign(campaign_id, config, serialize_unknown=True)
    except Exception as e:
        print(f"[{campaign_id}] WARNING: Could not update status to 'Sending': {e}")
        # Continuamos igualmente, pero el frontend no verá el cambio inmediato

    # --- INICIO: NUEVO BLOQUE para cargar Servicios de Gmail ---
    sender_config = config.get('sender_config', 'all') # 'all' por defecto si no está
    print(f"[{campaign_id}] Configuración de remitente leída: {sender_config}")

    # Usa la instancia importada del CredentialsManager
    gmail_services: List[GmailService] = []
    if credentials_manager_instance: # Verifica si el manager se inicializó correctamente
        try:
            gmail_services = credentials_manager_instance.get_gmail_services(sender_config)
        except Exception as e_mgr:
            print(f"[{campaign_id}] ERROR: Excepción al llamar a get_gmail_services: {e_mgr}")
            traceback.print_exc() # Imprime el traceback completo
    else:
        print(f"[{campaign_id}] ERROR: CredentialsManager no está disponible.")


    if not gmail_services:
        print(f"[{campaign_id}] ERROR: No se pudieron cargar servicios de Gmail válidos. Abortando.")
        config['status'] = 'Error - No Senders Loaded'
        # Guardar estado de error...
        try:
            with open(campaign_file_path, 'w') as f: json.dump(config, f, indent=4)
            service = get_email_sender_service()
            service.update_campaign(campaign_id, {'status': config['status']})
        except Exception as e_save: print(f"[{campaign_id}] WARNING: Could not save error status: {e_save}")
        return # Detiene la tarea

    print(f"[{campaign_id}] {len(gmail_services)} cuentas de Gmail listas para enviar.")
    # --- FIN: NUEVO BLOQUE ---

    if source_type == 'airtable':
        print(f"[{campaign_id}] Using freshly resolved Airtable contacts.")

    elif source_type == 'csv':
        print(f"[{campaign_id}] Processing contacts from CSV...")
        mapping = config.get('mapping')
        if not mapping or not mapping.get('email') or not mapping.get('name'):
            print(f"[{campaign_id}] ERROR: CSV mapping is missing or incomplete in config.")
            config['status'] = 'Error - Mapping Missing'
            try:
                with open(campaign_file_path, 'w') as f: json.dump(config, f, indent=4)
                service = get_email_sender_service()
                service.update_campaign(campaign_id, {'status': config['status']})
            except Exception: pass
            return

        if not os.path.exists(target_csv_path):
             print(f"[{campaign_id}] ERROR: Target CSV file not found: {target_csv_path}")
             config['status'] = 'Error - CSV File Missing'
             try:
                 with open(campaign_file_path, 'w') as f: json.dump(config, f, indent=4)
                 service = get_email_sender_service()
                 service.update_campaign(campaign_id, {'status': config['status']})
             except Exception: pass
             return

        try:
            contact_data = read_mapped_contacts(target_csv_path, mapping, campaign_id)

        except Exception as e:
            print(f"[{campaign_id}] ERROR: Failed to process CSV file: {e}")
            traceback.print_exc()
            config['status'] = f'Error - CSV Processing Failed'
            try:
                with open(campaign_file_path, 'w') as f: json.dump(config, f, indent=4)
                service = get_email_sender_service()
                service.update_campaign(campaign_id, {'status': config['status']})
            except Exception: pass
            return

    else:
        print(f"[{campaign_id}] ERROR: Unknown source_type '{source_type}'.")
        config['status'] = f'Error - Unknown Source'
        try:
            with open(campaign_file_path, 'w') as f: json.dump(config, f, indent=4)
            service = get_email_sender_service()
            service.update_campaign(campaign_id, {'status': config['status']})
        except Exception: pass
        return

    # --- 3. Preparar Envío ---
    if not contact_data:
        print(f"[{campaign_id}] No contacts found or processed. Campaign finished.")
        config['status'] = 'Completed - No Contacts'
        try:
            with open(campaign_file_path, 'w') as f: json.dump(config, f, indent=4)
            service = get_email_sender_service()
            service.update_campaign(campaign_id, {'status': config['status']})
        except Exception: pass
        return

    subject = config.get('subject', '(No Subject)')
    html_body_template = config.get('html_body', '<p>Error: Email body missing.</p>')
    click_tracking_enabled = config.get("click_tracking_enabled") is True
    # This campaign-only override never deletes or changes recorded unsubscribes.
    send_to_unsubscribed = config.get("send_to_unsubscribed") is True
    if send_to_unsubscribed:
        logger.warning(
            "[%s] Unsubscribe suppression override enabled for this campaign; "
            "unsubscribe records are retained.",
            campaign_id,
        )
    try:
        tracking_service = get_email_tracking_service()
        public_api_base_url = _email_public_api_base_url()
    except Exception as tracking_error:
        print(
            f"[{campaign_id}] ERROR: Email compliance could not initialize: "
            f"{tracking_error}"
        )
        config["status"] = "Error - Compliance Unavailable"
        storage.save_campaign(campaign_id, config, serialize_unknown=True)
        _sync_remote_campaign_status(campaign_id, config["status"])
        return


    # --- 4. Parallel Email Sending ---
    sent_emails = [] # List of already sent emails (lowercase)
    sent_log_path = os.path.join(SENT_LOGS_DIR, f"sent_{campaign_id}.csv")

    # Load already sent emails
    if os.path.exists(sent_log_path):
        try:
            sent_df = pd.read_csv(sent_log_path)
            if 'Email' in sent_df.columns:
                sent_emails = sent_df['Email'].dropna().astype(str).str.lower().tolist()
            print(f"[{campaign_id}] Resuming campaign, found {len(sent_emails)} emails already sent.")
        except pd.errors.EmptyDataError:
            sent_emails = []
        except Exception as e:
            print(f"[{campaign_id}] WARNING: Could not read sent log {sent_log_path}: {e}. Starting from scratch.")
            sent_emails = []

    sent_emails_set = {email.strip().lower() for email in sent_emails}

    contacts_to_send = _select_unique_pending_contacts(
        contact_data, sent_emails_set
    )

    contact_batches = [contacts_to_send]
    if source_type == 'airtable' and len(config.get('audiences') or []) == 4:
        eur_contacts = [
            contact for contact in contacts_to_send
            if contact.get('_audience_region') == 'EUR'
        ]
        usa_contacts = [
            contact for contact in contacts_to_send
            if contact.get('_audience_region') == 'USA'
        ]
        if len(eur_contacts) + len(usa_contacts) != len(contacts_to_send):
            config['status'] = 'Error - Audience Region Missing'
            storage.save_campaign(campaign_id, config, serialize_unknown=True)
            _sync_remote_campaign_status(campaign_id, config['status'])
            return
        contact_batches = [eur_contacts, usa_contacts]

    total_contacts_to_send = len(contacts_to_send)
    print(f"[{campaign_id}] Emails pending in this run: {total_contacts_to_send}")

    sent_count_this_run = 0
    failed_contacts = []
    suppressed_emails_set: set[str] = set()

    if total_contacts_to_send == 0:
        print(f"[{campaign_id}] No new contacts to send. Finishing.")
    else:
        # Check if we have services
        if not gmail_services:
             print(f"[{campaign_id}] ERROR: No gmail services available for sending.")
             # Update status to error?
             return

        # Setup Concurrency
        contacts_queue = queue.Queue()

        # Shared state for threads
        log_lock = threading.Lock()
        stop_event = threading.Event()

        # Counters
        sent_count_lock = threading.Lock()
        failed_contacts_lock = threading.Lock()

        processed_count = 0
        processed_count_lock = threading.Lock()
        send_attempts: dict[str, int] = {}
        send_attempts_lock = threading.Lock()

        # Worker Function
        def email_worker(service: GmailService, worker_id: int):
            nonlocal sent_count_this_run, processed_count

            credential_name = os.path.basename(service.credentials_path)
            print(f"[{campaign_id}] Worker {worker_id} started using {credential_name}")

            while not stop_event.is_set():
                task_pending = False
                contact = None
                try:
                    # Retrieve contact
                    try:
                        contact = contacts_queue.get(timeout=1)
                        task_pending = True
                    except queue.Empty:
                        if contacts_queue.unfinished_tasks == 0:
                            break
                        continue

                    if _retry_should_yield_to_other_worker(
                        contact,
                        worker_id=worker_id,
                        worker_count=len(gmail_services),
                    ):
                        contacts_queue.put(contact)
                        contacts_queue.task_done()
                        task_pending = False
                        stop_event.wait(0.05)
                        continue

                    retry_not_before = contact.get("_retry_not_before")
                    if isinstance(retry_not_before, (int, float)):
                        time.sleep(max(0.0, retry_not_before - time.monotonic()))

                    # Status Check (Reading file)
                    try:
                         current_config = storage.load_campaign(campaign_id)
                         current_status = current_config.get('status', 'Unknown')

                         if current_status in _PAUSE_REQUESTED_STATUSES:
                             print(
                                 f"[{campaign_id}] PAUSE detected by Worker "
                                 f"{worker_id}."
                             )
                             stop_event.set()
                             contacts_queue.task_done()
                             task_pending = False
                             break

                         elif current_status == "Cancelled":
                             print(f"[{campaign_id}] CANCELLED detected by Worker {worker_id}.")
                             stop_event.set()
                             contacts_queue.task_done()
                             task_pending = False
                             break

                         elif current_status != "Sending":
                             print(f"[{campaign_id}] Unexpected status '{current_status}'. Stopping.")
                             stop_event.set()
                             contacts_queue.task_done()
                             task_pending = False
                             break

                    except Exception as status_error:
                        print(
                            f"[{campaign_id}] Could not verify campaign status; "
                            f"worker {worker_id} is stopping: {status_error}"
                        )
                        stop_event.set()
                        contacts_queue.task_done()
                        task_pending = False
                        break

                    if stop_event.is_set():
                        contacts_queue.task_done()
                        task_pending = False
                        break

                    # Processing
                    email = contact.get('Email')
                    name = contact.get('Name', 'Valued Supporter')
                    normalized_email = email.strip().lower()
                    with send_attempts_lock:
                        attempt_number = send_attempts.get(normalized_email, 0) + 1
                        send_attempts[normalized_email] = attempt_number

                    with processed_count_lock:
                        processed_count += 1
                        current_processed = processed_count

                    print(f"[{campaign_id}] Worker {worker_id} processing {current_processed}/{total_contacts_to_send}: {email}")

                    html_body_personalized = html_body_template.replace("{{name}}", name).replace("*|FNAME|*", name)
                    html_body_personalized = personalize_donor_html(html_body_personalized, contact, config)

                    prepared_delivery_id = None
                    html_body_to_send = html_body_personalized
                    extra_headers = None
                    try:
                        recipient_suppressed = (
                            tracking_service.is_suppressed(email, ignore_unsubscribe=True)
                            if send_to_unsubscribed
                            else tracking_service.is_suppressed(email)
                        )
                        if recipient_suppressed:
                            print(
                                f"[{campaign_id}] Worker {worker_id} skipped a "
                                "suppressed recipient."
                            )
                            with failed_contacts_lock:
                                suppressed_emails_set.add(email.strip().lower())
                            contacts_queue.task_done()
                            task_pending = False
                            continue
                        prepared_email = tracking_service.prepare_email(
                            campaign_id=campaign_id,
                            recipient_email=email,
                            html_body=html_body_personalized,
                            click_tracking_enabled=click_tracking_enabled,
                        )
                        prepared_delivery_id = prepared_email.delivery_id
                        html_body_to_send = prepared_email.html_body
                        if prepared_email.already_sent:
                            try:
                                with log_lock:
                                    storage.append_sent_email(campaign_id, email)
                                    sent_emails_set.add(email.strip().lower())
                                print(
                                    f"[{campaign_id}] Recovered sent ledger for "
                                    f"an already accepted Gmail delivery."
                                )
                            except Exception as log_error:
                                print(
                                    f"[{campaign_id}] CRITICAL: already sent "
                                    f"delivery could not be recovered in the "
                                    f"resume ledger: {log_error}"
                                )
                                with failed_contacts_lock:
                                    failed_contacts.append(
                                        {
                                            "email": email,
                                            "reason": (
                                                "Sent but delivery ledger recovery failed"
                                            ),
                                            "account": credential_name,
                                        }
                                    )
                                stop_event.set()
                            contacts_queue.task_done()
                            task_pending = False
                            if stop_event.is_set():
                                break
                            continue
                        unsubscribe_url = (
                            f"{public_api_base_url}/api/v1/email-tracking/"
                            "unsubscribe/"
                            f"{quote(prepared_email.unsubscribe_token, safe='')}"
                        )
                        html_body_to_send = append_unsubscribe_footer(
                            html_body_to_send,
                            unsubscribe_url,
                        )
                        extra_headers = {
                            "List-Unsubscribe": f"<{unsubscribe_url}>",
                            "List-Unsubscribe-Post": (
                                "List-Unsubscribe=One-Click"
                            ),
                        }
                    except Exception as tracking_error:
                        print(
                            f"[{campaign_id}] Worker {worker_id} could not "
                            f"prepare compliant delivery: {tracking_error}"
                        )
                        with failed_contacts_lock:
                            failed_contacts.append(
                                {
                                    "email": email,
                                    "reason": "Compliance preparation failed",
                                    "account": credential_name,
                                }
                            )
                        stop_event.set()
                        contacts_queue.task_done()
                        task_pending = False
                        break

                    success = False
                    send_result = None
                    try:
                        send_kwargs = {
                            "to_email": email,
                            "subject": subject,
                            "html_body": html_body_to_send,
                        }
                        if extra_headers is not None:
                            send_kwargs["extra_headers"] = extra_headers
                        send_result = service.send_email(
                            **send_kwargs
                        )
                        success = bool(send_result)
                    except Exception as e_send:
                        logger.warning(
                            "Campaign Gmail send raised exception=%s",
                            type(e_send).__name__,
                        )

                    if success:
                        print(f"  -> Worker {worker_id}: SUCCESS {email}")

                        delivery_logged = False
                        gmail_message_id = getattr(
                            send_result, "message_id", None
                        )
                        if not isinstance(gmail_message_id, str) or not gmail_message_id.strip():
                            with failed_contacts_lock:
                                failed_contacts.append(
                                    {
                                        "email": email,
                                        "reason": (
                                            "Gmail acceptance missing message ID"
                                        ),
                                        "account": credential_name,
                                    }
                                )
                            stop_event.set()
                            contacts_queue.task_done()
                            task_pending = False
                            break
                        gmail_message_id = gmail_message_id.strip()

                        with log_lock:
                            try:
                                storage.append_sent_email(
                                    campaign_id,
                                    email,
                                    gmail_message_id=gmail_message_id,
                                )
                                sent_emails_set.add(email.strip().lower())
                                delivery_logged = True
                            except Exception as log_error:
                                print(
                                    f"[{campaign_id}] CRITICAL: Gmail acceptance "
                                    f"could not be recorded in the resume ledger; "
                                    f"stopping campaign: {log_error}"
                                )
                                with failed_contacts_lock:
                                    failed_contacts.append({
                                        "email": email,
                                        "reason": "Sent but delivery ledger write failed",
                                        "account": credential_name,
                                    })
                                stop_event.set()

                        try:
                            tracking_service.mark_delivery_sent(
                                prepared_delivery_id,
                                sender_account=credential_name,
                                gmail_message_id=gmail_message_id,
                            )
                        except Exception as tracking_error:
                            print(
                                f"[{campaign_id}] CRITICAL: Gmail accepted the "
                                f"message but delivery state could not be "
                                f"recorded; stopping campaign: {tracking_error}"
                            )
                            with failed_contacts_lock:
                                failed_contacts.append(
                                    {
                                        "email": email,
                                        "reason": (
                                            "Sent but delivery state write failed"
                                        ),
                                        "account": credential_name,
                                    }
                                )
                            stop_event.set()

                        if delivery_logged:
                            with sent_count_lock:
                                sent_count_this_run += 1

                        # Short sleep per account to handle rate limits nicely
                        # With 18+ accounts, we slow this down significantly to keep global rate safe
                        # 12-25s sleep per account = ~2.5 - 5 emails/minute per account
                        # Total system speed with 18 accounts: ~60 emails/minute (approx 1/sec global)
                        time.sleep(random.uniform(12.0, 25.0))
                    else:
                        print(f"  -> Worker {worker_id}: FAILED {email}")
                        failure_reason = (
                            getattr(send_result, "error", None) or "Send failed"
                        )
                        if (
                            getattr(send_result, "retryable", False) is True
                            and attempt_number < 3
                            and not stop_event.is_set()
                        ):
                            base_delay = 5.0 if attempt_number == 1 else 30.0
                            retry_delay = base_delay + random.uniform(0.0, 1.0)
                            retry_contact = dict(contact)
                            retry_contact["_retry_not_before"] = (
                                time.monotonic() + retry_delay
                            )
                            retry_contact["_retry_avoid_worker_id"] = worker_id
                            contacts_queue.put(retry_contact)
                            print(
                                f"[{campaign_id}] Retrying transient failure for "
                                f"{email}: attempt {attempt_number + 1}/3 in "
                                f"{retry_delay:.1f}s"
                            )
                            contacts_queue.task_done()
                            task_pending = False
                            continue
                        if prepared_delivery_id is not None:
                            try:
                                tracking_service.mark_delivery_failed(
                                    prepared_delivery_id,
                                    sender_account=credential_name,
                                    failure_reason=failure_reason,
                                )
                            except Exception as tracking_error:
                                print(
                                    f"[{campaign_id}] CRITICAL: failed delivery state "
                                    f"could not be recorded: {tracking_error}"
                                )
                                stop_event.set()
                        with failed_contacts_lock:
                            failed_contacts.append({"email": email, "reason": failure_reason, "account": credential_name})
                        time.sleep(random.uniform(30.0, 60.0))

                    contacts_queue.task_done()
                    task_pending = False

                except Exception as e_worker:
                    print(f"[{campaign_id}] Worker {worker_id} crashed: {e_worker}")
                    traceback.print_exc()
                    if task_pending:
                        contacts_queue.task_done()
                    with failed_contacts_lock:
                        failed_contacts.append(
                            {
                                "email": contact.get("Email", "")
                                if isinstance(contact, dict)
                                else "",
                                "reason": "Worker failed unexpectedly",
                                "account": credential_name,
                            }
                        )
                    stop_event.set()

        # All Airtable audiences run as EUR and USA phases. Other selections
        # keep their original single queue; workers still run in parallel.
        for batch in contact_batches:
            if stop_event.is_set():
                break
            if not batch:
                continue
            for contact in batch:
                contacts_queue.put(contact)

            threads = []
            for i, service in enumerate(gmail_services):
                t = threading.Thread(target=email_worker, args=(service, i+1))
                t.daemon = True
                t.start()
                threads.append(t)

            print(f"[{campaign_id}] Launched {len(threads)} worker threads.")

            for t in threads:
                t.join()

    if (
        storage.load_campaign(campaign_id).get("status")
        in _PAUSE_REQUESTED_STATUSES
    ):
        return True

    # --- INICIO: REEMPLAZO de Actualización Final de Estado ---
    print(f"[{campaign_id}] Campaña finalizada.")
    final_sent_count = len(sent_emails_set) # Conteo final desde el conjunto actualizado
    print(f"  - Emails enviados en esta ejecución: {sent_count_this_run}")
    print(f"  - Total emails enviados (incluyendo anteriores): {final_sent_count}")
    print(f"  - Total contactos en lista original: {len(contact_data)}")
    print(f"  - Fallos registrados en esta ejecución: {len(failed_contacts)}")
    print(f"  - Omitidos por supresión: {len(suppressed_emails_set)}")
    # Opcional: Guardar los fallos en un archivo de log separado
    # if failed_contacts:
    #     failure_log_path = os.path.join(SENT_LOGS_DIR, f"failed_{campaign_id}.json")
    #     try:
    #         with open(failure_log_path, 'w') as f_fail:
    #             json.dump(failed_contacts, f_fail, indent=4)
    #     except Exception as e_fail_log:
    #          print(f"[{campaign_id}] ADVERTENCIA: No se pudo guardar el log de fallos: {e_fail_log}")


    # Determinar estado final con lógica mejorada
    final_status = 'Unknown' # Estado inicial por si acaso
    if not contact_data:
        final_status = 'Completed - No Contacts'
    else:
        # Calcular total de contactos válidos (con email)
        valid_contacts_count = len({
            c.get('Email').strip().lower()
            for c in contact_data
            if c.get('Email')
            and isinstance(c.get('Email'), str)
            and c.get('Email').strip()
        })
        completed_outcomes_count = final_sent_count + len(suppressed_emails_set)
        if completed_outcomes_count == valid_contacts_count:
            final_status = 'Completed'
        elif completed_outcomes_count > 0:
            final_status = 'Completed with Errors'
        elif failed_contacts: # Si no se envió ninguno pero hubo fallos registrados
            final_status = 'Error - Sending Failed'
        else: # Si no había contactos válidos para enviar desde el principio
            final_status = 'Completed - No Valid Contacts to Send'


    config['status'] = final_status
    config['completedAt'] = datetime.now().isoformat() # Guardar fecha/hora de finalización
    config['sent_count_final'] = final_sent_count # Guardar conteo final real
    config['suppressed_count_final'] = len(suppressed_emails_set)

    try:
        storage.save_campaign(campaign_id, config, serialize_unknown=True)
        print(f"[{campaign_id}] Estado final guardado en local como: {final_status}")

        # Sincronizar con Supabase DB
        service = get_email_sender_service()
        service.update_campaign(campaign_id, {
            'status': final_status,
            'completed_at': config['completedAt'],
            'sent_count_final': final_sent_count
        })
        print(f"[{campaign_id}] Estado final guardado en Supabase como: {final_status}")
    except Exception as e:
        print(f"[{campaign_id}] ADVERTENCIA: No se pudo guardar el estado final '{final_status}': {e}")
    # --- FIN: REEMPLAZO de Actualización Final de Estado ---

    # El comentario '# --- Fin función ---' sigue siendo válido después de este bloque.
    # --- 5. Finalizar y Actualizar Estado ---
    # (El estado ya se actualizó correctamente en el bloque anterior)
    print(f"[{campaign_id}] Campaign finished. Sent {sent_count_this_run} emails in this run. Total sent (cumulative): {final_sent_count}/{len(contact_data)}")


def run_campaign_task(campaign_id: str, launch_id: Optional[str] = None):
    """Run one reserved campaign execution and always release its launch lock."""
    storage = _get_campaign_storage()
    if launch_id is None:
        try:
            launch_id = prepare_campaign_launch(
                campaign_id, refresh_airtable=False
            )
        except Exception as error:
            _sync_remote_campaign_status(campaign_id, "Scheduled")
            detail = getattr(error, "detail", str(error))
            print(f"[{campaign_id}] Launch skipped: {detail}")
            return
    elif not storage.owns_launch_lock(campaign_id, launch_id):
        print(f"[{campaign_id}] Launch skipped: execution lock is not owned.")
        return

    pause_ready = False
    try:
        pause_ready = _run_campaign_task_unlocked(campaign_id, launch_id) is True
    except Exception as error:
        print(f"[{campaign_id}] Unexpected campaign failure: {error}")
        try:
            config = storage.load_campaign(campaign_id)
            config["status"] = "Interrupted"
            config["interrupted_at"] = datetime.now().isoformat()
            storage.save_campaign(campaign_id, config, serialize_unknown=True)
            _sync_remote_campaign_status(campaign_id, "Interrupted")
        except Exception as recovery_error:
            print(f"[{campaign_id}] Could not persist interrupted state: {recovery_error}")
    finally:
        lock_released = storage.release_launch_lock(campaign_id, launch_id)
        if pause_ready and (
            lock_released or not storage.is_launch_locked(campaign_id)
        ):
            try:
                _finalize_campaign_pause(campaign_id, storage)
            except Exception as pause_error:
                print(
                    f"[{campaign_id}] Could not persist paused state after "
                    f"releasing the execution lock: {pause_error}"
                )


# --- Fin función ---


def _persist_created_campaign_or_rollback(
    storage: CampaignFileStorage,
    campaign_id: str,
    campaign_config: Dict[str, Any],
) -> None:
    """Keep local campaign files only when the scheduling record is durable."""
    service = get_email_sender_service()
    try:
        service.create_campaign(campaign_config)
    except Exception as error:
        try:
            persisted_campaign = service.get_campaign(campaign_id)
        except Exception as verification_error:
            logger.warning(
                "[%s] Could not verify campaign after create failure: %s",
                campaign_id,
                type(verification_error).__name__,
            )
        else:
            if (
                isinstance(persisted_campaign, dict)
                and persisted_campaign.get("id") == campaign_id
            ):
                logger.warning(
                    "[%s] Campaign insert raised but the committed row was confirmed",
                    campaign_id,
                )
                return

        logger.exception("[%s] Supabase campaign creation failed", campaign_id)
        try:
            deletion = storage.delete_campaign_files(campaign_id)
            if deletion.errors:
                logger.error(
                    "[%s] Campaign creation rollback was incomplete: %s",
                    campaign_id,
                    "; ".join(deletion.errors),
                )
        except Exception:
            logger.exception("[%s] Campaign creation rollback failed", campaign_id)
        raise HTTPException(
            status_code=503,
            detail="Unable to save campaign. Try again.",
        ) from error

# --- Reemplaza la función create_campaign existente ---
@router.post("/sender/campaigns", status_code=201, response_model=Dict[str, Any])
def create_campaign(
    req: CampaignRequest, # Usa el nuevo modelo
    current_user: str = Depends(get_current_user)
    ):
    """
    Crea una campaña: Define la fuente de contactos (Airtable o CSV)
    y guarda la configuración inicial. Si es Airtable, obtiene los contactos.
    """
    airtable_service = AirtableService() # Instancia local
    storage = _get_campaign_storage()

    try:
        validate_campaign_personalization(req.model_dump())
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    campaign_id = (
        f"Campaign_{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}"
        f"_{uuid4().hex[:8]}"
    )
    target_contacts_list = [] # Inicializa lista vacía
    total_contacts = 0

    if req.source_type == "airtable":
        try:
            branches = _request_audiences(req)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        try:
            resolution = airtable_service.resolve_campaign_audiences(branches, req.segment)
        except AirtableCampaignQueryError as error:
            raise HTTPException(
                status_code=502,
                detail="Unable to load Airtable audience. Try again.",
            ) from error
        if req.scheduled_at is not None and resolution.total_unique == 0:
            raise HTTPException(
                status_code=422,
                detail="Scheduled campaigns require at least one eligible recipient.",
            )
        campaign_config = req.model_dump(exclude={"audiences"})
        campaign_config.update({
            "id": campaign_id,
            "status": "Scheduled" if req.scheduled_at else "Draft",
            "createdAt": datetime.now().isoformat(),
            "audiences": serialize_audiences(branches),
            "target_count": resolution.total_unique,
            "region": branches[0].region if len(branches) == 1 else None,
            "is_bounced": branches[0].is_bounced if len(branches) == 1 else None,
        })
        storage.write_target_contacts(campaign_id, resolution.contacts)
        storage.save_campaign(campaign_id, campaign_config, serialize_unknown=True)
        _persist_created_campaign_or_rollback(
            storage, campaign_id, campaign_config
        )
        return campaign_config

    # --- Lógica Condicional para obtener contactos ---
    if req.source_type == 'airtable':
        # Valida que los campos requeridos para Airtable estén presentes
        if req.region is None or req.is_bounced is None:
            raise HTTPException(
                status_code=400,
                detail="Region and is_bounced are required for Airtable source type."
            )
        print(f"Fetching contacts from Airtable for campaign {campaign_id} (Region: {req.region}, Bounced: {req.is_bounced}, Segment: {req.segment})")
        # Llama a la función actualizada que ya incluye el filtro 'Stage'
        target_contacts_list = airtable_service.get_campaign_contacts(
            region=req.region,
            is_bounced=req.is_bounced,
            segment=req.segment or "standard" # ✅ Pasa el segmento
        )
        total_contacts = len(target_contacts_list)
    elif req.source_type == 'csv':
        # Por ahora, solo preparamos. La lógica de carga y mapeo vendrá después.
        print(f"Campaign {campaign_id} created with CSV source type. Contact list will be processed later.")
        total_contacts = 0 # Se actualizará cuando se suba y procese el CSV
    else:
        raise HTTPException(
            status_code=400,
            detail="Invalid source_type. Must be 'airtable' or 'csv'."
        )
    # --- Fin Lógica Condicional ---

    # Guarda la lista de emails (si existe) en el archivo de targets
    storage.write_target_contacts(campaign_id, target_contacts_list)

    # Guarda la configuración completa de la campaña
    # Determinar estado basado en scheduled_at
    initial_status = 'Scheduled' if req.scheduled_at else 'Draft'
    campaign_config = req.model_dump() # Guarda todo lo recibido
    campaign_config.update({
        'id': campaign_id,
        'status': initial_status,
        'createdAt': datetime.now().isoformat(),
        'target_count': total_contacts
    })
    storage.save_campaign(campaign_id, campaign_config, serialize_unknown=True)

    # Guardar en Supabase para scheduling. A failed remote save must not leave a
    # campaign that only exists locally and can never be claimed by the scheduler.
    _persist_created_campaign_or_rollback(storage, campaign_id, campaign_config)
    print(f"[{campaign_id}] Saved to Supabase (status: {initial_status})")

    return campaign_config

@router.get("/sender/campaigns", response_model=Dict[str, Any])
def list_campaigns(
    page_size: int = Query(15, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: str = Depends(get_current_user),
):
    """
    Lista una página de campañas en disco con progreso.
    """
    page = _get_campaign_storage().list_campaigns_with_progress(
        page_size=page_size,
        offset=offset,
    )
    campaign_ids = [
        item.get("id") for item in page["items"] if item.get("id")
    ]
    if campaign_ids:
        try:
            summaries = get_email_tracking_service().campaign_summaries(campaign_ids)
            for item in page["items"]:
                campaign_id = item.get("id")
                if campaign_id in summaries:
                    item["performance"] = summaries[campaign_id]
        except Exception as error:
            logger.warning("Campaign tracking summaries unavailable: %s", error)
    return page

@router.get("/sender/campaigns/{campaign_id}/details")
def get_campaign_details(
    campaign_id: str,
    current_user: str = Depends(get_current_user),
    include_delivery: bool = False,
):
    """
    Detalles de envíos por contacto.
    """
    storage = _get_campaign_storage()
    if not storage.campaign_exists(campaign_id):
        raise HTTPException(status_code=404, detail="Campaign not found")
    if not include_delivery:
        return storage.get_campaign_details(campaign_id)

    details = storage.load_campaign(campaign_id)
    ledger = None
    try:
        ledger = get_email_sender_service().get_campaign_delivery_rows(campaign_id)
    except Exception as error:
        logger.warning("[%s] Campaign delivery ledger unavailable (%s)", campaign_id, type(error).__name__)
    return {
        "details": details,
        "delivery": build_campaign_delivery_report(
            storage, campaign_id, details, ledger,
        ),
    }


def _scan_campaign_bounce_report(
    storage: CampaignFileStorage,
    campaign_id: str,
    reports: CampaignBounceReports,
    started: float,
) -> None:
    snapshot = None
    try:
        details = storage.load_campaign(campaign_id)
        service = get_email_sender_service()
        rows = service.get_campaign_delivery_rows(campaign_id)
        report = build_campaign_delivery_report(storage, campaign_id, details, rows)
        manager = get_credentials_manager()
        credentials = {account["id"]: account["path"] for account in manager.list_accounts()}
        mailboxes = read_sender_mailboxes(storage.campaign_data_dir / ".gmail-pacing.sqlite3")
        snapshot = scan_campaign_bounces(rows, report["sent"], credentials, mailboxes)
        reasons = snapshot.get("bounce_reasons_by_delivery_id") or {}
        if reasons:
            try:
                service.record_campaign_bounces(campaign_id, reasons, snapshot["checked_at"])
            except Exception as history_error:
                snapshot["history_saved"] = False
                logger.warning("[%s] Bounce history could not be saved (%s)", campaign_id, type(history_error).__name__)
    except Exception as error:
        logger.warning("[%s] Bounce report could not be refreshed (%s)", campaign_id, type(error).__name__)
    finally:
        reports.finish(campaign_id, started, snapshot)


@router.get("/sender/campaigns/{campaign_id}/bounce-report", response_model=Dict[str, Any])
def get_campaign_bounce_report(campaign_id: str, current_user: str = Depends(get_current_user)):
    storage = _get_campaign_storage()
    if not storage.campaign_exists(campaign_id):
        raise HTTPException(status_code=404, detail="Campaign not found")
    return CampaignBounceReports(storage.campaign_data_dir).read(campaign_id)


@router.post("/sender/campaigns/{campaign_id}/bounce-report", status_code=202)
def refresh_campaign_bounce_report(
    campaign_id: str,
    background_tasks: BackgroundTasks,
    current_user: str = Depends(get_current_user),
):
    storage = _get_campaign_storage()
    if not storage.campaign_exists(campaign_id):
        raise HTTPException(status_code=404, detail="Campaign not found")
    reports = CampaignBounceReports(storage.campaign_data_dir)
    started = reports.claim(campaign_id)
    if started is not None:
        background_tasks.add_task(_scan_campaign_bounce_report, storage, campaign_id, reports, started)
    return reports.read(campaign_id)


@router.get("/sender/campaigns/{campaign_id}/report", response_model=Dict[str, Any])
def get_campaign_report(
    campaign_id: str,
    current_user: str = Depends(get_current_user),
):
    storage = _get_campaign_storage()
    try:
        storage.validate_campaign_id(campaign_id)
    except InvalidCampaignIdError as error:
        raise HTTPException(status_code=422, detail="Invalid campaign ID.") from error
    if not storage.campaign_exists(campaign_id):
        raise HTTPException(status_code=404, detail="Campaign not found")
    try:
        return get_email_tracking_service().campaign_report(campaign_id)
    except Exception as error:
        logger.error(
            "Unable to build tracking report for %s",
            campaign_id,
            exc_info=True,
        )
        raise HTTPException(
            status_code=503,
            detail="Campaign engagement report is temporarily unavailable.",
        ) from error

@router.put("/sender/campaigns/{campaign_id:path}", response_model=Dict[str, Any])
def update_campaign(
    campaign_id: str,
    req: CampaignUpdateRequest,
    current_user: str = Depends(get_current_user)
):
    """
    Actualiza la configuración de una campaña existente.
    """
    storage = _get_campaign_storage()
    owner_id = None
    try:
        storage.validate_campaign_id(campaign_id)
        if not storage.campaign_exists(campaign_id):
            raise HTTPException(status_code=404, detail="Campaign not found")

        owner_id = storage.acquire_launch_lock(campaign_id)
        if owner_id is None:
            raise HTTPException(
                status_code=409,
                detail="Campaign is currently active or being updated.",
            )

        config = storage.load_campaign(campaign_id)
        config.setdefault("click_tracking_enabled", False)
        config.setdefault("send_to_unsubscribed", False)
        # Save the complete template snapshot together with its phrase settings.
        for key, value in req.model_dump(exclude_unset=True).items():
            if key in {"audiences", "region", "is_bounced", "segment"}:
                continue
            if value is not None or key == "scheduled_at":
                config[key] = (value.isoformat() if value else None) if key == "scheduled_at" else value
        proposed_config = {**config, **{
            key: value for key, value in req.model_dump(exclude_unset=True).items()
            if key == "segment" and value is not None
        }}
        try:
            validate_campaign_personalization(proposed_config)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error
        request_fields = req.model_fields_set
        audience_filters_changed = bool(
            {"audiences", "region", "is_bounced", "segment"} & request_fields
        )
        if config.get("source_type") == "airtable" and audience_filters_changed:
            try:
                if req.audiences is not None:
                    branches = _request_audiences(req)
                elif {"region", "is_bounced"} & request_fields:
                    branches = normalize_audiences(
                        None,
                        legacy_region=(
                            req.region
                            if "region" in request_fields
                            else config.get("region")
                        ),
                        legacy_is_bounced=(
                            req.is_bounced
                            if "is_bounced" in request_fields
                            else config.get("is_bounced")
                        ),
                    )
                else:
                    branches = normalize_audiences(
                        config.get("audiences"),
                        legacy_region=config.get("region"),
                        legacy_is_bounced=config.get("is_bounced"),
                    )
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error
            segment = req.segment or config.get("segment") or "standard"
            if req.send_to_unsubscribed is not None:
                config["send_to_unsubscribed"] = req.send_to_unsubscribed
            try:
                resolution = AirtableService().resolve_campaign_audiences(
                    branches, segment
                )
            except AirtableCampaignQueryError as error:
                raise HTTPException(
                    status_code=502,
                    detail="Unable to load Airtable audience. Try again.",
                ) from error
            if config.get("scheduled_at") is not None and resolution.total_unique == 0:
                raise HTTPException(
                    status_code=422,
                    detail="Scheduled campaigns require at least one eligible recipient.",
                )
            config.update({
                "audiences": serialize_audiences(branches),
                "target_count": resolution.total_unique,
                "region": branches[0].region if len(branches) == 1 else None,
                "is_bounced": branches[0].is_bounced if len(branches) == 1 else None,
                "segment": segment,
                "last_updated": datetime.now().isoformat(),
            })
            try:
                storage.commit_audience_update(
                    campaign_id,
                    config,
                    resolution.contacts,
                    owner_id=owner_id,
                )
            except CampaignMutationLockedError as error:
                raise HTTPException(
                    status_code=409,
                    detail="Campaign is currently active or being updated.",
                ) from error
            try:
                remote_fields = [
                    "campaign_name", "subject", "html_body", "sender_config",
                    "scheduled_at", "status", "region", "is_bounced", "segment",
                    "audiences", "target_count", "click_tracking_enabled",
                    "send_to_unsubscribed",
                    "donor_singular_phrase", "donor_plural_phrase",
                ]
                get_email_sender_service().update_campaign(
                    campaign_id, {key: config[key] for key in remote_fields if key in config}
                )
            except Exception as error:
                print(f"Supabase update error: {error}")
            return config


        update_data = req.model_dump(exclude_unset=True)
        for key, value in update_data.items():
            if value is not None or key == 'scheduled_at':
                if key == 'scheduled_at':
                    config[key] = value.isoformat() if value else None
                else:
                    config[key] = value

        if (
            config.get("source_type") == "airtable"
            and config.get("scheduled_at") is not None
            and not config.get("target_count")
        ):
            raise HTTPException(
                status_code=422,
                detail="Scheduled campaigns require at least one eligible recipient.",
            )

        config['last_updated'] = datetime.now().isoformat()

        # update status based on scheduled_at if status was Draft or Scheduled or Ready
        if config.get('status') in ['Draft', 'Scheduled', 'Ready']:
            if config.get('mapping') and config.get('source_type') == 'csv':
                 config['status'] = 'Scheduled' if config.get('scheduled_at') else 'Ready'
            elif config.get('source_type') == 'airtable':
                 config['status'] = 'Scheduled' if config.get('scheduled_at') else 'Ready'

        storage.save_campaign(campaign_id, config, serialize_unknown=True)

        # Intentar actualizar supabase
        try:
            service = get_email_sender_service()
            supabase_update = {k: v for k, v in config.items() if k in ['campaign_name', 'subject', 'html_body', 'sender_config', 'scheduled_at', 'status', 'region', 'is_bounced', 'segment', 'click_tracking_enabled', 'send_to_unsubscribed', 'donor_singular_phrase', 'donor_plural_phrase']}
            service.update_campaign(campaign_id, supabase_update)
        except Exception as e:
            print(f"Supabase update error: {e}")

        return config
    except InvalidCampaignIdError as error:
        raise HTTPException(
            status_code=422, detail="Invalid campaign ID."
        ) from error
    except HTTPException:
        raise
    except Exception:
        logger.exception("Campaign update failed for %s", campaign_id)
        raise HTTPException(
            status_code=500,
            detail="Unable to update campaign. Try again.",
        )
    finally:
        if owner_id is not None:
            storage.release_launch_lock(campaign_id, owner_id)


@router.post("/sender/campaigns/{campaign_id}/launch")
def launch_campaign(
    campaign_id: str,
    background_tasks: BackgroundTasks,
    current_user: str = Depends(get_current_user)):
    """
    Lanza la tarea de envío para una campaña.
    """
    storage = _get_campaign_storage()
    rollback_config: Dict[str, Any] = {}
    launch_id = prepare_campaign_launch(
        campaign_id, rollback_config=rollback_config
    )
    try:
        background_tasks.add_task(run_campaign_task, campaign_id, launch_id)
    except Exception:
        try:
            storage.save_campaign(
                campaign_id, rollback_config, serialize_unknown=True
            )
        finally:
            storage.release_launch_lock(campaign_id, launch_id)
        raise
    return {
        "message": f"Campaign '{campaign_id}' has been queued for launch.",
        "status": "Launching",
    }



# --- Añade esta NUEVA función/endpoint al final del archivo ---
@router.post("/sender/campaigns/{campaign_id}/upload-csv", response_model=Dict[str, Any])
async def upload_campaign_csv(
    campaign_id: str,
    csv_file: UploadFile = File(...), # Recibe el archivo como form data
    current_user: str = Depends(get_current_user)
):
    """
    Recibe un archivo CSV para una campaña existente de tipo 'csv'.
    Guarda el archivo y actualiza la configuración de la campaña.
    """
    storage = _get_campaign_storage()
    campaign_file_path = storage.campaign_path(campaign_id)

    # --- Validación 1: Existe la campaña? ---
    if not storage.campaign_exists(campaign_id):
        raise HTTPException(status_code=404, detail="Campaign configuration not found.")

    # --- Cargar configuración y Validación 2: Es de tipo CSV? ---
    try:
        campaign_config = storage.load_campaign(campaign_id)
        if campaign_config.get('source_type') != 'csv':
            raise HTTPException(
                status_code=400,
                detail="This campaign was not created with source_type 'csv'."
            )
        # Opcional: Validar si la campaña ya está 'Sending' o 'Completed'
        if campaign_config.get('status') not in ['Draft', 'Scheduled', 'Ready']:
             raise HTTPException(
                status_code=400,
                detail=f"Cannot upload CSV for campaign with status '{campaign_config.get('status')}'."
            )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error reading campaign config: {e}")

    # --- Validación 3: Es realmente un archivo CSV? ---
    if not csv_file.filename.lower().endswith('.csv') or csv_file.content_type != 'text/csv':
         raise HTTPException(
            status_code=400,
            detail="Invalid file type. Please upload a .csv file."
        )

    # --- Guardar el archivo CSV ---
    # Usamos el nombre estandarizado target_{campaign_id}.csv
    try:
        target_csv_path = storage.save_uploaded_csv(campaign_id, csv_file.file)
        print(f"Archivo CSV guardado en: {target_csv_path}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not save uploaded CSV file: {e}")
    finally:
        await csv_file.close() # Cierra el archivo subido

    # --- Actualizar la configuración JSON de la campaña ---
    # Podríamos leer el CSV aquí para contar filas, pero lo haremos en el mapeo
    # Por ahora, solo guardamos el nombre original del archivo subido
    campaign_config['csv_filename'] = csv_file.filename
    # Podríamos resetear el target_count aquí si quisiéramos
    # campaign_config['target_count'] = 0 # O se calculará después del mapeo

    try:
        storage.save_campaign(campaign_id, campaign_config)
    except Exception as e:
        # Si falla al actualizar el JSON, idealmente deberíamos borrar el CSV guardado
        # (rollback), pero por simplicidad ahora solo reportamos el error.
         print(f"Error updating campaign config file {campaign_file_path}: {e}")
         # Podríamos decidir si lanzar un error HTTP aquí o no
         # raise HTTPException(status_code=500, detail=f"Could not update campaign config: {e}")

    # Devuelve la configuración actualizada (o al menos un mensaje de éxito)
    # return campaign_config
    return {"message": f"CSV file '{csv_file.filename}' uploaded successfully for campaign {campaign_id}.", "target_path": str(target_csv_path)}



# --- Añade esta NUEVA función/endpoint al final del archivo ---
# --- Nuevo Modelo para Test ---
class TestEmailRequest(BaseModel):
    emails: List[str]
    subject: Optional[str] = None
    html_body: Optional[str] = None
    sender_config: Optional[Union[str, List[str]]] = None
    donor_singular_phrase: Optional[DonorPhrase] = None
    donor_plural_phrase: Optional[DonorPhrase] = None
    donor_preview_count: int = Field(default=1, ge=1, le=999999)


# --- Añade esta NUEVA función/endpoint ---
@router.post("/sender/campaigns/{campaign_id}/send-test", response_model=Dict[str, Any])
def send_test_email(
    campaign_id: str,
    req: TestEmailRequest,
    current_user: str = Depends(get_current_user)
):
    """
    Envía un correo de prueba a la lista de emails proporcionada.
    Usa la configuración proporcionada (overrides) o la guardada en disco.
    """
    campaign_file_path = os.path.join(CAMPAIGN_DATA_DIR, f"{campaign_id}.json")

    # 1. Cargar Configuración Base (si existe)
    config = {}
    if os.path.exists(campaign_file_path):
        try:
            with open(campaign_file_path, 'r') as f:
                config = json.load(f)
        except Exception as e:
            print(f"[{campaign_id}] Warning: Could not read config file: {e}")

    # 2. Determinar valores a usar (Request > Config > Default)
    subject = req.subject if req.subject is not None else config.get('subject', '(No Subject)')
    html_body_template = req.html_body if req.html_body is not None else config.get('html_body', '<p>Error: Email body missing.</p>')
    sender_config = req.sender_config if req.sender_config is not None else config.get('sender_config', 'all')
    html_body_template = preview_donor_html(
        html_body_template, {**config, **req.model_dump(exclude_none=True)}, count=req.donor_preview_count,
    )

    # 3. Cargar Servicios de Gmail
    gmail_services = []
    if credentials_manager_instance:
        try:
            gmail_services = credentials_manager_instance.get_gmail_services(sender_config)
        except Exception as e:
            print(f"[{campaign_id}] Test Send Error: {e}")

    if not gmail_services:
        raise HTTPException(status_code=500, detail="No valid sender accounts found for this campaign configuration.")

    results = deliver_test_emails(
        emails=req.emails,
        subject=subject,
        html_body=html_body_template,
        gmail_services=gmail_services,
        mode="campaign",
        campaign_id=campaign_id,
        sleep_between=time.sleep,
    )

    return {
        "message": "Test emails processed",
        "results": results
    }


# --- Nuevo Modelo para Test Ad-hoc ---
class AdhocTestRequest(DonorPhraseFields):
    emails: List[str]
    subject: str
    html_body: str
    sender_config: Optional[Union[str, List[str]]] = 'all'
    donor_preview_count: int = Field(default=1, ge=1, le=999999)


@router.post("/sender/send-test-adhoc", response_model=Dict[str, Any])
def send_test_email_adhoc(
    req: AdhocTestRequest,
    current_user: str = Depends(get_current_user)
):
    """
    Envía un correo de prueba sin necesidad de una campaña guardada.
    """
    # 1. Cargar Servicios de Gmail
    gmail_services = []
    if credentials_manager_instance:
        try:
            gmail_services = credentials_manager_instance.get_gmail_services(req.sender_config)
        except Exception as e:
            print(f"[AdhocTest] Error loading services: {e}")

    if not gmail_services:
        raise HTTPException(status_code=500, detail="No valid sender accounts found for this configuration.")

    results = deliver_test_emails(
        emails=req.emails,
        subject=req.subject,
        html_body=preview_donor_html(req.html_body, req.model_dump(), count=req.donor_preview_count),
        gmail_services=gmail_services,
        mode="adhoc",
        sleep_between=time.sleep,
    )

    return {
        "message": "Ad-hoc test emails processed",
        "results": results
    }


@router.get("/sender/campaigns/{campaign_id}/csv-preview", response_model=Dict[str, Any])
async def get_csv_preview(
    campaign_id: str,
    current_user: str = Depends(get_current_user)
):
    """
    Lee las primeras filas del archivo CSV asociado a una campaña
    para obtener las cabeceras o una muestra de los datos y detectar el delimitador.
    """
    storage = _get_campaign_storage()
    target_csv_path = storage.target_path(campaign_id)

    # --- Validaciones ---
    if not storage.campaign_exists(campaign_id) or not target_csv_path.exists():
        raise HTTPException(status_code=404, detail="Campaign or its CSV file not found.")

    try:
        campaign_config = storage.load_campaign(campaign_id)
        if campaign_config.get('source_type') != 'csv':
            raise HTTPException(status_code=400, detail="Campaign is not of type 'csv'.")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error reading campaign config: {e}")

    # --- Leer CSV y detectar cabeceras/muestra ---
    try:
    # --- Intenta leer con utf-8-sig primero ---
        first_row, second_row, delimiter = read_csv_preview_rows(target_csv_path)

        # --- El resto de la lógica (detección de header, etc.) sigue igual ---
        if first_row is None:
            raise HTTPException(status_code=400, detail="CSV file is empty.")

        has_header = False
        # ... (lógica de detección de header sin cambios) ...
        if second_row:
            first_row_is_text = all(not item.replace('.', '', 1).replace(',','',1).isdigit() for item in first_row if item) # Permitir comas en números
            if first_row_is_text:
                has_header = True

        column_options = []
        if has_header:
            column_options = first_row
            preview_data = second_row if second_row else []
            print(f"Detected header row: {column_options}")
        else:
            column_options = [f"Columna {i+1}" for i in range(len(first_row))]
            preview_data = first_row
            print(f"No header detected. Using generic names: {column_options}")

        preview_data = (preview_data + [''] * len(column_options))[:len(column_options)]

        return {
            "columns": column_options,
            "has_header": has_header,
            "preview_row": preview_data,
            "delimiter_detected": delimiter
        }

    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="CSV file not found after upload.") # Error más específico
    except Exception as e:
        print(f"Error reading CSV preview for {campaign_id}: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Could not read CSV preview: {e}")




# --- Añade esta NUEVA función/endpoint AL FINAL del archivo ---
@router.post("/sender/campaigns/{campaign_id}/save-mapping", response_model=Dict[str, Any])
async def save_csv_mapping(
    campaign_id: str,
    mapping_data: CSVMappingPayload, # Recibe los datos de mapeo validados
    current_user: str = Depends(get_current_user)
):
    """
    Guarda el mapeo de columnas CSV seleccionado por el usuario en el archivo
    de configuración de la campaña y actualiza el recuento total de contactos.
    """
    storage = _get_campaign_storage()
    target_csv_path = storage.target_path(campaign_id)

    # --- Validaciones (similares a /csv-preview) ---
    if not storage.campaign_exists(campaign_id) or not target_csv_path.exists():
        raise HTTPException(status_code=404, detail="Campaign or its CSV file not found.")

    try:
        campaign_config = storage.load_campaign(campaign_id)
        if campaign_config.get('source_type') != 'csv':
            raise HTTPException(status_code=400, detail="Campaign is not of type 'csv'.")
        if campaign_config.get('status') not in ['Draft', 'Scheduled', 'Ready']:
             raise HTTPException(status_code=400, detail=f"Mapping can only be saved for campaigns in 'Draft', 'Scheduled' or 'Ready' status (current: {campaign_config.get('status')}).")
        # Podríamos validar si el mapeo ya existe y qué hacer (¿sobrescribir?)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error reading campaign config: {e}")

    # --- Leer CSV para contar filas y validar columnas ---
    try:
        # Reutilizar la lógica de detección de delimitador de /csv-preview
        delimiter = ',' # Valor por defecto
        with open(target_csv_path, 'r', newline='', encoding='utf-8-sig') as csvfile_sniffer:
            sniffer = csv.Sniffer()
            try:
                sample = csvfile_sniffer.read(2048)
                dialect = sniffer.sniff(sample)
                delimiter = dialect.delimiter
            except csv.Error:
                pass # Usar coma por defecto si falla

        # Leer el CSV completo usando pandas para facilidad
        # Nota: Si los archivos son MUY grandes, podríamos necesitar leer línea por línea
        df = pd.read_csv(target_csv_path, delimiter=delimiter, dtype=str, keep_default_na=False) # Lee todo como texto

        total_rows = len(df)
        actual_header_row = df.columns.tolist() # Nombres reales de las columnas en el DataFrame

        # Validar si las columnas mapeadas existen realmente
        mapped_email_col = mapping_data.email_column
        mapped_name_col = mapping_data.name_column
        target_count = 0

        if mapping_data.has_header:
             # Si tiene header, los nombres mapeados deben existir en las columnas del DF
             if mapped_email_col not in actual_header_row:
                 raise HTTPException(status_code=400, detail=f"Mapped email column '{mapped_email_col}' not found in CSV header.")
             if mapped_name_col not in actual_header_row:
                 raise HTTPException(status_code=400, detail=f"Mapped name column '{mapped_name_col}' not found in CSV header.")
             # Contamos todas las filas EXCEPTO la cabecera
             target_count = total_rows # Pandas ya excluye el header del conteo de filas de datos
        else:
             # Si no tiene header, los nombres mapeados son "Columna X". Necesitamos el índice.
             try:
                 # Extraer el índice (Columna 1 -> 0, Columna 2 -> 1, ...)
                 email_col_index = int(mapped_email_col.split(' ')[-1]) - 1
                 name_col_index = int(mapped_name_col.split(' ')[-1]) - 1
                 num_columns = len(actual_header_row) # Pandas asigna índices numéricos como cabecera si no hay

                 if not (0 <= email_col_index < num_columns):
                      raise ValueError("Email column index out of bounds")
                 if not (0 <= name_col_index < num_columns):
                     raise ValueError("Name column index out of bounds")

             except (ValueError, IndexError):
                  raise HTTPException(status_code=400, detail="Invalid generic column name/index provided in mapping.")
             # Contamos TODAS las filas porque no hay cabecera que ignorar
             target_count = total_rows

        # Podríamos añadir validación de emails aquí si quisiéramos ser más estrictos

    except pd.errors.EmptyDataError:
         raise HTTPException(status_code=400, detail="CSV file is empty or could not be read.")
    except Exception as e:
        print(f"Error processing CSV for mapping/counting campaign {campaign_id}: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Could not process CSV file: {e}")

    # --- Actualizar la configuración JSON ---
    campaign_config['mapping'] = {
        'email': mapped_email_col,
        'name': mapped_name_col,
        'has_header': mapping_data.has_header
    }
    campaign_config['target_count'] = target_count

    # Actualizar estado solo si estaba en Draft
    # Si estaba Scheduled, se mantiene Scheduled (pero ahora con mapping válido)
    if campaign_config.get('status') == 'Draft':
        campaign_config['status'] = 'Ready'

    # Guardar JSON
    try:
        storage.save_campaign(campaign_id, campaign_config, serialize_unknown=True)
    except Exception as e:
         raise HTTPException(status_code=500, detail=f"Could not update campaign config with mapping: {e}")

    # ✅ Actualizar en Supabase (mapping, target_count, status)
    try:
        service = get_email_sender_service()
        service.update_campaign(campaign_id, {
            'mapping': campaign_config['mapping'],
            'target_count': target_count,
            'status': campaign_config['status']
        })
    except Exception as e:
        print(f"[{campaign_id}] Warning: Supabase update failed in save_mapping: {e}")

    return campaign_config # Devuelve la configuración completa actualizada




# --- Añadir al final de email_sender.py ---

# Asegúrate que estas importaciones estén al PRINCIPIO del archivo si no lo están ya
from backend.app.services.credentials_manager import CredentialsManager, get_credentials_manager
from fastapi import Depends, HTTPException # Probablemente ya estén
from backend.app.core.security import get_current_user # Probablemente ya esté
# from pydantic import BaseModel # Probablemente ya esté
# from typing import List, Dict # Probablemente ya estén

class CredentialsListResponse(BaseModel):
    groups: List[str]
    # Lista de diccionarios {"id": "nombre_archivo_sin_extension", "group": "nombre_carpeta"}
    accounts: List[Dict[str, str]]

@router.get("/sender/credentials", response_model=CredentialsListResponse, tags=["email"]) # Añade tags si quieres agrupar en Swagger
def list_sender_credentials(
    manager: CredentialsManager = Depends(get_credentials_manager), # Inyecta el manager
    current_user: str = Depends(get_current_user) # Protección de autenticación
):
    """Devuelve una lista de los grupos y cuentas de Gmail detectadas en el servidor."""
    if not manager:
        # Si el manager falló al inicializarse (capturado en credentials_manager.py)
        raise HTTPException(status_code=503, detail="Credentials Manager is not available.")
    try:
        groups = manager.list_groups()
        # Obtenemos solo id y grupo para el frontend, como definimos en el manager
        accounts = [{"id": acc["id"], "group": acc["group"]} for acc in manager.list_accounts()]
        return CredentialsListResponse(groups=groups, accounts=accounts)
    except Exception as e:
         print(f"Error en endpoint /sender/credentials: {e}")
         traceback.print_exc() # Imprime detalle del error en consola backend
         # Lanza un error HTTP para que el frontend sepa que algo falló
         raise HTTPException(status_code=500, detail=f"Could not retrieve sender credentials: {e}")



@router.delete("/sender/campaigns/{campaign_id}",
               status_code=status.HTTP_204_NO_CONTENT, # Devuelve 204 si éxito
               tags=["email"], # Mantener tag
               summary="Delete a specific campaign") # Descripción para Swagger/OpenAPI
def delete_campaign(
    campaign_id: str,
    current_user: str = Depends(get_current_user) # Protección
):
    """
    Deletes a campaign and its associated files (config, target list, sent log).
    """
    storage = _get_campaign_storage()
    if storage.campaign_exists(campaign_id):
        if storage.is_launch_locked(campaign_id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Active campaigns must be cancelled before deletion",
            )
    print(f"[{campaign_id}] Solicitud de eliminación recibida.")
    try:
        storage.delete_campaign_files(campaign_id)
    except FileNotFoundError:
        print(f"[{campaign_id}] Error: Archivo de configuración principal no encontrado. No se puede eliminar.")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Campaign '{campaign_id}' not found.")
    return None



@router.post("/sender/campaigns/{campaign_id}/pause",
             response_model=Dict[str, Any],
             tags=["email"],
             summary="Pause a running campaign")
def pause_campaign(
    campaign_id: str,
    current_user: str = Depends(get_current_user)
):
    """
    Requests a safe pause. Workers finish their current send, stop, and then
    transition the campaign to 'Paused' after releasing execution resources.
    """
    storage = _get_campaign_storage()
    if not storage.campaign_exists(campaign_id):
        raise HTTPException(status_code=404, detail="Campaign not found")
    current_status = storage.load_campaign(campaign_id).get("status", "Unknown")
    if current_status not in {"Launching", "Sending"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Campaign cannot be paused from status '{current_status}'",
        )
    # Aquí podríamos añadir lógica para verificar que la campaña esté realmente 'Sending'
    print(f"[{campaign_id}] Solicitud de pausa recibida.")
    updated_config = _update_campaign_status(campaign_id, "Pausing")
    return updated_config

@router.post("/sender/campaigns/{campaign_id}/resume",
             response_model=Dict[str, Any],
             tags=["email"],
             summary="Resume a paused campaign")
def resume_campaign(
    campaign_id: str,
    background_tasks: BackgroundTasks,
    current_user: str = Depends(get_current_user)
):
    """
    Sets the campaign status back to 'Sending' if it was 'Paused'.
    The background task should detect this change and resume sending.
    """
    # Aquí verificamos que venga de 'Paused' para evitar reanudar campañas completadas o en error.
    storage = _get_campaign_storage()
    current_status = 'Unknown'
    if storage.campaign_exists(campaign_id):
        try:
            config = storage.load_campaign(campaign_id)
            current_status = config.get('status', 'Unknown')
        except Exception:
            pass # Si no se puede leer, la función _update_campaign_status lanzará error

    if current_status != 'Paused':
         raise HTTPException(status_code=400, detail=f"Campaign cannot be resumed from status '{current_status}'. Must be 'Paused'.")

    print(f"[{campaign_id}] Solicitud de reanudación recibida.")
    # Vuelve al estado 'Sending' para que la tarea continúe
    launch_id = None
    can_restart_worker = config.get("source_type") in {"airtable", "csv"}
    if not storage.is_launch_locked(campaign_id) and can_restart_worker:
        launch_id = storage.acquire_launch_lock(campaign_id)
        if launch_id is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Campaign resume is already in progress",
            )

    try:
        updated_config = _update_campaign_status(campaign_id, "Sending")
        if launch_id is not None:
            background_tasks.add_task(run_campaign_task, campaign_id, launch_id)
    except Exception:
        if launch_id is not None:
            try:
                config = storage.load_campaign(campaign_id)
                config["status"] = "Paused"
                config["last_updated"] = datetime.now().isoformat()
                storage.save_campaign(
                    campaign_id, config, serialize_unknown=True
                )
            finally:
                storage.release_launch_lock(campaign_id, launch_id)
        raise
    return updated_config

@router.post("/sender/campaigns/{campaign_id}/cancel",
             status_code=status.HTTP_204_NO_CONTENT,
             tags=["email"],
             summary="Cancel and delete a campaign")
async def cancel_campaign( # Usamos async def por si delete_campaign se vuelve async
    campaign_id: str,
    current_user: str = Depends(get_current_user)
):
    """
    Sets the campaign status to 'Cancelled' (to signal the task to stop if running)
    and then deletes the campaign and its files.
    """
    print(f"[{campaign_id}] Solicitud de cancelación recibida.")
    try:
        # Primero, intenta marcarla como cancelada para detener la tarea si está activa
        _update_campaign_status(campaign_id, "Cancelled")
        print(f"[{campaign_id}] Marcada como Cancelled.")
    except HTTPException as e:
        # Si la campaña no existe (404), la función delete_campaign ya lo maneja.
        # Si hay otro error al marcar, lo informamos pero intentamos borrar igual.
        print(f"[{campaign_id}] Nota: No se pudo marcar como Cancelled (puede que ya no exista o error al guardar): {e.detail}")
        # No relanzamos la excepción aquí, procedemos a intentar borrar.

    # Ahora, llamamos a la función de eliminación que ya existe
    # NOTA: delete_campaign actualmente no es `async`, pero la llamamos con `await`
    # por si la refactorizamos en el futuro. Si no es async, simplemente se ejecutará.
    # Si delete_campaign lanza una excepción (ej: 404), se propagará desde aquí.
    try:
        # Reutilizamos la lógica de delete_campaign
        # Es importante que delete_campaign maneje el caso de archivos que no existen
        try:
            _get_campaign_storage().delete_campaign_files(campaign_id)
        except FileNotFoundError:
            return None
        print(f"[{campaign_id}] Proceso de eliminación iniciado/completado tras cancelación.")
        # El status 204 se devuelve automáticamente al no retornar nada
    except HTTPException as e:
         # Si delete_campaign falla (ej: 404 porque ya se borró mientras se marcaba),
         # podríamos querer ignorar el 404 aquí o relanzar otros errores.
         if e.status_code == 404:
             print(f"[{campaign_id}] Campaña ya no existía al intentar borrarla tras cancelación.")
             # Devolvemos 204 igualmente, el objetivo (que no exista) se cumple.
             return None
         else:
              print(f"[{campaign_id}] Error durante la eliminación post-cancelación: {e.detail}")
              raise e # Relanzar otros errores (ej: 500)

    return None # Necesario para el 204

"""Telegram webhook and booking-agent package."""

# exposing gray imports as part of the package's public/test surface
# external callers and monkeypatch tests can access them cleanly without breaking
import asyncio
from datetime import timedelta
import crud
import httpx
import models
import schemas
from config import settings
from database import AsyncSessionLocal
from google import genai

from . import gemini_agent as agent_module
from . import router as webhook_module
from . import sender as sender_module
from . import state as state_module
from . import tools as tools_module
from .gemini_agent import (
    _build_system_instruction,
    _create_chat_session,
    _final_reply_text,
    _handle_function_calls,
    _send_gemini_message,
    _should_fallback_gemini_model,
)

from .router import (
    _enqueue_message,
    _mark_update_processed,
    _process_client_turn,
    router,
    telegram_webhook,
)
from .sender import (
    _forward_client_message,
    _send_telegram_message,
    _store_admin_message_mapping,
)
from .state import (
    GEMINI_MODEL,
    GEMINI_FALLBACK_MODEL,
    ADMIN_FORWARD_CACHE_SIZE,
    CHAT_HISTORY_LIMIT,
    CHAT_SESSION_GAP,
    GEMINI_MAX_ATTEMPTS,
    GEMINI_RETRY_BASE_SECONDS,
    MESSAGE_DEBOUNCE_SECONDS,
    UPDATE_ID_CACHE_SIZE,
    WELCOME_MESSAGES,
    active_chat_dates,
    active_chat_last_activity,
    active_chats,
    admin_message_clients,
    admin_message_order,
    debounce_locks,
    debounce_tasks,
    pending_messages,
    pending_message_generations,
    processed_update_ids,
    processed_update_order,
    turn_locks,
    latest_turn_generations,
    _first_name,
    _get_welcome_message,
    _localized_error_message,
    _message_language,
)
from .tools import (
    BOOK_APPOINTMENT_TOOL,
    CANCEL_BOOKING_TOOL,
    CHECK_AVAILABILITY_TOOL,
    FIND_UPCOMING_APPOINTMENTS_TOOL,
    RESCHEDULE_BOOKING_TOOL,
    TELEGRAM_TOOLS,
    ROME,
    _google_maps_url,
    _is_location_request,
    _localized_location_message,
    _slot_key,
    _as_rome_time,
    book_nail_appointment,
    cancel_booking,
    check_nail_appointment_availability,
    find_upcoming_appointments,
    resolve_start_time,
    resolve_upcoming_date,
    reschedule_booking,
)

# Keep the historical public module surface available to callers and tests.
gemini_client = agent_module.gemini_client
_handle_admin_message = sender_module._handle_admin_message
_send_location_if_configured = sender_module._send_location_if_configured
_is_admin_chat = sender_module._is_admin_chat
_is_authorized_admin_message = sender_module._is_authorized_admin_message

# specifies the main router exported on wildcard imports
__all__ = ["router"]
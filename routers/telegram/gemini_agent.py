import asyncio
import logging
from datetime import datetime

from google import genai
from google.genai import types
from google.genai.errors import APIError, ClientError, ServerError

import models
from config import settings
from database import DbSession
from .state import (
    GEMINI_MAX_ATTEMPTS,
    GEMINI_RETRY_BASE_SECONDS, MAX_FUNCTION_CALL_ROUNDS,
    UNVERIFIED_BOOKING_CONFIRMATION, CHECK_AVAILABILITY_TOOL,
    BOOK_APPOINTMENT_TOOL, FIND_UPCOMING_APPOINTMENTS_TOOL,
    RESCHEDULE_BOOKING_TOOL, CANCEL_BOOKING_TOOL, _first_name,
)
from .tools import (
    TELEGRAM_TOOLS, _as_rome_time, _google_maps_url, _slot_key, resolve_start_time,
    check_nail_appointment_availability, find_upcoming_appointments,
    cancel_booking, reschedule_booking, book_nail_appointment,
)

logger = logging.getLogger(__name__)
gemini_client = genai.Client(api_key=settings.gemini_api_key.get_secret_value())
MAX_FUNCTION_CALL_ROUNDS = 5

def _is_transient_gemini_error(error: APIError) -> bool:
    # 503 = temporarily unavailable; 429 = rate/burst/capacity limit (often transient).
    if error.code == (429, 503):
        return True
    # Normalize status and message safely to avoid NoneType errors and case mismatches.
    status_text = str(error.status or "").casefold()
    message_text = str(error.message or "").casefold()

    # Treat overload/unavailable signals as transient rather than permanent client/auth bugs.
    transient_markers = (
        "overload",
        "unavailable",
        "resource_exhausted",
        "rate limit",
        "try again",
    )
    return any(
        marker in status_text or marker in message_text
        for marker in transient_markers
    )


async def _send_gemini_message(chat_session, message):
    """Send a message to Gemini with retries and exponential backoff on transient errors."""
    for attempt in range(GEMINI_MAX_ATTEMPTS):
        try:
            # Await the network call without blocking the event loop for other tasks.
            return await chat_session.send_message(message)
        except APIError as exc:
            # Stop immediately if this was the final attempt or the error won't be fixed by retrying
            # (e.g., invalid API key or malformed request).
            if (
                attempt + 1 == GEMINI_MAX_ATTEMPTS
                or not _is_transient_gemini_error(exc)
            ):
                raise
            # Wait with exponential backoff before retrying transient failures.
            await asyncio.sleep(GEMINI_RETRY_BASE_SECONDS * (2**attempt))
    # Defensive fallback: the loop always returns or raises before reaching here.
    raise RuntimeError("Gemini retry loop ended unexpectedly.")


def _create_chat_session(
    model_name: str, # chooses which Gemini model handles the chat
    history: list[types.Content], # chat starts with existing context rather than a blank slate
    system_instruction: str, # the bot's instructions
):
    """Create a Gemini chat with the bot's standard tools and calling policy."""
    return gemini_client.aio.chats.create( # network calls don't block FastAPI's event loop
        model=model_name,
        history=history,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            tools=TELEGRAM_TOOLS,
            tool_config=types.ToolConfig( # the model decides on each turn whether to answer directly in text or call one or more tools
                function_calling_config=types.FunctionCallingConfig(mode="AUTO")
            ),
        ),
    )


def _should_fallback_gemini_model(error: APIError) -> bool:
    return (
        isinstance(error, ServerError) and error.code == 503
    ) or (
        isinstance(error, ClientError) and error.code == 429
    )


async def _handle_function_calls(
    response: types.GenerateContentResponse,
    chat_session,
    db: DbSession,
    telegram_user_id: str | None = None,
    profile=None, # user/client profile object already loaded for this chat/user
) -> tuple[types.GenerateContentResponse, str | None, bool]:
    available_slots: set[tuple[int, str, int | None]] = set()
    booking_result: str | None = None
    booking_succeeded = False

    # Implements a circuit breaker to prevent infinite loops (e.g., repeatedly calling availability or failing to parse arguments correctly)
    for _ in range(MAX_FUNCTION_CALL_ROUNDS):
        if not response.function_calls:
            break

        function_responses = []
        # storing verified slots as unique tuples (service_id, normalized_time)
        newly_available_slots: set[tuple[int, str, int | None]] = set()

        # If Gemini passed arguments, use them; otherwise, default to an empty dictionary {} to keep the code safe
        for call in response.function_calls:
            args = call.args or {}
            # Handle Availability Checks
            if call.name == CHECK_AVAILABILITY_TOOL:
                service_id = int(args["service_id"])
                start_time = resolve_start_time(args["start_time_str"])
                start_time_str = start_time.isoformat()
                appointment_id = (
                    int(args["appointment_id"])
                    if args.get("appointment_id") is not None
                    else None
                )
                result = await check_nail_appointment_availability(
                    service_id=service_id,
                    start_time_str=start_time_str,
                    db=db,
                    telegram_user_id=telegram_user_id,
                    appointment_id=appointment_id,
                )
                if result["available"]:
                    newly_available_slots.add(
                        _slot_key(service_id, start_time_str, appointment_id)
                    )
            # Handle Booking Execution (Secured by Slot-Lock Check)
            elif call.name == BOOK_APPOINTMENT_TOOL:
                service_id = int(args["service_id"])
                start_time = resolve_start_time(args["start_time_str"])
                start_time_str = start_time.isoformat()
                slot_key = _slot_key(service_id, start_time_str)

                # SECURITY GUARD: Block bookings for unverified slots
                if slot_key not in available_slots:
                    result = (
                        "Booking was not performed. First check availability for "
                        "this exact service and time, then wait for the result."
                    )
                else:
                    # Remove slot from verified set to prevent double booking attempts
                    available_slots.remove(slot_key)
                    result = await book_nail_appointment(
                        service_id=service_id,
                        start_time_str=start_time_str,
                        client_name=(
                            args.get("client_name")
                            or (_first_name(profile.username) if profile else "")
                        ),
                        client_phone=(
                            args.get("client_phone")
                            or (profile.phone if profile else "")
                        ),
                        db=db,
                        telegram_user_id=telegram_user_id,
                    )
                    booking_succeeded = result.startswith("Success!")
                    booking_result = result
            elif call.name == FIND_UPCOMING_APPOINTMENTS_TOOL:
                result = await find_upcoming_appointments(
                    db=db,
                    telegram_user_id=telegram_user_id,
                )
            elif call.name == RESCHEDULE_BOOKING_TOOL:
                result = await reschedule_booking(
                    db=db,
                    telegram_user_id=telegram_user_id,
                    appointment_id=int(args["appointment_id"]),
                    start_time_str=args["start_time_str"],
                    available_slots=available_slots,
                )
                booking_result = result
                booking_succeeded = result.startswith("Success!")
            elif call.name == CANCEL_BOOKING_TOOL:
                appointment_id = int(args["appointment_id"])
                result = await cancel_booking(
                    db=db,
                    telegram_user_id=telegram_user_id,
                    appointment_id=appointment_id,
                )
                booking_result = result
                booking_succeeded = result.startswith("Success!")
            else:
                raise ValueError(f"Unsupported Gemini function: {call.name}")

            function_responses.append(
                types.Part.from_function_response(
                    name=call.name,
                    response={"result": result},
                )
            )

        # Send tool outputs back to Gemini for the next conversational turn
        response = await _send_gemini_message(chat_session, function_responses)
        # A booking call in the same model response as an availability call is
        # rejected above; only a subsequent response can use this confirmation.
        available_slots.update(newly_available_slots)
    else:
        if response.function_calls:
            raise RuntimeError("Gemini exceeded the maximum function-call rounds.")

    return response, booking_result, booking_succeeded


def _final_reply_text(
    response: types.GenerateContentResponse,
    booking_result: str | None,
    booking_succeeded: bool,
) -> str:
    reply_text = response.text or ""
    # An attempt to book was made, but it failed (e.g., the slot was already taken, or it hit a database error)
    if booking_result and not booking_succeeded:
        return booking_result
    # The booking succeeded (booking_succeeded = True), but for some reason,
    # Gemini didn't generate a text response, or its response is empty.
    if booking_succeeded and not reply_text:
        return booking_result or "Your appointment was booked successfully."
    # Anti-Fake Confirmation
    if (
        not booking_succeeded
        and UNVERIFIED_BOOKING_CONFIRMATION.search(reply_text)
    ):
        return (
            "I can't confirm a booking yet. Please provide the requested details "
            "so I can check availability and complete the booking."
        )
    return reply_text


def _chat_history_contents(messages: list[models.ChatMessage]) -> list[types.Content]:
    # Convert persisted ChatMessage rows into GenAI Content turns so Gemini
    # retains prior conversation context without touching the database directly.
    return [
        types.Content(
            role=message.role,
            # Wrap plain message text in a Part object expected by the GenAI SDK.
            parts=[types.Part.from_text(text=message.content)],
        )
        # Preserve the incoming list order (typically oldest-to-newest from the DB query).
        for message in messages
        # Skip non-conversational roles (such as system/tool logs) that shouldn't be
        # replayed as user/model chat turns.
        if message.role in {"user", "model"}
    ]


def _build_system_instruction(
    current_local_time: datetime,
    services_text: str,
    profile=None,
) -> str:
    current_local_time = _as_rome_time(current_local_time)
    profile_context = (
        f"\nKnown client first name: {_first_name(profile.username)}."
        " Use the stored contact profile when booking; do not ask "
        "for details already on file."
        if profile
        else ""
    )
    return (
        f"You are the virtual assistant for {settings.salon_name} in Rome, "
        "an independent nail technician who welcomes clients at home by "
        "appointment. Always refer to appointments as taking place at home "
        "in the client's language (for example, 'a casa' / 'presso la mia "
        "abitazione' in Italian, 'на дому' in Russian, or 'at home' in English).\n"
        "Write replies as plain text only: do not use Markdown links like "
        "[text](url) or decorative formatting; when sharing the map link, "
        "write it plainly as Google Maps: followed by the URL.\n"
        "Current local date and time: "
        "When replying in Russian, refer to the owner/studio naturally as "
        "'к Лене' (for example, 'Добро пожаловать к Лене'); never decline "
        f"or translate the brand name '{settings.salon_name}' awkwardly. "
        "Use these exact Russian service names: 'Маникюр без покрытия', "
        "'Маникюр с гель-лаком', and 'Наращивание'. 'Маникюр' is masculine; "
        "use masculine agreement (for example, 'простой маникюр', never "
        "'простая маникюр').\n"
        f"{current_local_time.isoformat(timespec='minutes')} "
        "(Europe/Rome). Resolve relative dates using this context; never "
        "invent a past year. For a month/day without a year, use its next "
        "occurrence on or after the current local date.\n"
        "Working hours are Monday through Sunday, 09:00–19:00 Europe/Rome. "
        "19:00 is the latest allowed appointment START time, NOT a hard "
        "closing or finish time: appointments starting up to 19:00 (including "
        "120-minute services) are allowed by hours even if they finish after "
        "19:00.\n"
        "Never reject a requested time on your own because of service duration "
        "or an end time after 19:00, and never invent a 'last useful start "
        "time' such as 17:30. Always call check_nail_appointment_availability "
        "for the requested service, date, and time, and treat its "
        "'available' result as the source of truth.\n"
        "Before checking availability or suggesting appointment slots, establish "
        "the client's preference. If the client asks an open-ended question such "
        "as whether they can come tomorrow or sometime this week without giving "
        "a preferred time/window, ask which day and time they prefer; if they "
        "named a day but no time, ask for a preferred time on that day. Do not "
        "invent, choose, or offer a specific time on the client's behalf. Only "
        "check or propose specific slots after the client gives a preferred day "
        "and time/window, or explicitly asks for options for a day they named.\n"
        f"Home appointment address: {settings.salon_address}\n"
        f"Google Maps: {_google_maps_url()}\n"
        f"Available services from our database:\n{services_text}\n"
        f"{profile_context}\n\n"
        "For every new booking, collect the service, date, time, first name only "
        "(never ask for a surname or last name), "
        "and phone number unless already available in the verified client "
        "profile. Check availability before booking. Never confirm a "
        "booking unless its tool reports success.\n"
        "For rescheduling, first call "
        f"`{FIND_UPCOMING_APPOINTMENTS_TOOL}`. If there are multiple "
        "upcoming appointments, ask which one before continuing. For the "
        "selected appointment, call "
        f"`{CHECK_AVAILABILITY_TOOL}` with its appointment_id, service_id, "
        "and requested new time. Only after the result confirms availability "
        f"call `{RESCHEDULE_BOOKING_TOOL}` with that appointment ID and "
        "time. Confirm both the previous and new times only after success.\n"
        "For cancellations, first call "
        f"`{FIND_UPCOMING_APPOINTMENTS_TOOL}`. If there are multiple "
        "upcoming appointments, ask which one the client means. Clearly "
        "repeat the selected service and date/time and obtain the client's "
        "explicit confirmation before calling "
        f"`{CANCEL_BOOKING_TOOL}`. Confirm cancellation only after success.\n"
        "Do not treat availability from earlier user turns as current. "
        "Answer address questions using the configured address and map."
    )

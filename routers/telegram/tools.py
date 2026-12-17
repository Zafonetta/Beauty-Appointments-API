from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import crud
import schemas
from config import settings
from database import DbSession
from google.genai import types
from schemas import AppointmentCreate
from .state import (
    CHECK_AVAILABILITY_TOOL, BOOK_APPOINTMENT_TOOL,
    FIND_UPCOMING_APPOINTMENTS_TOOL, RESCHEDULE_BOOKING_TOOL,
    CANCEL_BOOKING_TOOL, _first_name,
)

ROME = ZoneInfo("Europe/Rome")

def resolve_upcoming_date(
    month: int,
    day: int,
    today: date | None = None,
) -> date:
    """Resolve a month/day to its next occurrence, using the Rome calendar."""
    local_today = today or datetime.now(ROME).date()
    for year in range(local_today.year, local_today.year + 9):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if candidate >= local_today:
            return candidate
    raise ValueError(f"No valid upcoming date for month={month}, day={day}")


def resolve_start_time(start_time_str: str, now: datetime | None = None) -> datetime:
    """Normalize a tool-requested timestamp to Europe/Rome and repair past years."""
    # Use passed `now` (e.g., in tests) or get the current time in Rome.
    current_time = now or datetime.now(ROME)

    # If `current_time` has no timezone (naive), attach ROME without changing clock numbers;
    # if it already has a timezone, convert it to ROME time.
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=ROME)
    else:
        current_time = current_time.astimezone(ROME)

    # Parse the ISO timestamp string sent by Gemini into a Python datetime object.
    requested = datetime.fromisoformat(start_time_str)
    # Normalize `requested` to ROME time (attach ROME if naive, or convert if another tz).
    if requested.tzinfo is None:
        requested = requested.replace(tzinfo=ROME)
    else:
        requested = requested.astimezone(ROME)

    # If the requested calendar date is in the past (e.g., Gemini used a stale year),
    # find the next valid upcoming date and keep the requested time of day.
    if requested.date() < current_time.date():
        upcoming_day = resolve_upcoming_date(
            requested.month,
            requested.day,
            today=current_time.date(),
        )
        requested = datetime.combine(
            upcoming_day,
            time(requested.hour, requested.minute, requested.second),
            tzinfo=ROME,
        )
    # Return the Clean datetime
    return requested


def _google_maps_url() -> str:
    # Return a custom/preconfigured Google Maps URL right away if one is set and non-empty.
    if settings.google_maps_url and settings.google_maps_url.strip():
        return settings.google_maps_url.strip()
    # Otherwise build a clean search query from the service name and address.
    query = f"{settings.salon_name} {settings.salon_address}".strip()
    # URL-encode query parameters so spaces and special characters form a valid Maps link.
    return f"https://www.google.com/maps/search/?{urlencode({'api': '1', 'query': query})}"


def _is_location_request(text: str) -> bool:
    # lowercase normalization (normalizing accented/special letters)
    normalized = text.casefold()
    location_phrases = (
        "address",
        "location",
        "directions",
        "where are you",
        "where are you located",
        "where is the studio",
        "how do i get",
        "how to get there",
        "how can i get there",
        "directions to",
        "indirizzo",
        "dove siete",
        "dove si trova",
        "in che zona",
        "posizione",
        "indicazioni",
        "come arrivare",
        "адрес",
        "где вы",
        "где находится",
        "местоположение",
        "как добраться",
        "как вас найти",
    )
    # Checks if any string in location_phrases appears as a substring inside normalized
    return any(phrase in normalized for phrase in location_phrases)


def _localized_location_message(language: str) -> str:
    maps_url = _google_maps_url()
    if language == "it":
        return f"Studio privato {settings.salon_name} (ricevo su appuntamento a domicilio): {settings.salon_address}.\nMappa: {maps_url}"
    if language == "ru":
        return f"Частная домашняя студия {settings.salon_name} (принимаю на дому по записи), адрес: {settings.salon_address}.\nКарта: {maps_url}"
    return f"{settings.salon_name} private home studio is at {settings.salon_address}.\nMap: {maps_url}"


def _slot_key(
    service_id: int,
    start_time_str: str,
    appointment_id: int | None = None,
) -> tuple[int, str, int | None]:
    return (
        service_id,
        resolve_start_time(start_time_str).isoformat(),
        appointment_id,
    )


def _as_rome_time(value: datetime) -> datetime:
    """Convert persisted UTC instants to Rome, including SQLite's naive UTC values."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ROME)


async def check_nail_appointment_availability(
    service_id: int,
    start_time_str: str,
    db: DbSession,
    telegram_user_id: str | None = None,
    appointment_id: int | None = None,
) -> dict[str, bool | int | str]:
    # Parses the requested start time and checks if required service exists
    start_time = resolve_start_time(start_time_str)
    service = await crud.get_service_by_id(db=db, service_id=service_id)
    if not service:
        return {
            "available": False,
            "service_id": service_id,
            "message": "The requested service does not exist.",
        }

    if not crud.is_appointment_start_time_allowed(start_time):
        return {
            "available": False,
            "service_id": service_id,
            "start_time": start_time.isoformat(),
            "message": (
                "Appointments may start Monday through Sunday between 09:00 "
                "and 19:00 Europe/Rome; 19:00 is the latest start time."
            ),
        }
    # If the user is moving an existing appointment rather than creating a brand-new one:
    if appointment_id is not None:
        if telegram_user_id is None:
            return {
                "available": False,
                "service_id": service_id,
                "message": "Could not verify the appointment owner.",
            }
        # doesn't need the user object itself—so use _ as a throwaway variable name to unpack and ignore the first item of the tuple
        _, upcoming_appointments = (
            await crud.get_upcoming_appointments_for_telegram_user(
                db=db,
                telegram_user_id=telegram_user_id,
                now=datetime.now(ROME),
            )
        )
        appointment = next(
            (
                item
                for item in upcoming_appointments
                if item.id == appointment_id
            ),
            None,
        )
        if appointment is None or appointment.service_id != service_id:
            return {
                "available": False,
                "service_id": service_id,
                "message": "The appointment could not be verified.",
            }

    # Calculate end_time and checks for conflict
    end_time = (
        crud._normalize_to_utc(start_time) + timedelta(minutes=service.duration)
    ).astimezone(ROME)
    has_conflict = await crud.check_appointment_conflict(
        db=db,
        start_time=start_time,
        end_time=end_time,
        exclude_appointment_id=appointment_id,
    )
    return {
        "available": not has_conflict,
        "service_id": service_id,
        "start_time": start_time.isoformat(),
        "end_time": end_time.isoformat(),
        "message": (
            "The requested time is available."
            if not has_conflict
            else "The requested time is already booked."
        ),
    }


async def find_upcoming_appointments(
    db: DbSession,
    telegram_user_id: str | None,
) -> dict:
    """Return a structured list of upcoming appointments for a Telegram user."""
    # Without a Telegram user ID, we cannot match a client record.
    if telegram_user_id is None:
        return {"found": False, "appointments": []}
    # Fetch upcoming bookings from the current Rome timestamp onward
    user, appointments = await crud.get_upcoming_appointments_for_telegram_user(
        db=db,
        telegram_user_id=telegram_user_id,
        now=datetime.now(ROME),
    )
    # Return an empty result if no matching user exists in the database
    if user is None:
        return {"found": False, "appointments": []}
    # Convert ORM appointment models into serializable dicts for the caller/LLM
    return {
        "found": bool(appointments),
        "appointments": [
            {
                "appointment_id": appointment.id,
                "service_id": appointment.service_id,
                "service": appointment.service.name,
                "start_time": _as_rome_time(appointment.start_time).isoformat(),
                "end_time": _as_rome_time(appointment.end_time).isoformat(),
            }
            for appointment in appointments
        ],
    }


async def cancel_booking(
    db: DbSession,
    telegram_user_id: str | None,
    appointment_id: int,
) -> str:
    """Cancel an upcoming appointment after checking Telegram ownership."""
    if not telegram_user_id or not telegram_user_id.strip():
        return "I couldn't verify your profile, so I couldn't cancel that appointment."

    appointment = await crud.cancel_upcoming_appointment_for_telegram_user(
        db=db,
        telegram_user_id=telegram_user_id,
        appointment_id=appointment_id,
        now=datetime.now(ROME),
    )
    if appointment is None:
        return "I couldn't find that upcoming appointment on your profile."

    local_start = _as_rome_time(appointment.start_time)
    service_name = appointment.service.name if appointment.service else "appointment"
    return (
        f"Success! Your {service_name} appointment on "
        f"{local_start.strftime('%Y-%m-%d %H:%M')} (Europe/Rome) was cancelled."
    )


async def reschedule_booking(
    db: DbSession,
    telegram_user_id: str | None,
    appointment_id: int,
    start_time_str: str,
    available_slots: set[tuple[int, str, int | None]],
) -> str:
    """Reschedule a verified upcoming appointment for a Telegram user to a new time."""
    # Require a linked Telegram user ID before looking up or modifying bookings.
    if telegram_user_id is None:
        return "I couldn't verify your profile, so I couldn't reschedule that appointment."
    user, appointments = await crud.get_upcoming_appointments_for_telegram_user(
        db=db,
        telegram_user_id=telegram_user_id,
        now=datetime.now(ROME),
    )
    if user is None:
        return "I couldn't find a profile linked to this Telegram account."
    # Ensure the requested appointment belongs to this user and is upcoming
    appointment = next(
        (item for item in appointments if item.id == appointment_id),
        None,
    )
    if appointment is None:
        return "I couldn't find that upcoming appointment on your profile."

    # Verify that this exact service + time + appointment_id slot was recently checked.
    new_start_time = resolve_start_time(start_time_str)
    if not crud.is_appointment_start_time_allowed(new_start_time):
        return (
            "Appointments may start Monday through Sunday between 09:00 and "
            "19:00 Europe/Rome; 19:00 is the latest start time."
        )
    slot_key = _slot_key(
        appointment.service_id,
        new_start_time.isoformat(),
        appointment_id,
    )
    if slot_key not in available_slots:
        return (
            "I haven't checked that new time for this appointment yet. "
            "Check availability before rescheduling."
        )

    old_start_time = appointment.start_time
    try:
        updated = await crud.update_appointment(
            db=db,
            appointment=appointment,
            appointment_update=schemas.AppointmentUpdate(
                start_time=new_start_time
            ),
        )
    except crud.AppointmentConflictError:
        # Guard against another booking taking the slot concurrently
        return "That time is no longer available. Please choose another time."
    if updated is None:
        return "I couldn't update that appointment. Please contact directly to Lena."

    # Consume the slot key so it cannot be reused
    available_slots.remove(slot_key)

    # Normalize timestamps to Europe/Rome for clear human-readable output
    old_local = _as_rome_time(old_start_time)
    new_local = _as_rome_time(updated.start_time)
    return (
        f"Success! Appointment #{appointment_id} was rescheduled from "
        f"{old_local.strftime('%Y-%m-%d %H:%M')} to "
        f"{new_local.strftime('%Y-%m-%d %H:%M')} (Europe/Rome)."
    )


async def book_nail_appointment(
        service_id: int,
        start_time_str: str,
        client_name: str,
        client_phone: str,
        db: DbSession,
        telegram_user_id: str | None = None,
) -> str:
    """
    Creates a new nail appointment in the database after verifying availability.

    Args:
        service_id: The ID of the nail service being booked.
        start_time_str: The requested start time in ISO format (e.g., '2026-06-10T10:00:00').
        client_name: Name of the client.
        client_phone: Phone number of the client.
    """
    # Normalize the requested timestamp to Europe/Rome and repair stale/past dates.
    start_time = resolve_start_time(start_time_str)

    service = await crud.get_service_by_id(db=db, service_id=service_id)
    if not service:
        return "Error: The requested service does not exist."

    # Enforce studio start-time policy (09:00–19:00 Europe/Rome, latest start 19:00).
    if not crud.is_appointment_start_time_allowed(start_time):
        return (
            "Appointments may start Monday through Sunday between 09:00 and "
            "19:00 Europe/Rome; 19:00 is the latest start time."
        )

    end_time = (
        crud._normalize_to_utc(start_time) + timedelta(minutes=service.duration)
    ).astimezone(ROME)

    # Recheck at write time so a slot taken after the availability check is rejected.
    has_conflict = await crud.check_appointment_conflict(
        db=db, start_time=start_time, end_time=end_time
    )
    if has_conflict:
        return "Sorry, that time slot is already booked. Please choose another time."

    if not client_phone or not client_phone.strip():
        return "A valid client phone number is required to book an appointment."

    client_name = _first_name(client_name)
    if not client_name:
        return "Please provide your first name to book an appointment."

    appointment_data = AppointmentCreate(
        service_id=service_id,
        start_time=start_time,
        client_name=client_name,
        client_phone=client_phone,
    )

    # Reuse an existing client record if found, or create a guest profile.
    user = await crud.get_or_create_guest_user(
        db=db,
        client_name=client_name.strip(),
        client_phone=client_phone.strip(),
        client_email=None,
    )
    # Associate this Telegram account with the client profile for future lookups/edits.
    if telegram_user_id is not None:
        await crud.link_telegram_user_to_client(
            db=db,
            user_id=user.id,
            telegram_user_id=telegram_user_id,
        )

    # Persist the appointment linked to the resolved client user_id
    appointment = await crud.create_appointment(
        db=db,
        appointment=appointment_data,
        user_id=user.id,
        end_time=end_time,
    )

    # Read back the saved start_time and normalize it to Europe/Rome (handling both
    # naive datetimes and timezone-aware timestamps like UTC from PostgreSQL timestamptz)
    # so the confirmation message shows the exact local time in Rome
    persisted_start_time = _as_rome_time(appointment.start_time)
    return (
        f"Success! Appointment successfully booked for {client_name} at "
        f"{persisted_start_time.strftime('%Y-%m-%d %H:%M')} (Europe/Rome)."
    )


TELEGRAM_TOOLS = [
    types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                # blueprint of the arguments Gemini is allowed to send back to backend
                name=CHECK_AVAILABILITY_TOOL,
                description=(
                    "Check the database for overlapping appointments for a service "
                    "at the requested start time. Always call this before booking."
                ),
                parameters=types.Schema(
                    # arguments must be formatted as a structured JSON object
                    type=types.Type.OBJECT,
                    # key/argument that Gemini needs to extract from the user's text
                    properties={
                        "service_id": types.Schema(
                            type=types.Type.INTEGER,
                            description="ID of the requested service.",
                        ),
                        "start_time_str": types.Schema(
                            type=types.Type.STRING,
                            description="Requested start time in ISO 8601 format.",
                        ),
                        "appointment_id": types.Schema(
                            type=types.Type.INTEGER,
                            description=(
                                "Existing appointment ID to exclude when checking "
                                "a reschedule; omit for a new booking."
                            ),
                        ),
                    },
                    # If arguments are missing, Gemini will ask the user for it instead of calling the tool prematurely
                    required=["service_id", "start_time_str"],
                ),
            ),
            types.FunctionDeclaration(
                name=BOOK_APPOINTMENT_TOOL,
                description=(
                    "Create an appointment after the availability tool has confirmed "
                    "the same service and start time are free."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "service_id": types.Schema(
                            type=types.Type.INTEGER,
                            description="ID of the requested studio service.",
                        ),
                        "start_time_str": types.Schema(
                            type=types.Type.STRING,
                            description="Requested start time in ISO 8601 format.",
                        ),
                        "client_name": types.Schema(
                            type=types.Type.STRING,
                            description="Client's name if not already on file.",
                        ),
                        "client_phone": types.Schema(
                            type=types.Type.STRING,
                            description="Client's phone if not already on file.",
                        ),
                    },
                    required=["service_id", "start_time_str"],
                ),
            ),
            types.FunctionDeclaration(
                name=FIND_UPCOMING_APPOINTMENTS_TOOL,
                description=(
                    "Find the current Telegram user's upcoming appointments. "
                    "Call this before any reschedule and ask for clarification if "
                    "more than one appointment is returned."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={},
                ),
            ),
            types.FunctionDeclaration(
                name=RESCHEDULE_BOOKING_TOOL,
                description=(
                    "Reschedule one of the Telegram user's upcoming appointments. "
                    "Only call after finding the appointment and checking the new "
                    "time for that appointment ID."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "appointment_id": types.Schema(
                            type=types.Type.INTEGER,
                            description="ID of the appointment to reschedule.",
                        ),
                        "start_time_str": types.Schema(
                            type=types.Type.STRING,
                            description="New requested start time in ISO 8601 format.",
                        ),
                    },
                    required=["appointment_id", "start_time_str"],
                ),
            ),
            types.FunctionDeclaration(
                name=CANCEL_BOOKING_TOOL,
                description=(
                    "Cancel one of the current Telegram user's upcoming "
                    "appointments. Find upcoming appointments first, clarify "
                    "which one if there are multiple, and only call after the "
                    "client explicitly confirms cancellation."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "appointment_id": types.Schema(
                            type=types.Type.INTEGER,
                            description="ID of the appointment the client confirmed cancelling.",
                        ),
                    },
                    required=["appointment_id"],
                ),
            ),
        ]
    )
]

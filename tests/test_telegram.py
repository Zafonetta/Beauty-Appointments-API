from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import SecretStr
from sentry_sdk.integrations import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from routers import telegram
from models import User
from schemas import AppointmentCreate, UserResponse


@pytest.fixture(autouse=True)
async def clear_telegram_state():
    telegram.active_chats.clear()
    telegram.active_chat_dates.clear()
    telegram.active_chat_last_activity.clear()
    telegram.processed_update_ids.clear()
    telegram.processed_update_order.clear()
    telegram.admin_message_clients.clear()
    telegram.admin_message_order.clear()
    telegram.pending_messages.clear()
    telegram.pending_message_generations.clear()
    telegram.debounce_tasks.clear()
    telegram.debounce_locks.clear()
    telegram.turn_locks.clear()
    telegram.latest_turn_generations.clear()
    yield
    tasks = list(telegram.debounce_tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await telegram.asyncio.gather(*tasks, return_exceptions=True)


def test_resolve_upcoming_date_uses_today_or_next_year():
    assert telegram.resolve_upcoming_date(
        11, 23, today=date(2026, 11, 23)
    ) == date(2026, 11, 23)
    assert telegram.resolve_upcoming_date(
        1, 2, today=date(2026, 11, 23)
    ) == date(2027, 1, 2)


def test_resolve_upcoming_date_handles_leap_day():
    assert telegram.resolve_upcoming_date(
        2, 29, today=date(2025, 3, 1)
    ) == date(2028, 2, 29)


def test_resolve_start_time_replaces_past_year_and_uses_rome_timezone():
    resolved = telegram.resolve_start_time(
        "2024-12-10T10:30:00",
        now=datetime(2026, 11, 23, 12, 0, tzinfo=telegram.ROME),
    )

    assert resolved == datetime(2026, 12, 10, 10, 30, tzinfo=telegram.ROME)


def test_naive_local_and_aware_datetimes_normalize_to_same_utc_instant():
    local_naive = datetime(2026, 12, 10, 10, 30)
    local_aware = local_naive.replace(tzinfo=telegram.ROME)
    utc_instant = datetime.fromisoformat("2026-12-10T09:30:00+00:00")

    assert telegram.crud._normalize_to_utc(local_naive) == utc_instant
    assert telegram.crud._normalize_to_utc(local_aware) == utc_instant
    assert telegram._as_rome_time(utc_instant) == local_aware
    assert telegram._as_rome_time(datetime(2026, 12, 10, 9, 30)) == local_aware


@pytest.mark.asyncio
async def test_create_appointment_persists_naive_local_times_as_utc():
    class FakeDatabase:
        def add(self, appointment):
            self.appointment = appointment

        async def commit(self):
            return None

        async def refresh(self, _appointment):
            return None

    appointment = AppointmentCreate(
        service_id=4,
        start_time=datetime(2026, 12, 10, 10, 30),
        client_name="Elena",
        client_phone="+393123456789",
    )
    db = FakeDatabase()

    await telegram.crud.create_appointment(
        db=db,
        appointment=appointment,
        user_id=1,
        end_time=datetime(2026, 12, 10, 11, 30),
    )

    assert db.appointment.start_time == datetime.fromisoformat(
        "2026-12-10T09:30:00+00:00"
    )
    assert db.appointment.end_time == datetime.fromisoformat(
        "2026-12-10T10:30:00+00:00"
    )


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [
        (8, 59, False),
        (9, 0, True),
        (19, 0, True),
        (19, 1, False),
    ],
)
def test_working_hours_use_rome_start_time(hour, minute, expected):
    start_time = datetime(
        2026,
        12,
        6,
        hour,
        minute,
        tzinfo=telegram.ROME,
    )
    assert telegram.crud.is_appointment_start_time_allowed(start_time) is expected


@pytest.mark.parametrize(
    "start_time_str",
    [
        "2026-12-01T08:59:00+01:00",
        "2026-12-01T19:01:00+01:00",
    ],
)
@pytest.mark.asyncio
async def test_availability_rejects_starts_outside_working_hours(
    monkeypatch, start_time_str
):
    async def get_service_by_id(**_kwargs):
        return SimpleNamespace(duration=60)

    async def unexpected_conflict_check(**_kwargs):
        pytest.fail("Out-of-hours starts must be rejected before the DB check.")

    monkeypatch.setattr(telegram.crud, "get_service_by_id", get_service_by_id)
    monkeypatch.setattr(
        telegram.crud,
        "check_appointment_conflict",
        unexpected_conflict_check,
    )

    result = await telegram.check_nail_appointment_availability(
        service_id=4,
        start_time_str=start_time_str,
        db=object(),
    )

    assert result["available"] is False
    assert "09:00" in result["message"]
    assert "19:00" in result["message"]


@pytest.mark.parametrize("hour", [9, 19])
@pytest.mark.asyncio
async def test_availability_allows_working_hours_boundaries(monkeypatch, hour):
    async def get_service_by_id(**_kwargs):
        return SimpleNamespace(duration=60)

    async def no_conflict(**_kwargs):
        return False

    monkeypatch.setattr(telegram.crud, "get_service_by_id", get_service_by_id)
    monkeypatch.setattr(telegram.crud, "check_appointment_conflict", no_conflict)

    result = await telegram.check_nail_appointment_availability(
        service_id=4,
        start_time_str=f"2026-12-06T{hour:02d}:00:00+01:00",
        db=object(),
    )

    assert result["available"] is True


def _function_call(name, args):
    return SimpleNamespace(name=name, args=args)


@pytest.mark.asyncio
async def test_function_call_flow_checks_availability_before_booking(monkeypatch):
    events = []
    slot_args = {
        "service_id": 4,
        "start_time_str": "2026-12-01T10:00:00+01:00",
    }

    async def check_availability(**kwargs):
        events.append("availability")
        return {
            "available": True,
            "service_id": kwargs["service_id"],
            "start_time": kwargs["start_time_str"],
        }

    async def book_appointment(**kwargs):
        events.append("booking")
        return "Success! Appointment successfully booked."

    monkeypatch.setattr(
        telegram.agent_module,
        "check_nail_appointment_availability",
        check_availability,
    )
    monkeypatch.setattr(telegram.agent_module, "book_nail_appointment", book_appointment)

    class ChatSession:
        def __init__(self, responses):
            self.responses = responses
            self.sent_messages = []

        async def send_message(self, message):
            self.sent_messages.append(message)
            return self.responses.pop(0)

    # A booking call without a preceding availability result is rejected.
    chat_session = ChatSession(
        [SimpleNamespace(function_calls=[], text="Your appointment is booked.")]
    )
    initial_response = SimpleNamespace(
        function_calls=[
            _function_call(
                telegram.BOOK_APPOINTMENT_TOOL,
                {
                    **slot_args,
                    "client_name": "Elena Rossi",
                    "client_phone": "+393123456789",
                },
            )
        ],
        text=None,
    )
    final_response, booking_result, booking_succeeded = (
        await telegram._handle_function_calls(
            response=initial_response,
            chat_session=chat_session,
            db=object(),
        )
    )
    assert events == []
    assert booking_result is None
    assert booking_succeeded is False
    assert len(chat_session.sent_messages) == 1
    assert final_response.text == "Your appointment is booked."
    assert "can't confirm a booking" in telegram._final_reply_text(
        final_response,
        booking_result,
        booking_succeeded,
    )

    # The model must receive the availability result before it can book.
    events.clear()
    chat_session = ChatSession(
        [
            SimpleNamespace(
                function_calls=[
                    _function_call(
                        telegram.BOOK_APPOINTMENT_TOOL,
                        {
                            **slot_args,
                            "client_name": "Elena Rossi",
                            "client_phone": "+393123456789",
                        },
                    )
                ],
                text=None,
            ),
            SimpleNamespace(
                function_calls=[], text="Your appointment is booked."
            ),
        ]
    )
    initial_response = SimpleNamespace(
        function_calls=[
            _function_call(telegram.CHECK_AVAILABILITY_TOOL, slot_args)
        ],
        text=None,
    )
    final_response, booking_result, booking_succeeded = (
        await telegram._handle_function_calls(
            response=initial_response,
            chat_session=chat_session,
            db=object(),
        )
    )
    assert events == ["availability", "booking"]
    assert booking_result.startswith("Success!")
    assert booking_succeeded is True
    assert len(chat_session.sent_messages) == 2
    assert final_response.text == "Your appointment is booked."
    assert telegram._final_reply_text(
        final_response,
        booking_result,
        booking_succeeded,
    ) == final_response.text


@pytest.mark.asyncio
async def test_booking_rechecks_database_conflict(monkeypatch):
    async def get_service_by_id(**kwargs):
        return SimpleNamespace(duration=60)

    async def check_appointment_conflict(**kwargs):
        return True

    async def unexpected_create(**kwargs):
        pytest.fail("A conflicting appointment must not be created")

    monkeypatch.setattr(telegram.crud, "get_service_by_id", get_service_by_id)
    monkeypatch.setattr(
        telegram.crud, "check_appointment_conflict", check_appointment_conflict
    )
    monkeypatch.setattr(telegram.crud, "create_appointment", unexpected_create)

    result = await telegram.book_nail_appointment(
        service_id=4,
        start_time_str="2026-12-01T10:00:00+01:00",
        client_name="Elena Rossi",
        client_phone="+393123456789",
        db=object(),
    )

    assert "already booked" in result


@pytest.mark.parametrize(
    "start_time_str",
    [
        "2026-12-01T08:59:00+01:00",
        "2026-12-01T19:01:00+01:00",
    ],
)
@pytest.mark.asyncio
async def test_booking_rejects_starts_outside_working_hours(
    monkeypatch, start_time_str
):
    async def get_service_by_id(**_kwargs):
        return SimpleNamespace(duration=60)

    async def unexpected_conflict_check(**_kwargs):
        pytest.fail("Out-of-hours starts must not reach appointment creation.")

    monkeypatch.setattr(telegram.crud, "get_service_by_id", get_service_by_id)
    monkeypatch.setattr(
        telegram.crud,
        "check_appointment_conflict",
        unexpected_conflict_check,
    )

    result = await telegram.book_nail_appointment(
        service_id=4,
        start_time_str=start_time_str,
        client_name="Elena Rossi",
        client_phone="+393123456789",
        db=object(),
    )

    assert result.startswith("Appointments may start")


@pytest.mark.asyncio
async def test_booking_creates_guest_without_email(monkeypatch):
    observed = {}

    async def get_service_by_id(**kwargs):
        return SimpleNamespace(duration=60)

    async def check_appointment_conflict(**kwargs):
        return False

    async def get_or_create_guest_user(**kwargs):
        observed.update(kwargs)
        return SimpleNamespace(id=12)

    async def create_appointment(**kwargs):
        observed["appointment"] = kwargs["appointment"]
        return SimpleNamespace(start_time=kwargs["appointment"].start_time)

    monkeypatch.setattr(telegram.crud, "get_service_by_id", get_service_by_id)
    monkeypatch.setattr(
        telegram.crud, "check_appointment_conflict", check_appointment_conflict
    )
    monkeypatch.setattr(
        telegram.crud, "get_or_create_guest_user", get_or_create_guest_user
    )
    async def link_telegram_user_to_client(**_kwargs):
        return True

    monkeypatch.setattr(
        telegram.crud, "link_telegram_user_to_client", link_telegram_user_to_client
    )
    monkeypatch.setattr(telegram.crud, "create_appointment", create_appointment)

    result = await telegram.book_nail_appointment(
        service_id=4,
        start_time_str="2026-12-01T10:00:00+01:00",
        client_name="Elena Rossi",
        client_phone="+393123456789",
        db=object(),
    )

    assert result.startswith("Success!")
    assert observed["client_name"] == "Elena"
    assert observed["client_email"] is None
    assert observed["appointment"].client_email is None
    assert observed["appointment"].client_name == "Elena"


@pytest.mark.asyncio
async def test_booking_confirmation_uses_persisted_appointment_time(monkeypatch):
    async def get_service_by_id(**kwargs):
        return SimpleNamespace(duration=60)

    async def check_appointment_conflict(**kwargs):
        return False

    async def get_or_create_guest_user(**kwargs):
        return SimpleNamespace(id=12)

    async def create_appointment(**kwargs):
        return SimpleNamespace(
            start_time=datetime.fromisoformat("2026-12-10T09:00:00+00:00")
        )

    monkeypatch.setattr(telegram.crud, "get_service_by_id", get_service_by_id)
    monkeypatch.setattr(
        telegram.crud, "check_appointment_conflict", check_appointment_conflict
    )
    monkeypatch.setattr(
        telegram.crud, "get_or_create_guest_user", get_or_create_guest_user
    )
    monkeypatch.setattr(telegram.crud, "create_appointment", create_appointment)

    result = await telegram.book_nail_appointment(
        service_id=4,
        start_time_str="2026-12-10T10:00:00+01:00",
        client_name="Elena Rossi",
        client_phone="+393123456789",
        db=object(),
    )

    assert "2026-12-10 10:00 (Europe/Rome)" in result


@pytest.mark.asyncio
async def test_availability_check_uses_service_duration_and_database_conflicts(
    monkeypatch,
):
    observed = {}

    async def get_service_by_id(**kwargs):
        return SimpleNamespace(duration=45)

    async def check_appointment_conflict(**kwargs):
        observed.update(kwargs)
        return False

    monkeypatch.setattr(telegram.crud, "get_service_by_id", get_service_by_id)
    monkeypatch.setattr(
        telegram.crud, "check_appointment_conflict", check_appointment_conflict
    )

    rome_tz = ZoneInfo("Europe/Rome")
    future_day = datetime.now(rome_tz) + timedelta(days=7)
    start_time = future_day.replace(hour=10, minute=0, second=0, microsecond=0)

    result = await telegram.check_nail_appointment_availability(
        service_id=4,
        start_time_str=start_time.isoformat(),
        db=object(),
    )

    assert result["available"] is True
    assert observed["start_time"] == start_time
    assert (observed["end_time"] - observed["start_time"]).total_seconds() == 2700


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_appointment", [None, object()])
async def test_crud_conflict_check_handles_zero_or_multiple_results(
    existing_appointment,
):
    class FakeDatabase:
        async def execute(self, statement):
            return SimpleNamespace(
                scalars=lambda: SimpleNamespace(
                    first=lambda: existing_appointment
                )
            )

    has_conflict = await telegram.crud.check_appointment_conflict(
        db=FakeDatabase(),
        start_time=datetime.fromisoformat("2026-12-01T10:00:00+01:00"),
        end_time=datetime.fromisoformat("2026-12-01T11:00:00+01:00"),
    )

    assert has_conflict is (existing_appointment is not None)


@pytest.mark.parametrize(
    ("start", "end", "buffer_min", "blocked"),
    [
        ("2026-12-07T16:00:00", "2026-12-07T17:00:00", 0, True),  # Monday
        ("2026-12-08T18:00:00", "2026-12-08T19:00:00", 0, True),  # Tuesday
        ("2026-12-09T17:00:00", "2026-12-09T17:40:00", 0, True),  # Wednesday
        ("2026-12-10T17:00:00", "2026-12-10T18:00:00", 0, True),  # Thursday
        ("2026-12-11T16:30:00", "2026-12-11T17:00:00", 0, True),  # Friday
        ("2026-12-08T15:50:00", "2026-12-08T16:00:00", 10, True),  # Buffer
        ("2026-12-07T17:00:00", "2026-12-07T18:00:00", 0, False),
        ("2026-12-09T17:40:00", "2026-12-09T18:00:00", 0, False),
        ("2026-12-12T16:00:00", "2026-12-12T17:00:00", 0, False),  # Saturday
        ("2026-12-13T16:00:00", "2026-12-13T17:00:00", 0, False),  # Sunday
    ],
)
def test_weekly_blocked_windows_are_checked_in_rome(
    start, end, buffer_min, blocked
):
    rome = telegram.ROME
    start_time = datetime.fromisoformat(start).replace(tzinfo=rome)
    end_time = datetime.fromisoformat(end).replace(tzinfo=rome)

    assert telegram.crud.is_appointment_in_weekly_blocked_window(
        start_time,
        end_time,
        buffer_min=buffer_min,
    ) is blocked


@pytest.mark.asyncio
async def test_conflict_check_rejects_weekly_blocked_time_without_database_conflict():
    class FakeDatabase:
        async def execute(self, _statement):
            pytest.fail("Weekly blocked windows should be rejected before DB query.")

    blocked = await telegram.crud.check_appointment_conflict(
        db=FakeDatabase(),
        start_time=datetime(2026, 12, 8, 17, 0, tzinfo=telegram.ROME),
        end_time=datetime(2026, 12, 8, 18, 0, tzinfo=telegram.ROME),
    )
    assert blocked is True


@pytest.mark.asyncio
async def test_conflict_check_applies_weekly_schedule_after_utc_conversion():
    class FakeDatabase:
        async def execute(self, _statement):
            pytest.fail("UTC 15:00 is 16:00 in Rome on Tuesday and is blocked.")

    blocked = await telegram.crud.check_appointment_conflict(
        db=FakeDatabase(),
        start_time=datetime.fromisoformat("2026-12-08T15:00:00+00:00"),
        end_time=datetime.fromisoformat("2026-12-08T16:00:00+00:00"),
    )
    assert blocked is True


def test_appointment_create_allows_omitted_client_email():
    appointment = AppointmentCreate(
        service_id=4,
        start_time=datetime.fromisoformat("2026-12-01T10:00:00+01:00"),
        client_name="Elena Rossi",
        client_phone="+393123456789",
    )

    assert appointment.client_email is None
    assert User.__table__.c.email.nullable is True
    assert UserResponse(
        id=1,
        username="Elena Rossi",
        email=None,
        phone="+393123456789",
    ).email is None


class _FakeTelegramResponse:
    def __init__(self, message_id):
        self.message_id = message_id

    def raise_for_status(self):
        return None

    def json(self):
        return {"ok": True, "result": {"message_id": self.message_id}}


class _FakeTelegramClient:
    instances = []

    def __init__(self):
        self.requests = []
        self.next_message_id = 100
        self.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def post(self, url, json):
        self.requests.append((url, json))
        response = _FakeTelegramResponse(self.next_message_id)
        self.next_message_id += 1
        return response


class _FakeRequest:
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


def _mock_telegram_turn_database(monkeypatch, *, services=None):
    class FakeDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    async def get_profile(**_kwargs):
        return None

    async def get_history(**_kwargs):
        return []

    async def get_services(**_kwargs):
        return services or [], 0

    async def save_message(**_kwargs):
        return None

    monkeypatch.setattr(telegram.webhook_module, "AsyncSessionLocal", FakeDB)
    monkeypatch.setattr(telegram.crud, "get_user_by_telegram_id", get_profile)
    monkeypatch.setattr(telegram.crud, "get_recent_chat_messages", get_history)
    monkeypatch.setattr(telegram.crud, "get_services", get_services)
    monkeypatch.setattr(telegram.crud, "save_chat_message", save_message)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "expected_language"),
    [
        ("Qual è il vostro indirizzo?", "it"),
        ("Где вы находитесь? Нужен адрес", "ru"),
        ("What is your address?", "en"),
    ],
)
async def test_location_request_sends_localized_address_and_pin(
    monkeypatch, text, expected_language
):
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(telegram.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(telegram.settings, "telegram_bot_token", SecretStr("test-token"))
    monkeypatch.setattr(telegram.settings, "salon_name", "Lena Nail Studio")
    monkeypatch.setattr(telegram.settings, "salon_address", "Via Roma 12, Rome")
    monkeypatch.setattr(telegram.settings, "salon_latitude", 41.9)
    monkeypatch.setattr(telegram.settings, "salon_longitude", 12.5)
    monkeypatch.setattr(telegram.settings, "google_maps_url", None)
    monkeypatch.setattr(telegram.settings, "forward_client_messages_to_admin", False)
    monkeypatch.setattr(telegram.settings, "admin_telegram_chat_id", None)

    await telegram.telegram_webhook(
        _FakeRequest(
            {
                "update_id": 88,
                "message": {"chat": {"id": 123}, "text": text},
            }
        ),
        db=object(),
    )

    requests = _FakeTelegramClient.instances[0].requests
    assert len(requests) == 2
    message_url, message_payload = requests[0]
    location_url, location_payload = requests[1]
    assert message_url.endswith("/sendMessage")
    assert "Lena Nail Studio" in message_payload["text"]
    assert "Via Roma 12, Rome" in message_payload["text"]
    assert "https://www.google.com/maps/search/?api=1&query=" in message_payload["text"]
    assert location_url.endswith("/sendLocation")
    assert location_payload == {
        "chat_id": 123,
        "latitude": 41.9,
        "longitude": 12.5,
    }
    if expected_language == "it":
        assert "Studio privato" in message_payload["text"]
    elif expected_language == "ru":
        assert "Частная домашняя студия" in message_payload["text"]
    else:
        assert "private home studio" in message_payload["text"]


@pytest.mark.asyncio
async def test_location_uses_explicit_maps_url(monkeypatch):
    monkeypatch.setattr(telegram.settings, "salon_name", "Lena Nail Studio")
    monkeypatch.setattr(telegram.settings, "salon_address", "Via Roma 12, Rome")
    monkeypatch.setattr(
        telegram.settings,
        "google_maps_url",
        "https://maps.example/private-studio",
    )

    message = telegram._localized_location_message("en")

    assert "https://maps.example/private-studio" in message
    assert "google.com/maps/search" not in message


@pytest.mark.asyncio
async def test_duplicate_update_id_is_ignored(monkeypatch):
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(telegram.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(telegram.settings, "telegram_bot_token", SecretStr("test-token"))
    monkeypatch.setattr(telegram.settings, "salon_latitude", None)
    monkeypatch.setattr(telegram.settings, "salon_longitude", None)
    request = _FakeRequest(
        {
            "update_id": 99,
            "message": {"chat": {"id": 123}, "text": "Where are you?"},
        }
    )

    class _FakeScalarResult:
        def __init__(self, value):
            self._value = value

        def scalar_one_or_none(self):
            return self._value

    class _FakeAsyncSession:
        def __init__(self):
            self.seen_ids: set[int] = set()

        async def execute(self, stmt):
            update_id = stmt.compile().params.get("update_id")
            if update_id in self.seen_ids:
                return _FakeScalarResult(None)
            self.seen_ids.add(update_id)
            return _FakeScalarResult(update_id)

        async def commit(self):
            pass

    fake_db = _FakeAsyncSession()

    await telegram.telegram_webhook(request, db=fake_db)
    duplicate_result = await telegram.telegram_webhook(request, db=fake_db)

    assert duplicate_result == {"ok": True, "duplicate": True}
    assert len(_FakeTelegramClient.instances[0].requests) == 1


@pytest.mark.asyncio
async def test_gemini_503_is_retried_with_backoff(monkeypatch):
    from google.genai.errors import ServerError

    class FlakyChat:
        def __init__(self):
            self.calls = 0

        async def send_message(self, _message):
            self.calls += 1
            if self.calls < 3:
                raise ServerError(
                    503,
                    {"error": {"status": "UNAVAILABLE", "message": "overloaded"}},
                )
            return "ok"

    delays = []

    async def fake_sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(telegram.asyncio, "sleep", fake_sleep)
    chat = FlakyChat()

    result = await telegram._send_gemini_message(chat, "hello")

    assert result == "ok"
    assert chat.calls == 3
    assert delays == [0.5, 1.0]


def test_gemini_fallback_error_filter_handles_503_and_429():
    from google.genai.errors import ClientError, ServerError

    assert telegram._should_fallback_gemini_model(
        ServerError(503, {"error": {"message": "unavailable"}})
    )
    assert telegram._should_fallback_gemini_model(
        ClientError(429, {"error": {"message": "rate limited"}})
    )
    assert not telegram._should_fallback_gemini_model(
        ServerError(500, {"error": {"message": "internal error"}})
    )


def test_create_chat_session_configures_tools_and_auto_calling(monkeypatch):
    observed = {}
    expected_session = object()

    class Chats:
        def create(self, **kwargs):
            observed.update(kwargs)
            return expected_session

    monkeypatch.setattr(
        telegram,
        "gemini_client",
        SimpleNamespace(aio=SimpleNamespace(chats=Chats())),
    )
    monkeypatch.setattr(
        telegram.agent_module,
        "gemini_client",
        telegram.gemini_client,
    )
    history = [SimpleNamespace(role="user", parts=[])]

    session = telegram._create_chat_session(
        model_name="gemini-test",
        history=history,
        system_instruction="System prompt",
    )

    assert session is expected_session
    assert observed["model"] == "gemini-test"
    assert observed["history"] == history
    assert observed["config"].system_instruction == "System prompt"
    assert observed["config"].tools == telegram.TELEGRAM_TOOLS
    assert (
        observed["config"]
        .tool_config.function_calling_config.mode
        == "AUTO"
    )


@pytest.mark.asyncio
async def test_process_turn_uses_primary_gemini_model(monkeypatch):
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(telegram.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(telegram.settings, "telegram_bot_token", SecretStr("test-token"))
    _mock_telegram_turn_database(monkeypatch)
    created_sessions = []

    def create_session(**kwargs):
        created_sessions.append(kwargs)
        return object()

    async def send_message(chat_session, message):
        assert message == "Hello"
        assert chat_session is created_sessions[0]["session"]
        return SimpleNamespace(function_calls=[], text="Hi there.")

    original_create = create_session

    def create_session_with_instance(**kwargs):
        session = object()
        kwargs["session"] = session
        original_create(**kwargs)
        return session

    monkeypatch.setattr(
        telegram.webhook_module,
        "_create_chat_session",
        create_session_with_instance,
    )
    monkeypatch.setattr(telegram.webhook_module, "_send_gemini_message", send_message)

    await telegram._process_client_turn(
        chat_id=123,
        telegram_user_id="123",
        user_text="Hello",
    )

    assert created_sessions[0]["model_name"] == "gemini-3.5-flash-lite"
    assert created_sessions[0]["history"] == []
    assert "Working hours" in created_sessions[0]["system_instruction"]
    assert _FakeTelegramClient.instances[0].requests[0][1]["text"] == "Hi there."


@pytest.mark.asyncio
async def test_process_turn_falls_back_to_secondary_model_on_primary_503(monkeypatch):
    from google.genai.errors import ServerError

    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(telegram.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(telegram.settings, "telegram_bot_token", SecretStr("test-token"))
    _mock_telegram_turn_database(monkeypatch)

    history = [SimpleNamespace(role="user", content="Earlier question")]
    monkeypatch.setattr(
        telegram.crud,
        "get_recent_chat_messages",
        lambda **_kwargs: None,
    )

    async def get_history(**_kwargs):
        return history

    monkeypatch.setattr(telegram.crud, "get_recent_chat_messages", get_history)
    created_sessions = []
    sessions = []

    def create_session(**kwargs):
        session = object()
        created_sessions.append(kwargs)
        sessions.append(session)
        return session

    sends = []

    async def send_message(chat_session, message):
        sends.append((chat_session, message))
        if chat_session is sessions[0]:
            raise ServerError(
                503,
                {"error": {"status": "UNAVAILABLE", "message": "raw overload details"}},
            )
        return SimpleNamespace(function_calls=[], text="Fallback replied.")

    monkeypatch.setattr(telegram.webhook_module, "_create_chat_session", create_session)
    monkeypatch.setattr(telegram.webhook_module, "_send_gemini_message", send_message)

    await telegram._process_client_turn(
        chat_id=124,
        telegram_user_id="124",
        user_text="Hello again",
    )

    assert [item["model_name"] for item in created_sessions] == [
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
    ]
    assert created_sessions[0]["history"] == created_sessions[1]["history"]
    assert created_sessions[0]["system_instruction"] == created_sessions[1]["system_instruction"]
    assert sends == [(sessions[0], "Hello again"), (sessions[1], "Hello again")]
    assert telegram.active_chats[124] is sessions[1]
    assert _FakeTelegramClient.instances[0].requests[0][1]["text"] == "Fallback replied."


@pytest.mark.asyncio
async def test_both_gemini_models_failing_sends_localized_fallback(monkeypatch):
    from google.genai.errors import ServerError

    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(telegram.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(telegram.settings, "telegram_bot_token", SecretStr("test-token"))
    _mock_telegram_turn_database(monkeypatch)
    sessions = []

    def create_session(**_kwargs):
        session = object()
        sessions.append(session)
        return session

    async def send_message(_chat_session, _message):
        raise ServerError(
            503,
            {"error": {"status": "UNAVAILABLE", "message": "raw overload details"}},
        )

    monkeypatch.setattr(telegram.webhook_module, "_create_chat_session", create_session)
    monkeypatch.setattr(telegram.webhook_module, "_send_gemini_message", send_message)

    await telegram._process_client_turn(
        chat_id=124,
        telegram_user_id="124",
        user_text="Привет, хочу записаться",
    )

    sent_text = _FakeTelegramClient.instances[0].requests[0][1]["text"]
    assert sent_text == telegram._localized_error_message("ru")
    assert "raw overload details" not in sent_text
    assert telegram.active_chats[124] is sessions[1]

@pytest.mark.asyncio
async def test_database_failure_sends_localized_fallback_without_details(monkeypatch):
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(telegram.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(telegram.settings, "telegram_bot_token", SecretStr("test-token"))

    async def fail_get_services(**_kwargs):
        raise RuntimeError("SECRET SQL traceback details")

    monkeypatch.setattr(telegram.crud, "get_services", fail_get_services)

    class FailedDB:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(telegram.webhook_module, "AsyncSessionLocal", FailedDB)

    async def get_profile(**_kwargs):
        return None

    async def get_history(**_kwargs):
        return []

    monkeypatch.setattr(telegram.crud, "get_user_by_telegram_id", get_profile)
    monkeypatch.setattr(telegram.crud, "get_recent_chat_messages", get_history)
    await telegram._process_client_turn(
        chat_id=123,
        telegram_user_id="123",
        user_text="Vorrei prenotare un appuntamento",
    )

    sent_text = _FakeTelegramClient.instances[0].requests[0][1]["text"]
    assert sent_text == telegram._localized_error_message("it")
    assert "SECRET SQL" not in sent_text


@pytest.mark.asyncio
async def test_debounce_batches_messages_for_one_user(monkeypatch):
    batches = []
    monkeypatch.setattr(telegram.webhook_module, "MESSAGE_DEBOUNCE_SECONDS", 0.02)

    async def record_turn(chat_id, telegram_user_id, user_text, **_kwargs):
        batches.append((chat_id, telegram_user_id, user_text))

    monkeypatch.setattr(telegram.webhook_module, "_process_client_turn", record_turn)

    await telegram._enqueue_message(100, "100", "Hello")
    await telegram.asyncio.sleep(0.005)
    await telegram._enqueue_message(100, "100", "I want an appointment")
    await telegram.asyncio.sleep(0.05)

    assert batches == [(100, "100", "Hello\nI want an appointment")]


@pytest.mark.asyncio
async def test_debounce_keeps_clients_in_separate_batches(monkeypatch):
    batches = []
    monkeypatch.setattr(telegram.webhook_module, "MESSAGE_DEBOUNCE_SECONDS", 0.01)

    async def record_turn(chat_id, telegram_user_id, user_text, **_kwargs):
        batches.append((chat_id, telegram_user_id, user_text))

    monkeypatch.setattr(telegram.webhook_module, "_process_client_turn", record_turn)

    await telegram._enqueue_message(100, "100", "Client one")
    await telegram._enqueue_message(200, "200", "Client two")
    await telegram.asyncio.sleep(0.04)

    assert sorted(batches) == [
        (100, "100", "Client one"),
        (200, "200", "Client two"),
    ]


@pytest.mark.asyncio
async def test_debounce_serializes_turns_for_the_same_telegram_user(monkeypatch):
    monkeypatch.setattr(telegram.webhook_module, "MESSAGE_DEBOUNCE_SECONDS", 0.005)
    first_started = telegram.asyncio.Event()
    release_first = telegram.asyncio.Event()
    active_turns = 0
    max_active_turns = 0
    completed = []

    async def record_turn(chat_id, telegram_user_id, user_text, **_kwargs):
        nonlocal active_turns, max_active_turns
        active_turns += 1
        max_active_turns = max(max_active_turns, active_turns)
        if user_text == "first":
            first_started.set()
            await release_first.wait()
        completed.append(user_text)
        active_turns -= 1

    monkeypatch.setattr(telegram.webhook_module, "_process_client_turn", record_turn)
    await telegram._enqueue_message(100, "user-1", "first")
    await first_started.wait()
    await telegram._enqueue_message(200, "user-1", "second")
    await telegram.asyncio.sleep(0.02)
    release_first.set()
    await telegram.asyncio.sleep(0.03)

    assert max_active_turns == 1
    assert completed == ["first", "second"]


@pytest.mark.asyncio
async def test_process_turn_discards_stale_reply_when_newer_message_arrives(monkeypatch):
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(telegram.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(
        telegram.settings,
        "telegram_bot_token",
        SecretStr("test-token"),
    )
    saved_roles = []
    _mock_telegram_turn_database(monkeypatch)

    async def save_message(**kwargs):
        saved_roles.append(kwargs["role"])

    monkeypatch.setattr(telegram.crud, "save_chat_message", save_message)
    monkeypatch.setattr(
        telegram.webhook_module,
        "_create_chat_session",
        lambda **_kwargs: object(),
    )
    generation_started = telegram.asyncio.Event()
    continue_generation = telegram.asyncio.Event()

    async def slow_gemini_reply(_chat_session, _user_text):
        generation_started.set()
        await continue_generation.wait()
        return SimpleNamespace(function_calls=[], text="Stale response")

    async def no_tool_calls(**kwargs):
        return kwargs["response"], None, False

    monkeypatch.setattr(
        telegram.webhook_module,
        "_send_gemini_message",
        slow_gemini_reply,
    )
    monkeypatch.setattr(
        telegram.webhook_module,
        "_handle_function_calls",
        no_tool_calls,
    )

    telegram.latest_turn_generations["123"] = 1
    old_turn = telegram.asyncio.create_task(
        telegram._process_client_turn(
            chat_id=123,
            telegram_user_id="123",
            user_text="What dates are free?",
            turn_generation=1,
        )
    )
    await generation_started.wait()
    await telegram._enqueue_message(
        chat_id=123,
        telegram_user_id="123",
        text="Tomorrow at 11",
    )
    continue_generation.set()
    await old_turn

    assert _FakeTelegramClient.instances == []
    assert "model" not in saved_roles
    assert telegram.latest_turn_generations["123"] == 2


@pytest.mark.asyncio
async def test_reschedule_requires_slot_check_and_confirms_old_and_new_times(
    monkeypatch,
):
    today = datetime.now(telegram.ROME).date()
    old_start = datetime.combine(
        today + telegram.timedelta(days=2),
        datetime.min.time().replace(hour=10),
        tzinfo=telegram.ROME,
    )
    new_start = datetime.combine(
        today + telegram.timedelta(days=5),
        datetime.min.time().replace(hour=11),
        tzinfo=telegram.ROME,
    )
    appointment = SimpleNamespace(
        id=42,
        service_id=7,
        start_time=old_start,
        end_time=old_start + telegram.timedelta(minutes=60),
        service=SimpleNamespace(name="Manicure"),
    )

    async def get_upcoming(**_kwargs):
        return SimpleNamespace(id=5), [appointment]

    monkeypatch.setattr(
        telegram.crud,
        "get_upcoming_appointments_for_telegram_user",
        get_upcoming,
    )

    async def update(**kwargs):
        appointment.start_time = kwargs["appointment_update"].start_time
        return appointment

    monkeypatch.setattr(telegram.crud, "update_appointment", update)
    checked_slots = {
        telegram._slot_key(7, new_start.isoformat(), 42)
    }

    result = await telegram.reschedule_booking(
        db=object(),
        telegram_user_id="123",
        appointment_id=42,
        start_time_str=new_start.isoformat(),
        available_slots=checked_slots,
    )

    assert result.startswith("Success!")
    assert old_start.strftime("%Y-%m-%d 10:00") in result
    assert new_start.strftime("%Y-%m-%d 11:00") in result
    assert checked_slots == set()


@pytest.mark.asyncio
async def test_reschedule_refuses_unchecked_time(monkeypatch):
    appointment = SimpleNamespace(
        id=42,
        service_id=7,
        start_time=datetime(2026, 12, 1, 10, 0, tzinfo=telegram.ROME),
        end_time=datetime(2026, 12, 1, 11, 0, tzinfo=telegram.ROME),
        service=SimpleNamespace(name="Manicure"),
    )
    monkeypatch.setattr(
        telegram.crud,
        "get_upcoming_appointments_for_telegram_user",
        lambda **_kwargs: None,
    )

    async def get_upcoming(**_kwargs):
        return SimpleNamespace(id=5), [appointment]

    monkeypatch.setattr(
        telegram.crud,
        "get_upcoming_appointments_for_telegram_user",
        get_upcoming,
    )

    async def unexpected_update(**_kwargs):
        pytest.fail("Unchecked reschedule must not reach the database update.")

    monkeypatch.setattr(telegram.crud, "update_appointment", unexpected_update)

    result = await telegram.reschedule_booking(
        db=object(),
        telegram_user_id="123",
        appointment_id=42,
        start_time_str="2026-12-05T11:00:00+01:00",
        available_slots=set(),
    )

    assert "haven't checked" in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "start_time_str",
    [
        "2026-12-05T08:59:00+01:00",
        "2026-12-05T19:01:00+01:00",
    ],
)
async def test_reschedule_rejects_starts_outside_working_hours(
    monkeypatch, start_time_str
):
    appointment = SimpleNamespace(
        id=42,
        service_id=7,
        start_time=datetime(2026, 12, 1, 10, 0, tzinfo=telegram.ROME),
        end_time=datetime(2026, 12, 1, 11, 0, tzinfo=telegram.ROME),
        service=SimpleNamespace(name="Manicure"),
    )

    async def get_upcoming(**_kwargs):
        return SimpleNamespace(id=5), [appointment]

    async def unexpected_update(**_kwargs):
        pytest.fail("Out-of-hours starts must not be persisted.")

    monkeypatch.setattr(
        telegram.crud,
        "get_upcoming_appointments_for_telegram_user",
        get_upcoming,
    )
    monkeypatch.setattr(telegram.crud, "update_appointment", unexpected_update)

    result = await telegram.reschedule_booking(
        db=object(),
        telegram_user_id="123",
        appointment_id=42,
        start_time_str=start_time_str,
        available_slots={
            telegram._slot_key(7, start_time_str, 42),
        },
    )

    assert result.startswith("Appointments may start")


@pytest.mark.asyncio
async def test_reschedule_function_loop_requires_lookup_then_availability(monkeypatch):
    events = []
    new_time = "2026-12-05T11:00:00+01:00"

    async def find_appointments(**_kwargs):
        events.append("lookup")
        return {"found": True, "appointments": [{"appointment_id": 42}]}

    async def check_availability(**kwargs):
        events.append("availability")
        assert kwargs["appointment_id"] == 42
        return {"available": True}

    async def reschedule(**kwargs):
        events.append("reschedule")
        assert telegram._slot_key(7, new_time, 42) in kwargs["available_slots"]
        return "Success! Rescheduled appointment #42."

    monkeypatch.setattr(telegram.agent_module, "find_upcoming_appointments", find_appointments)
    monkeypatch.setattr(
        telegram.agent_module,
        "check_nail_appointment_availability",
        check_availability,
    )
    monkeypatch.setattr(telegram.agent_module, "reschedule_booking", reschedule)

    class Chat:
        def __init__(self):
            self.responses = [
                SimpleNamespace(
                    function_calls=[
                        _function_call(
                            telegram.CHECK_AVAILABILITY_TOOL,
                            {
                                "service_id": 7,
                                "start_time_str": new_time,
                                "appointment_id": 42,
                            },
                        )
                    ],
                    text=None,
                ),
                SimpleNamespace(
                    function_calls=[
                        _function_call(
                            telegram.RESCHEDULE_BOOKING_TOOL,
                            {
                                "appointment_id": 42,
                                "start_time_str": new_time,
                            },
                        )
                    ],
                    text=None,
                ),
                SimpleNamespace(
                    function_calls=[],
                    text="Your appointment was moved.",
                ),
            ]

        async def send_message(self, _message):
            return self.responses.pop(0)

    response = SimpleNamespace(
        function_calls=[
            _function_call(telegram.FIND_UPCOMING_APPOINTMENTS_TOOL, {})
        ],
        text=None,
    )
    final_response, result, succeeded = await telegram._handle_function_calls(
        response=response,
        chat_session=Chat(),
        db=object(),
        telegram_user_id="123",
    )

    assert events == ["lookup", "availability", "reschedule"]
    assert result.startswith("Success!")
    assert succeeded is True
    assert final_response.text == "Your appointment was moved."


@pytest.mark.asyncio
async def test_crud_update_appointment_rejects_conflict_without_mutating(monkeypatch):
    import crud

    old_start = datetime(2026, 12, 1, 10, 0, tzinfo=telegram.ROME)
    appointment = SimpleNamespace(
        id=42,
        service_id=7,
        start_time=old_start,
        end_time=old_start + telegram.timedelta(minutes=60),
    )

    class FakeDB:
        async def get(self, _model, _service_id):
            return SimpleNamespace(duration=60)

    observed = {}

    async def conflict(**kwargs):
        observed.update(kwargs)
        return True

    monkeypatch.setattr(crud, "check_appointment_conflict", conflict)

    with pytest.raises(crud.AppointmentConflictError):
        await crud.update_appointment(
            db=FakeDB(),
            appointment=appointment,
            appointment_update=telegram.schemas.AppointmentUpdate(
                start_time=datetime(2026, 12, 5, 11, 0, tzinfo=telegram.ROME)
            ),
        )

    assert observed["exclude_appointment_id"] == 42
    assert appointment.start_time == old_start


@pytest.mark.asyncio
async def test_crud_update_appointment_rejects_outside_working_hours(monkeypatch):
    import crud

    old_start = datetime(2026, 12, 1, 10, 0, tzinfo=telegram.ROME)
    appointment = SimpleNamespace(
        id=42,
        service_id=7,
        start_time=old_start,
        end_time=old_start + telegram.timedelta(minutes=60),
    )

    class FakeDB:
        async def get(self, _model, _service_id):
            return SimpleNamespace(duration=60)

    async def unexpected_conflict_check(**_kwargs):
        pytest.fail("Out-of-hours updates must be rejected before conflict lookup.")

    monkeypatch.setattr(
        crud,
        "check_appointment_conflict",
        unexpected_conflict_check,
    )
    with pytest.raises(crud.AppointmentOutsideWorkingHoursError):
        await crud.update_appointment(
            db=FakeDB(),
            appointment=appointment,
            appointment_update=telegram.schemas.AppointmentUpdate(
                start_time=datetime(2026, 12, 5, 19, 1, tzinfo=telegram.ROME)
            ),
        )

    assert appointment.start_time == old_start


@pytest.mark.asyncio
async def test_crud_cancel_deletes_only_an_owned_upcoming_appointment(monkeypatch):
    import crud

    now = datetime(2026, 11, 30, 12, 0, tzinfo=telegram.ROME)
    appointment = SimpleNamespace(
        id=42,
        user_id=77,
        start_time=datetime(2026, 12, 1, 10, 0, tzinfo=telegram.ROME),
        service=SimpleNamespace(name="Manicure"),
    )
    async def get_user(_db, telegram_user_id):
        assert telegram_user_id == "123"
        return SimpleNamespace(id=77)

    monkeypatch.setattr(crud, "get_user_by_telegram_id", get_user)

    class FakeDB:
        def __init__(self, match, expected_appointment_id):
            self.match = match
            self.expected_appointment_id = expected_appointment_id
            self.deleted = []
            self.committed = False

        async def execute(self, statement):
            compiled = statement.compile()
            params = compiled.params
            assert self.expected_appointment_id in params.values()
            assert 77 in params.values()
            assert now in params.values()
            item = appointment if self.match else None
            return SimpleNamespace(
                scalars=lambda: SimpleNamespace(first=lambda: item)
            )

        async def delete(self, item):
            self.deleted.append(item)

        async def commit(self):
            self.committed = True

    valid_db = FakeDB(match=True, expected_appointment_id=42)
    cancelled = await crud.cancel_upcoming_appointment_for_telegram_user(
        db=valid_db,
        telegram_user_id="123",
        appointment_id=42,
        now=now,
    )
    assert cancelled is appointment
    assert valid_db.deleted == [appointment]
    assert valid_db.committed is True

    for appointment_id in (41, 42):
        unauthorized_or_missing_db = FakeDB(
            match=False,
            expected_appointment_id=appointment_id,
        )
        cancelled = await crud.cancel_upcoming_appointment_for_telegram_user(
            db=unauthorized_or_missing_db,
            telegram_user_id="123",
            appointment_id=appointment_id,
            now=now,
        )
        assert cancelled is None
        assert unauthorized_or_missing_db.deleted == []
        assert unauthorized_or_missing_db.committed is False


@pytest.mark.asyncio
async def test_cancel_booking_confirmation_uses_rome_time_and_service(monkeypatch):
    appointment = SimpleNamespace(
        id=42,
        start_time=datetime(2026, 12, 1, 9, 0, tzinfo=telegram.ROME),
        service=SimpleNamespace(name="Manicure"),
    )
    observed = {}

    async def cancel(**kwargs):
        observed.update(kwargs)
        return appointment

    monkeypatch.setattr(
        telegram.crud,
        "cancel_upcoming_appointment_for_telegram_user",
        cancel,
    )
    result = await telegram.cancel_booking(
        db=object(),
        telegram_user_id="123",
        appointment_id=42,
    )

    assert observed["telegram_user_id"] == "123"
    assert observed["appointment_id"] == 42
    assert "Manicure" in result
    assert "2026-12-01 09:00 (Europe/Rome)" in result


@pytest.mark.asyncio
async def test_cancel_tool_requires_telegram_identity():
    class Chat:
        async def send_message(self, _message):
            return SimpleNamespace(function_calls=[], text="Okay.")

    response, result, succeeded = await telegram._handle_function_calls(
        response=SimpleNamespace(
            function_calls=[
                _function_call(
                    telegram.CANCEL_BOOKING_TOOL,
                    {"appointment_id": 42},
                )
            ],
            text=None,
        ),
        chat_session=Chat(),
        db=object(),
    )

    assert "couldn't verify your profile" in result
    assert succeeded is False
    assert telegram._final_reply_text(response, result, succeeded) == result


@pytest.mark.asyncio
async def test_cancel_tool_finds_then_cancels_selected_appointment(monkeypatch):
    events = []

    async def find_appointments(**_kwargs):
        events.append("find")
        return {"found": True, "appointments": [{"appointment_id": 42}]}

    async def cancel(**kwargs):
        events.append(("cancel", kwargs["appointment_id"]))
        return "Success! Your appointment was cancelled."

    monkeypatch.setattr(telegram.agent_module, "find_upcoming_appointments", find_appointments)
    monkeypatch.setattr(telegram.agent_module, "cancel_booking", cancel)

    class Chat:
        def __init__(self):
            self.responses = [
                SimpleNamespace(
                    function_calls=[
                        _function_call(telegram.CANCEL_BOOKING_TOOL, {"appointment_id": 42})
                    ],
                    text=None,
                ),
                SimpleNamespace(function_calls=[], text="It was cancelled."),
            ]

        async def send_message(self, _message):
            return self.responses.pop(0)

    response, result, succeeded = await telegram._handle_function_calls(
        response=SimpleNamespace(
            function_calls=[
                _function_call(telegram.FIND_UPCOMING_APPOINTMENTS_TOOL, {})
            ],
            text=None,
        ),
        chat_session=Chat(),
        db=object(),
        telegram_user_id="123",
    )

    assert events == ["find", ("cancel", 42)]
    assert result == "Success! Your appointment was cancelled."
    assert succeeded is True
    assert response.text == "It was cancelled."


def test_system_instruction_uses_private_studio_and_first_name_only(monkeypatch):
    monkeypatch.setattr(telegram.settings, "salon_name", "Lena Private Studio")
    monkeypatch.setattr(telegram.settings, "salon_address", "Via Roma 12, Rome")
    profile = SimpleNamespace(username="Elena Rossi")

    prompt = telegram._build_system_instruction(
        current_local_time=datetime(2026, 11, 30, 20, 0, tzinfo=telegram.ROME),
        services_text="- Manicure",
        profile=profile,
    )

    assert "Monday through Sunday, 09:00–19:00 Europe/Rome" in prompt
    assert "19:00 is the latest allowed appointment START time" in prompt
    assert "Known client first name: Elena." in prompt
    assert "Elena Rossi" not in prompt
    assert "salon" not in prompt.casefold()
    assert "first name only" in prompt
    assert "surname" in prompt
    assert "ask which day and time they prefer" in prompt
    assert "Do not invent, choose, or offer a specific time" in prompt
    assert "Добро пожаловать к Лене" in prompt
    assert "'Маникюр без покрытия'" in prompt
    assert "'Маникюр с гель-лаком'" in prompt
    assert "'Наращивание'" in prompt
    assert "Маникюр' is masculine" in prompt


@pytest.mark.asyncio
async def test_chat_history_is_limited_to_current_session_gap():
    now = datetime(2026, 12, 1, 12, 0, tzinfo=telegram.ROME)

    class FakeDB:
        def __init__(self, latest_message_at):
            self.latest_message_at = latest_message_at
            self.execute_called = False

        async def scalar(self, _query):
            return self.latest_message_at

        async def execute(self, _query):
            self.execute_called = True
            messages = [
                SimpleNamespace(role="model", content="reply"),
                SimpleNamespace(role="user", content="recent"),
            ]
            return SimpleNamespace(
                scalars=lambda: SimpleNamespace(all=lambda: messages)
            )

    recent_db = FakeDB(now - telegram.timedelta(hours=1))
    recent = await telegram.crud.get_recent_chat_messages(
        db=recent_db,
        telegram_user_id="123",
        now=now,
    )
    assert [message.content for message in recent] == ["recent", "reply"]
    assert recent_db.execute_called is True

    stale_db = FakeDB(now - telegram.timedelta(hours=13))
    stale = await telegram.crud.get_recent_chat_messages(
        db=stale_db,
        telegram_user_id="123",
        now=now,
    )
    assert stale == []
    assert stale_db.execute_called is False


@pytest.mark.asyncio
async def test_appointment_update_ignores_null_optional_fields(monkeypatch):
    import crud

    appointment = SimpleNamespace(
        id=42,
        service_id=7,
        start_time=datetime(2026, 12, 1, 10, 0, tzinfo=telegram.ROME),
        end_time=datetime(2026, 12, 1, 11, 0, tzinfo=telegram.ROME),
    )

    class FakeDB:
        async def get(self, _model, _service_id):
            return SimpleNamespace(duration=60)

        async def commit(self):
            pass

        async def refresh(self, _appointment, attribute_names):
            assert attribute_names == ["service"]

    async def no_conflict(**_kwargs):
        pytest.fail("No schedule change should require a conflict check.")

    monkeypatch.setattr(crud, "check_appointment_conflict", no_conflict)
    updated = await crud.update_appointment(
        db=FakeDB(),
        appointment=appointment,
        appointment_update=telegram.schemas.AppointmentUpdate(service_id=None),
    )

    assert updated is appointment
    assert appointment.service_id == 7


@pytest.mark.asyncio
async def test_client_message_forwarding_stores_admin_to_client_mapping(monkeypatch):
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(telegram.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(telegram.settings, "telegram_bot_token", SecretStr("test-token"))
    monkeypatch.setattr(telegram.settings, "admin_telegram_chat_id", 9001)
    monkeypatch.setattr(telegram.settings, "forward_client_messages_to_admin", True)

    async def discard_client_turn(**_kwargs):
        return None

    monkeypatch.setattr(telegram.webhook_module, "_enqueue_message", discard_client_turn)

    class Chat:
        async def send_message(self, _text):
            return SimpleNamespace(function_calls=[], text="Hello from the bot.")

    client_chat_id = 456
    telegram.active_chats[client_chat_id] = Chat()
    telegram.active_chat_dates[client_chat_id] = datetime.now(telegram.ROME).date()

    await telegram.telegram_webhook(
        _FakeRequest(
            {
                "update_id": 120,
                "message": {
                    "message_id": 32,
                    "chat": {"id": client_chat_id},
                    "from": {
                        "id": 789,
                        "first_name": "Elena",
                        "last_name": "Rossi",
                        "username": "elena",
                    },
                    "text": "Can someone help me?",
                },
            }
        ),
        db=object(),
    )

    client_requests = [
        request
        for fake_client in _FakeTelegramClient.instances
        for request in fake_client.requests
    ]
    assert len(client_requests) == 1
    forwarded_url, forwarded_payload = client_requests[0]
    assert forwarded_url.endswith("/sendMessage")
    assert forwarded_payload["chat_id"] == 9001
    assert "Name: Elena" in forwarded_payload["text"]
    assert "Rossi" not in forwarded_payload["text"]
    assert "@elena" in forwarded_payload["text"]
    # assert "Client chat_id: 456" in forwarded_payload["text"]
    assert "Can someone help me?" in forwarded_payload["text"]
    assert telegram.admin_message_clients[100] == client_chat_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender", "expected_label"),
    [
        ({"id": 789, "username": "elena"}, "@elena"),
        ({"id": 789}, "Client"),
    ],
)
async def test_forward_sender_label_falls_back_to_username_or_client(
    monkeypatch,
    sender,
    expected_label,
):
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(telegram.settings, "admin_telegram_chat_id", 9001)
    monkeypatch.setattr(telegram.settings, "forward_client_messages_to_admin", True)
    fake_client = _FakeTelegramClient()

    await telegram._forward_client_message(
        client=fake_client,
        bot_token="test-token",
        message={
            "chat": {"id": 456},
            "from": sender,
            "text": "Question",
        },
    )

    forwarded_text = fake_client.requests[0][1]["text"]
    assert f"Name: {expected_label}" in forwarded_text


@pytest.mark.asyncio
async def test_admin_reply_is_delivered_to_mapped_client(monkeypatch):
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(telegram.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(telegram.settings, "telegram_bot_token", SecretStr("test-token"))
    monkeypatch.setattr(telegram.settings, "admin_telegram_chat_id", 9001)
    telegram._store_admin_message_mapping(321, 456)

    await telegram.telegram_webhook(
        _FakeRequest(
            {
                "update_id": 121,
                "message": {
                    "message_id": 654,
                    "chat": {"id": 9001, "type": "private"},
                    "from": {"id": 9001, "first_name": "Admin"},
                    "text": "I can help you with that.",
                    "reply_to_message": {"message_id": 321},
                },
            }
        ),
        db=object(),
    )

    requests = _FakeTelegramClient.instances[0].requests
    assert requests[0] == (
        "https://api.telegram.org/bottest-token/sendMessage",
        {"chat_id": 456, "text": "I can help you with that."},
    )
    assert requests[1][1] == {
        "chat_id": 9001,
        "text": "Your reply was delivered to the client.",
    }


@pytest.mark.asyncio
async def test_sender_other_than_admin_cannot_route_admin_reply(monkeypatch):
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(telegram.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(telegram.settings, "telegram_bot_token", SecretStr("test-token"))
    monkeypatch.setattr(telegram.settings, "admin_telegram_chat_id", 9001)
    telegram._store_admin_message_mapping(321, 456)

    result = await telegram.telegram_webhook(
        _FakeRequest(
            {
                "update_id": 122,
                "message": {
                    "message_id": 655,
                    "chat": {"id": 9001, "type": "private"},
                    "from": {"id": 777, "first_name": "Imposter"},
                    "text": "Unauthorized message",
                    "reply_to_message": {"message_id": 321},
                },
            }
        ),
        db=object(),
    )

    assert result == {"ok": True}
    assert _FakeTelegramClient.instances == []


def test_database_engine_has_connection_health_pool_settings():
    from database import engine

    assert isinstance(engine, AsyncEngine)
    assert engine.pool._pre_ping is True
    assert engine.pool._recycle > 0

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language_code", "expected_lang"),
    [
        ("it", "it"),
        ("it-IT", "it"),
        ("ru", "ru"),
        ("ru-RU", "ru"),
        ("en", "en"),
        ("en-US", "en"),
        (None, "en"),
    ],
)
async def test_start_command_sends_localized_welcome_without_enqueue(
    language_code: str | None,
    expected_lang: str,
) -> None:
    payload = {
        "update_id": 9001,
        "message": {
            "message_id": 1,
            "chat": {"id": 123456, "type": "private"},
            "from": {
                "id": 123456,
                "first_name": "TestUser",
                "language_code": language_code,
            },
            "text": "/start",
        },
    }

    request = MagicMock()
    request.json = AsyncMock(return_value=payload)
    db_mock = MagicMock()

    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with (
        patch.object(telegram.webhook_module, "_mark_update_processed", return_value=True),
        patch.object(telegram.webhook_module, "httpx") as mock_httpx,
        patch.object(
            telegram.webhook_module, "_send_telegram_message", new_callable=AsyncMock
        ) as mock_send,
        patch.object(
            telegram.webhook_module, "_enqueue_message", new_callable=AsyncMock
        ) as mock_enqueue,
    ):
        mock_httpx.AsyncClient.return_value = mock_client

        result = await telegram.telegram_webhook(request, db_mock)

    assert result == {"ok": True}
    mock_send.assert_awaited_once()
    sent_args, sent_kwargs = mock_send.await_args
    sent_text = sent_kwargs.get("text") if "text" in sent_kwargs else sent_args[3]
    assert sent_text == telegram.WELCOME_MESSAGES[expected_lang]
    mock_enqueue.assert_not_awaited()


# testing bot_reply(single clean summary)
@pytest.mark.asyncio
async def test_forward_bot_reply_sends_when_enabled_and_skips_when_disabled(monkeypatch):
    sender = getattr(telegram, "sender_module", telegram)
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(sender.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(sender.settings, "forward_client_messages_to_admin", True)
    monkeypatch.setattr(sender.settings, "admin_telegram_chat_id", 999000111)

    async with _FakeTelegramClient() as client:
        await sender._forward_bot_reply(
            client=client,
            bot_token="test-token",
            client_chat_id=123,
            client_name="Xavier",
            reply_text="Certamente, abbiamo disponibilità oggi alle 15:00.",
        )

    requests = _FakeTelegramClient.instances[0].requests
    assert len(requests) == 1
    url, payload = requests[0]
    assert url.endswith("/bottest-token/sendMessage")
    assert payload["chat_id"] == 999000111
    assert "Xavier" in payload["text"]
    assert "Certamente, abbiamo disponibilità oggi alle 15:00." in payload["text"]

    # Ensure disabled forwarding sends nothing
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(sender.settings, "forward_client_messages_to_admin", False)
    async with _FakeTelegramClient() as client:
        await sender._forward_bot_reply(
            client=client,
            bot_token="test-token",
            client_chat_id=123,
            client_name="Xavier",
            reply_text="Should not forward",
        )
    assert len(_FakeTelegramClient.instances[0].requests) == 0


# alerts to admin
@pytest.mark.asyncio
async def test_notify_admin_booking_event_formats_alert(monkeypatch):
    sender = getattr(telegram, "sender_module", telegram)
    _FakeTelegramClient.instances.clear()
    monkeypatch.setattr(sender.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(sender.settings, "forward_client_messages_to_admin", True)
    monkeypatch.setattr(sender.settings, "admin_telegram_chat_id", 999000111)

    async with _FakeTelegramClient() as client:
        await sender._notify_admin_booking_event(
            client=client,
            bot_token="test-token",
            client_chat_id=123,
            client_name="Xavier",
            booking_result="Success! Appointment successfully booked for Xavier at 2026-12-12 15:00 (Europe/Rome).",
        )

    requests = _FakeTelegramClient.instances[0].requests
    assert len(requests) == 1
    url, payload = requests[0]
    assert url.endswith("/bottest-token/sendMessage")
    assert payload["chat_id"] == 999000111
    assert "Xavier" in payload["text"]
    assert "2026-12-12 15:00" in payload["text"]


@pytest.mark.asyncio
async def test_process_client_turn_mirrors_reply_and_sends_booking_alert(monkeypatch):
    webhook_mod = getattr(telegram, "webhook_module", telegram)
    _FakeTelegramClient.instances.clear()
    _mock_telegram_turn_database(monkeypatch)

    monkeypatch.setattr(webhook_mod, "httpx", httpx)
    monkeypatch.setattr(webhook_mod.httpx, "AsyncClient", _FakeTelegramClient)
    monkeypatch.setattr(telegram.settings, "telegram_bot_token", SecretStr("test-token"))
    monkeypatch.setattr(telegram.settings, "forward_client_messages_to_admin", True)
    monkeypatch.setattr(telegram.settings, "admin_telegram_chat_id", 999000111)

    class _DummyResponse:
        text = "Prenotazione confermata per domani alle 10:00."
        function_calls = []

    class _DummyChatSession:
        pass

    monkeypatch.setattr(webhook_mod, "_create_chat_session", lambda **kwargs: _DummyChatSession())

    async def _fake_send_gemini_message(chat_session, message):
        return _DummyResponse()

    async def _fake_handle_function_calls(**kwargs):
        return (
            _DummyResponse(),
            "Success! Appointment successfully booked for client at 2026-12-11 10:00 (Europe/Rome).",
            True,
        )

    monkeypatch.setattr(webhook_mod, "_send_gemini_message", _fake_send_gemini_message)
    monkeypatch.setattr(webhook_mod, "_handle_function_calls", _fake_handle_function_calls)

    await webhook_mod._process_client_turn(
        chat_id=123,
        telegram_user_id="123",
        user_text="Vorrei prenotare domani alle 10:00",
    )

    requests = _FakeTelegramClient.instances[0].requests
    # 1. Reply to client (chat_id=123)
    # 2. Mirrored bot reply to admin (chat_id=999000111)
    # 3. Booking event alert to admin (chat_id=999000111)
    assert len(requests) == 3

    client_chat_ids = [payload["chat_id"] for _, payload in requests]
    assert client_chat_ids == [123, 999000111, 999000111]
    assert any("2026-12-11 10:00" in payload["text"] for _, payload in requests[1:])
import asyncio
from collections import deque
from datetime import date, datetime, timedelta
import re

from config import settings

GEMINI_MODEL = settings.gemini_model
GEMINI_FALLBACK_MODEL = settings.gemini_fallback_model

UPDATE_ID_CACHE_SIZE = 10_000 # Max recent Telegram update_ids kept in memory to skip duplicate webhooks
ADMIN_FORWARD_CACHE_SIZE = 10_000 # Max recent admin-forwarded message mappings kept in memory for replies
MESSAGE_DEBOUNCE_SECONDS = 3.5 # When a client sends multiple short messages in a row
CHAT_HISTORY_LIMIT = 12
CHAT_SESSION_GAP = timedelta(hours=12)

WELCOME_MESSAGES = {
    "it": (
        "Ciao e benvenuta nel mio studio privato a Roma 70 (Via Adolfo Consolini, 48)! "
        "Ricevo dal lunedì alla domenica dalle 09:00 alle 19:00.\n"
        "Prezzi: ricostruzione unghie €45, manicure gel €35, manicure semplice senza smalto €20.\n"
        "Che trattamento, giorno e orario preferisci, e come ti chiami?"
    ),
    "ru": (
        "Привет и добро пожаловать в мою частную студию в районе Roma 70 (Via Adolfo Consolini, 48)! "
        "Работаю пн–вс с 09:00 до 19:00.\n"
        "Прайс: наращивание ногтей €45, гель-лак €35, маникюр без покрытия €20.\n"
        "Какая услуга, день и время вам подходят, и как вас зовут?"
    ),
    "en": (
        "Welcome to my private home studio in Roma 70 (Via Adolfo Consolini, 48)! "
        "I'm open Monday–Sunday from 09:00 to 19:00.\n"
        "Prices: nail extensions €45, gel manicure €35, manicure without polish €20.\n"
        "Which service, day, and time would you like, and what is your first name?"
    ),
}

GEMINI_MAX_ATTEMPTS = 3
GEMINI_RETRY_BASE_SECONDS = 0.5
MAX_FUNCTION_CALL_ROUNDS = 5

# Regex matching English and Italian booking-confirmation words so the response guard
# can detect when Gemini claims an appointment is booked/confirmed without a real
# verified booking result from the backend tool.
UNVERIFIED_BOOKING_CONFIRMATION = re.compile(
    r"\b(?:booked|reserved|scheduled|confirmed|"
    r"prenotat[oaie]?|confermat[oaie]?|fissat[oaie]?)\b",
    re.IGNORECASE,
)

def _get_welcome_message(language_code: str | None) -> str:
    lang = (language_code or "").lower()
    if lang.startswith("ru"):
        return WELCOME_MESSAGES["ru"]
    if lang.startswith("it"):
        return WELCOME_MESSAGES["it"]
    return WELCOME_MESSAGES["en"]

active_chats = {} # Maps Telegram chat_id -> active chat session in RAM (resets on restart)
active_chat_dates: dict[int, date] = {} # Maps Telegram chat_id -> last Rome calendar date tracked for that chat
active_chat_last_activity: dict[int, datetime] = {} # last message timestamp
processed_update_ids: set[int] = set() # Fast O(1) lookup set of recent Telegram webhook update_ids to skip retries
processed_update_order: deque[int] = deque() # FIFO double-ended queue to evict oldest update_ids past cache limit
admin_message_clients: dict[int, int] = {} # Maps admin chat message_id -> client chat_id so admin replies route back
admin_message_order: deque[int] = deque() # FIFO double-ended queue to evict oldest admin reply mappings past limit
pending_messages: dict[int, list[str]] = {}
pending_message_generations: dict[int, int] = {}
debounce_tasks: dict[int, asyncio.Task] = {}
debounce_locks: dict[int, asyncio.Lock] = {} # buffers rapid messages briefly before calling Gemini once
turn_locks: dict[str, asyncio.Lock] = {} # Serializes turns per Telegram user within this process.
latest_turn_generations: dict[str, int] = {} # Invalidates replies when newer user input arrives.

CHECK_AVAILABILITY_TOOL = "check_nail_appointment_availability"
BOOK_APPOINTMENT_TOOL = "book_nail_appointment"
FIND_UPCOMING_APPOINTMENTS_TOOL = "find_upcoming_appointments"
RESCHEDULE_BOOKING_TOOL = "reschedule_booking"
CANCEL_BOOKING_TOOL = "cancel_booking"


def _message_language(text: str) -> str:
    if re.search(r"[\u0400-\u04ff]", text):
        return "ru"
    if re.search(
        r"\b(indirizzo|dove|siete|posizione|indicazioni|arrivare|"
        r"vorrei|prenotare|appuntamento)\b",
        text,
        re.IGNORECASE,
    ):
        return "it"
    return "en"


def _first_name(value: str | None) -> str:
    """Keep only the first whitespace-separated name component."""
    return value.strip().split(maxsplit=1)[0] if value and value.strip() else ""


def _localized_error_message(language: str) -> str:
    """Return a friendly fallback message with current prices in the user's language."""
    if language == "it":
        return (
            "Scusami, in questo momento sono un po' occupata e non riesco a risponderti subito. "
                "Intanto ti lascio i prezzi: ricostruzione unghie - 45 €, manicure con gel - 35 € e manicure senza smalto - 20 €. "
                "Scrivimi pure il giorno e l'orario che preferisci oppure riprova tra un attimo!"
        )
    if language == "ru":
        return (
            "Извините, сейчас немного занята и не успела ответить сразу. "
                "Пока напишу цены: наращивание ногтей — 45 €, маникюр с гель-лаком — 35 €, маникюр без покрытия — 20 €. "
                "Напишите, пожалуйста, удобные день и время или повторите сообщение через минутку!"
        )
    return (
        "Sorry, I'm a little tied up right now and couldn't reply right away. "
            "In the meantime, here are my prices: nail extensions - €45, gel manicure - €35, and manicure without polish - €20. "
            "Feel free to share your preferred day and time or try again in just a moment!"
    )

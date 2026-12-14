import logging
import re
import httpx
from config import settings
from .state import (
    ADMIN_FORWARD_CACHE_SIZE, admin_message_clients, admin_message_order,
    _first_name,
)

logger = logging.getLogger(__name__)

def clean_telegram_text(text: str) -> str:
  # Remove Markdown bold markers (**) that show as literal asterisks in plain text
  cleaned = text.replace("**", "")
  # Remove standalone single '*' used for italics
  cleaned = re.sub(r"(?<!\*)\*(?!\*)", "", cleaned)
  # Convert [Google Maps](https://...) -> Google Maps: https://...
  cleaned = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1: \2", cleaned)
  return cleaned.strip()


async def _send_telegram_message(
    client: httpx.AsyncClient,
    bot_token: str,
    chat_id: int,
    text: str,
) -> dict:
    # Clean/format the outgoing text before sending it to Telegram.
    cleaned_text = clean_telegram_text(text)
    # POST the message payload asynchronously via the shared HTTP client.
    response = await client.post(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        json={"chat_id": chat_id, "text": cleaned_text},
    )
    # Raise an HTTP error if Telegram returned a 4xx/5xx status code.
    response.raise_for_status()
    # Parse JSON and verify Telegram explicitly accepted the message (`ok` not False).
    result = response.json()
    # Raise if the JSON payload isn't a dict or Telegram indicates failure ("ok": false)
    if not isinstance(result, dict) or result.get("ok") is False:
        raise RuntimeError("Telegram sendMessage request was not accepted.")
    return result


def _is_admin_chat(chat_id: int) -> bool:
    # Takes a Telegram chat_id (int) and returns True if it belongs to the admin chat, or False otherwise.
    return (
        settings.admin_telegram_chat_id is not None
        and chat_id == settings.admin_telegram_chat_id
    )


def _is_authorized_admin_message(message: dict) -> bool:
    # Fail closed if no admin ID is configured.
    admin_id = settings.admin_telegram_chat_id
    if admin_id is None:
        return False
    # Safely read both the conversation ID and the actual sender's user ID.
    chat_id = message.get("chat", {}).get("id")
    sender_id = message.get("from", {}).get("id")
    # Require both chat and sender to match so another user cannot spoof admin context.
    return chat_id == admin_id and sender_id == admin_id


def _store_admin_message_mapping(admin_message_id: int, client_chat_id: int) -> None:
    # Keep the first recorded mapping if this admin message ID is already stored.
    if admin_message_id in admin_message_clients:
        return
    # Saves the lookup from the admin-chat message ID to the client's chat ID in O(1).
    admin_message_clients[admin_message_id] = client_chat_id
    # Records arrival order in a deque so we know which mapping is oldest
    admin_message_order.append(admin_message_id)
    # Evict the oldest entry (FIFO) to cap memory at ADMIN_FORWARD_CACHE_SIZE.
    if len(admin_message_order) > ADMIN_FORWARD_CACHE_SIZE:
        expired_message_id = admin_message_order.popleft()
        admin_message_clients.pop(expired_message_id, None)


# forwards what the client writes to admin chat
async def _forward_client_message(
    client: httpx.AsyncClient,
    bot_token: str,
    message: dict,
) -> None:
    # Exit early if forwarding is disabled or no admin chat is configured.
    admin_chat_id = settings.admin_telegram_chat_id
    if (
        not settings.forward_client_messages_to_admin
        or admin_chat_id is None
    ):
        return

    # Build a readable sender label and optional @username line.
    sender = message.get("from", {})
    first_name = _first_name(sender.get("first_name"))
    username = sender.get("username")
    sender_name = first_name or (f"@{username}" if username else "Client")
    username_line = f"\nUsername: @{username}" if username else ""

    # Extract text or caption, with a fallback label for uncaptioned media.
    message_text = message.get("text") or message.get("caption") or "[non-text message]"
    summary = (
        "Message from client\n"
        f"Name: {sender_name}{username_line}\n"
        f"{message_text}"
    )

    # Send summary to the admin chat and map the returned message ID to the client.
    result = await _send_telegram_message(
        client,
        bot_token,
        admin_chat_id,
        summary,
    )
    admin_message_id = result.get("result", {}).get("message_id")
    if isinstance(admin_message_id, int):
        _store_admin_message_mapping(admin_message_id, message["chat"]["id"])
    else:
        logger.warning("Telegram forward response had no admin message_id.")


# Sends the bot's reply to admin chat right after it's sent to the client
async def _forward_bot_reply(
    client: httpx.AsyncClient,
    bot_token: str,
    client_chat_id: int,
    client_name: str,
    reply_text: str,
) -> None:
    admin_chat_id = settings.admin_telegram_chat_id
    if not settings.forward_client_messages_to_admin or admin_chat_id is None:
        return

    summary = (
        f"Bot reply to {client_name}:\n\n"
        f"{reply_text}"
    )
    await _send_telegram_message(client, bot_token, admin_chat_id, summary)


# Sends a clear summary to admin chat right after a booking or time change
async def _notify_admin_booking_event(
    client: httpx.AsyncClient,
    bot_token: str,
    client_chat_id: int,
    client_name: str,
    booking_result: str,
) -> None:
    admin_chat_id = settings.admin_telegram_chat_id
    if not settings.forward_client_messages_to_admin or admin_chat_id is None:
        return

    alert = (
        f"Booking update — {client_name} \n"
        f"{booking_result}"
    )
    await _send_telegram_message(client, bot_token, admin_chat_id, alert)


async def _handle_admin_message(
    client: httpx.AsyncClient,
    bot_token: str,
    message: dict, # incoming message sent by the admin
) -> None:
    # Find the message ID the admin replied to and look up the originating client.
    reply_to_message = message.get("reply_to_message") or {}
    forwarded_message_id = reply_to_message.get("message_id")
    client_chat_id = (
        admin_message_clients.get(forwarded_message_id)
        if isinstance(forwarded_message_id, int)
        else None
    )
    if client_chat_id is None:
        # Either the admin didn't reply to a forwarded message or the cache entry expired.
        confirmation = (
            "I couldn't find the client for that forwarded message. "
            "Please reply directly to a recent forwarded client message."
        )
    else:
        reply_text = message.get("text") or message.get("caption")
        if not reply_text:
            confirmation = "Please reply with text so I can deliver it to the client."
        else:
            # Deliver the admin's reply to the client chat and confirm back to admin.
            await _send_telegram_message(
                client,
                bot_token,
                client_chat_id,
                reply_text,
            )
            confirmation = "Your reply was delivered to the client."

    await _send_telegram_message(
        client,
        bot_token,
        settings.admin_telegram_chat_id,
        confirmation,
    )


async def _send_location_if_configured(
    client: httpx.AsyncClient,
    bot_token: str,
    chat_id: int,
) -> None:
    # Skip sending a map pin if either coordinate is missing (check `is None` so 0.0 stays valid).
    if settings.salon_latitude is None or settings.salon_longitude is None:
        logger.warning("Studio coordinates are not configured; sending map link only.")
        return

    # POST latitude and longitude to Telegram's sendLocation endpoint.
    response = await client.post(
        f"https://api.telegram.org/bot{bot_token}/sendLocation",
        json={
            "chat_id": chat_id,
            "latitude": settings.salon_latitude,
            "longitude": settings.salon_longitude,
        },
    )
    # Raise an HTTP error if Telegram rejects the request.
    response.raise_for_status()

# incoming Telegram webhook/updates, turn orchestration, and admin reply/notification triggers
import asyncio # lets you run non-blocking background tasks
import logging
from datetime import datetime # gives date and time objects

import httpx # an async HTTP client
from fastapi import APIRouter, Request
from google.genai.errors import APIError
from sqlalchemy.ext.asyncio import AsyncSession

import crud
from config import settings
from database import AsyncSessionLocal, DbSession
from .gemini_agent import (
    _create_chat_session, _chat_history_contents,
    _build_system_instruction, _send_gemini_message,
    _should_fallback_gemini_model, _handle_function_calls, _final_reply_text,
)
# relative import inside the current package
from .sender import (
    _send_telegram_message, _is_admin_chat, _is_authorized_admin_message,
    _forward_client_message, _handle_admin_message,
    _send_location_if_configured, _forward_bot_reply, _notify_admin_booking_event,
)
from .state import (
    UPDATE_ID_CACHE_SIZE, CHAT_HISTORY_LIMIT, CHAT_SESSION_GAP,
    MESSAGE_DEBOUNCE_SECONDS,
    active_chats, active_chat_dates, active_chat_last_activity,
    processed_update_ids, processed_update_order, pending_messages,
    pending_message_generations,
    debounce_tasks, debounce_locks, turn_locks, latest_turn_generations,
    _get_welcome_message,
    _message_language, _localized_error_message, GEMINI_MODEL, GEMINI_FALLBACK_MODEL, _first_name,
)
from .tools import (
    ROME,
    _is_location_request, _localized_location_message,
)
from models import ProcessedTelegramUpdate
from sqlalchemy.dialects.postgresql import insert


# creates a mini-router for Telegram endpoints that gets attached to our main FastAPI app
router = APIRouter()
# system for recording runtime events, warnings, and errors
# integrates cleanly with Cloud Run logs
logger = logging.getLogger(__name__)


async def _mark_update_processed(db: AsyncSession, update_id: int) -> bool:
    if not hasattr(db, "execute"):
        return True
    stmt = (
        insert(ProcessedTelegramUpdate)
        .values(update_id=update_id)
        .on_conflict_do_nothing(index_elements=[ProcessedTelegramUpdate.update_id])
        .returning(ProcessedTelegramUpdate.update_id)
    )
    result = await db.execute(stmt)
    await db.commit()
    return result.scalar_one_or_none() is not None


async def _process_client_turn(
    chat_id: int,
    telegram_user_id: str,
    user_text: str,
    turn_generation: int | None = None,
) -> None:
    """Process one incoming client message, run Gemini/tools, and send the reply."""
    generation_key = telegram_user_id or str(chat_id)

    def is_current_turn() -> bool:
        return (
            turn_generation is None
            or latest_turn_generations.get(generation_key, turn_generation)
            == turn_generation
        )

    # Detect language before the try block so error fallbacks match the user's language.
    language = _message_language(user_text)
    bot_token = settings.telegram_bot_token.get_secret_value()
    reply_text: str

    # Open an async DB session & capture current Rome time
    # Load client profile, recent chat history, and available services
    try:
        async with AsyncSessionLocal() as db:
            current_local_time = datetime.now(ROME)
            current_local_date = current_local_time.date()
            profile = await crud.get_user_by_telegram_id(
                db=db,
                telegram_user_id=telegram_user_id,
            )
            history = await crud.get_recent_chat_messages(
                db=db,
                telegram_user_id=telegram_user_id,
                now=current_local_time,
                limit=CHAT_HISTORY_LIMIT,
                session_gap=CHAT_SESSION_GAP,
            )
            services_list, _ = await crud.get_services(db=db)
            services_text = "\n".join(
                f"- {service.name}: service_id = {service.id} "
                f"({service.duration} min, €{service.price})"
                for service in services_list
            )
            system_instruction = _build_system_instruction(
                current_local_time=current_local_time,
                services_text=services_text,
                profile=profile,
            )
            history_contents = _chat_history_contents(history)
            chat_session = _create_chat_session(
                model_name=GEMINI_MODEL,
                history=history_contents,
                system_instruction=system_instruction,
            )
            active_chats[chat_id] = chat_session
            active_chat_dates[chat_id] = current_local_date

            # Persist the user's message before sending to Gemini
            await crud.save_chat_message(
                db=db,
                telegram_user_id=telegram_user_id,
                role="user",
                content=user_text,
            )
            # Send message to Gemini and execute any requested function calls
            try:
                response = await _send_gemini_message(chat_session, user_text)
            except APIError as exc:
                if not _should_fallback_gemini_model(exc):
                    raise
                logger.warning(
                    "Primary Gemini model %s failed with %s; retrying with fallback model %s.",
                    GEMINI_MODEL,
                    exc.code,
                    GEMINI_FALLBACK_MODEL,
                )
                chat_session = _create_chat_session(
                    model_name=GEMINI_FALLBACK_MODEL,
                    history=history_contents,
                    system_instruction=system_instruction,
                )
                active_chats[chat_id] = chat_session
                response = await _send_gemini_message(chat_session, user_text)
            if not is_current_turn():
                logger.info("Discarding stale Telegram turn before tool execution.")
                return
            response, booking_result, booking_succeeded = await _handle_function_calls(
                response=response,
                chat_session=chat_session,
                db=db,
                telegram_user_id=telegram_user_id,
                profile=profile,
            )
            if not is_current_turn():
                logger.info("Discarding stale Telegram turn after tool execution.")
                return
            # Build final reply text, save assistant message, and record activity time.
            reply_text = _final_reply_text(
                response=response,
                booking_result=booking_result,
                booking_succeeded=booking_succeeded,
            )
            # Resolve a readable client label from the loaded profile if available
            # reads an attribute from an object by name
            client_label = (
                    _first_name(getattr(profile, "first_name", None))
                    or _first_name(getattr(profile, "username", None))
                    or "Client"
            ) if "profile" in locals() and profile is not None else "Client"

            if not is_current_turn():
                logger.info("Discarding stale Telegram reply before delivery.")
                return

            # Deliver the final text response to Telegram via an async HTTP client
            try:
                async with httpx.AsyncClient() as client:
                    await _send_telegram_message(client, bot_token, chat_id, reply_text)

                    # single clean summary
                    await _forward_bot_reply(
                        client=client,
                        bot_token=bot_token,
                        client_chat_id=chat_id,
                        client_name=client_label,
                        reply_text=reply_text,
                    )

                    if booking_succeeded and booking_result:
                        await _notify_admin_booking_event(
                            client=client,
                            bot_token=bot_token,
                            client_chat_id=chat_id,
                            client_name=client_label,
                            booking_result=booking_result,
                        )
            except httpx.HTTPError:
                logger.exception("Failed to deliver Telegram reply or admin notification")

            if not is_current_turn():
                logger.info("Skipping chat-history save for a stale Telegram reply.")
                return
            await crud.save_chat_message(
                    db=db,
                    telegram_user_id=telegram_user_id,
                    role="model",
                    content=reply_text,
                )
            active_chat_last_activity[chat_id] = datetime.now(ROME)
    except Exception:
        # Log unexpected failures and fall back to a localized user-facing message
        logger.exception("Telegram conversation turn failed")
        if not is_current_turn():
            logger.info("Discarding stale Telegram error fallback.")
            return
        reply_text = _localized_error_message(language)

    # Deliver the final text response to Telegram via an async HTTP client
        try:
            async with httpx.AsyncClient() as client:
                await _send_telegram_message(client, bot_token, chat_id, reply_text)
        except httpx.HTTPError:
            logger.exception("Failed to deliver Telegram reply")


async def _flush_message_batch(chat_id: int, telegram_user_id: str) -> None:
    """Wait for the debounce window, collect buffered messages, and run one client turn."""
    try:
        # Pause briefly so rapid consecutive messages from the same chat can group together
        await asyncio.sleep(MESSAGE_DEBOUNCE_SECONDS)
        # Lock the buffer state for this chat so timer checks and popping are atomic
        buffer_lock = debounce_locks[chat_id]
        async with buffer_lock:
            current_task = asyncio.current_task()
            # If a newer debounce task superseded this one, exit without flushing
            if debounce_tasks.get(chat_id) is not current_task:
                return
            messages = pending_messages.pop(chat_id, [])
            batch_generation = pending_message_generations.pop(chat_id, 0)
            debounce_tasks.pop(chat_id, None)
            generation_key = telegram_user_id or str(chat_id)
        if not messages:
            return

        # Locks are process-local; generation checks also drop stale replies when
        # another update arrives during an in-flight model call on this instance.
        turn_lock = turn_locks.setdefault(generation_key, asyncio.Lock())
        async with turn_lock:
            await _process_client_turn(
                chat_id=chat_id,
                telegram_user_id=telegram_user_id,
                user_text="\n".join(messages),
                turn_generation=batch_generation,
            )
    except asyncio.CancelledError:
        # Never swallow task cancellation signals
        raise
    except Exception:
        logger.exception("Failed to flush Telegram message batch")


async def _enqueue_message(
    chat_id: int,
    telegram_user_id: str,
    text: str,
    turn_generation: int | None = None,
) -> None:
    """Append a message to the chat's debounce buffer and reset its flush timer."""
    # Use a per-chat lock so buffer mutations and timer replacements stay atomic.
    buffer_lock = debounce_locks.setdefault(chat_id, asyncio.Lock())
    async with buffer_lock:
        generation_key = telegram_user_id or str(chat_id)
        if turn_generation is None:
            latest_turn_generations[generation_key] = (
                latest_turn_generations.get(generation_key, 0) + 1
            )
        else:
            latest_turn_generations[generation_key] = turn_generation
        pending_message_generations[chat_id] = latest_turn_generations[generation_key]
        # Queue the incoming message text for the current batch
        pending_messages.setdefault(chat_id, []).append(text)
        # Cancel any still-running timer so the debounce window resets on the latest message.
        previous_task = debounce_tasks.get(chat_id)
        if previous_task is not None and not previous_task.done():
            previous_task.cancel()
        # Schedule a fresh debounce timer task for this chat
        debounce_tasks[chat_id] = asyncio.create_task(
            _flush_message_batch(chat_id, telegram_user_id)
        )


@router.post("/webhook")
async def telegram_webhook(request: Request, db: DbSession):
    """
        Receives incoming updates from Telegram via webhook,
        processes the text with genai, and replies back asynchronously.
    """
    data = await request.json()
    update_id = data.get("update_id")
    print(f"WEBHOOK update_id={update_id}", flush=True)

    # for debug
    logger.info("Telegram webhook received update_id=%s", update_id)
    if isinstance(update_id, int) and not await _mark_update_processed(db, update_id):
        return {"ok": True, "duplicate": True}

    message = data.get("message")
    if not message:
        return {"ok": True}

    chat_id = message["chat"]["id"]
    sender_id = message.get("from", {}).get("id")

    if _is_admin_chat(chat_id):
        if not _is_authorized_admin_message(message):
            logger.warning("Ignoring Telegram message from unauthorized admin-chat sender.")
            return {"ok": True}
        bot_token = settings.telegram_bot_token.get_secret_value()
        try:
            async with httpx.AsyncClient() as client:
                await _handle_admin_message(client, bot_token, message)
        except Exception:
            logger.exception("Failed to process admin Telegram reply")
            try:
                async with httpx.AsyncClient() as client:
                    await _send_telegram_message(
                        client,
                        bot_token,
                        settings.admin_telegram_chat_id,
                        "I couldn't deliver that reply. Please try again.",
                    )
            except httpx.HTTPError:
                logger.exception("Failed to send admin delivery-error confirmation")
        return {"ok": True}

    if (
        settings.admin_telegram_chat_id is not None
        and sender_id == settings.admin_telegram_chat_id
    ):
        logger.warning("Ignoring admin sender message outside the configured admin chat.")
        return {"ok": True}

    # Invalidate any in-flight response as soon as any client update arrives,
    # including /start, location questions, and messages that are not enqueued.
    generation_key = str(sender_id or chat_id)
    latest_turn_generations[generation_key] = (
        latest_turn_generations.get(generation_key, 0) + 1
    )
    turn_generation = latest_turn_generations[generation_key]

    user_text = message.get("text") or message.get("caption") or ""

    language = _message_language(user_text)
    bot_token = settings.telegram_bot_token.get_secret_value()
    if settings.forward_client_messages_to_admin and settings.admin_telegram_chat_id is not None:
        try:
            async with httpx.AsyncClient() as client:
                await _forward_client_message(client, bot_token, message)
        except Exception:
            logger.exception("Failed to forward client message to admin")

    if not user_text:
        return {"ok": True}

    # Check for letters or digits to filter out standalone emojis
    if not any(ch.isalnum() for ch in user_text):
        return {"ok": True}

    # welcome text when new user /start the bot
    if user_text == "/start" or user_text.startswith("/start "):
        from_user = message.get("from") or {}
        welcome_text = _get_welcome_message(from_user.get("language_code"))
        async with httpx.AsyncClient() as client:
            await _send_telegram_message(
                client,
                bot_token,
                chat_id,
                text=welcome_text,
            )

        return {"ok": True}

    if _is_location_request(user_text):
        try:
            async with httpx.AsyncClient() as client:
                await _send_telegram_message(
                    client,
                    bot_token,
                    chat_id,
                    _localized_location_message(language),
                )
                try:
                    await _send_location_if_configured(
                        client, bot_token, chat_id
                    )
                except httpx.HTTPError:
                    logger.exception("Failed to deliver Telegram map pin")
        except Exception:
            logger.exception("Failed to answer Telegram location request")
        return {"ok": True}

    # Background turns own their database session;
    # never retain the request-scoped FastAPI dependency after acknowledging the webhook.
    await _enqueue_message(
        chat_id=chat_id,
        telegram_user_id=str(sender_id or chat_id),
        text=user_text,
        turn_generation=turn_generation,
    )
    return {"ok": True, "queued": True}

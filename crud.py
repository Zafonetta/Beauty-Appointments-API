import uuid
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from sqlalchemy import delete as sql_delete  # alias
from sqlalchemy import func, select, and_, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
import models
import schemas
from config import Settings, settings
from security import hash_password


class AppointmentConflictError(Exception):
    """Raised when an appointment update would overlap another booking."""


class AppointmentOutsideWorkingHoursError(AppointmentConflictError):
    """Raised when an appointment starts outside the allowed local hours."""


ROME = ZoneInfo("Europe/Rome")


def _normalize_to_utc(dt: datetime) -> datetime:
    """Treat naive values as Rome-local; normalize every instant to aware UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ROME)
    return dt.astimezone(timezone.utc)


def _normalize_db_timestamp_to_utc(dt: datetime) -> datetime:
    """Treat naive DB timestamps as UTC (SQLite drops the timezone from UTC defaults)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_appointment_start_time_allowed(start_time: datetime) -> bool:
    """Whether an appointment starts between 09:00 and 19:00 Rome time."""
    local_start = (
        start_time.replace(tzinfo=ROME)
        if start_time.tzinfo is None
        else start_time.astimezone(ROME)
    )
    return time(9, 0) <= local_start.time().replace(tzinfo=None) <= time(19, 0)


_WEEKLY_BLOCKED_WINDOWS = {
    0: ((time(16, 0), time(17, 0)),),
    1: ((time(16, 0), time(19, 0)),),
    2: ((time(16, 0), time(17, 40)),),
    3: ((time(16, 0), time(19, 0)),),
    4: ((time(16, 0), time(17, 0)),),
}


def is_appointment_in_weekly_blocked_window(
    start_time: datetime,
    end_time: datetime,
    buffer_min: int = 0,
) -> bool:
    """Return whether an appointment overlaps a recurring Rome-local blocked window."""
    buffered_start = _normalize_to_utc(start_time) - timedelta(minutes=buffer_min)
    buffered_end = _normalize_to_utc(end_time) + timedelta(minutes=buffer_min)
    local_start = buffered_start.astimezone(ROME)
    local_end = buffered_end.astimezone(ROME)

    # Include adjacent local dates in case a buffered appointment crosses midnight.
    day = local_start.date() - timedelta(days=1)
    last_day = local_end.date() + timedelta(days=1)
    while day <= last_day:
        for blocked_start, blocked_end in _WEEKLY_BLOCKED_WINDOWS.get(day.weekday(), ()):
            blocked_start_dt = datetime.combine(day, blocked_start, tzinfo=ROME)
            blocked_end_dt = datetime.combine(day, blocked_end, tzinfo=ROME)
            if buffered_start < _normalize_to_utc(blocked_end_dt) and (
                buffered_end > _normalize_to_utc(blocked_start_dt)
            ):
                return True
        day += timedelta(days=1)
    return False


# Helper: Fetch user by case-insensitive username
async def get_user_by_username(db: AsyncSession, username: str) -> models.User | None:
    """Fetch user by username asynchronously (case-insensitive)."""
    result = await db.execute(
        select(models.User)
        .where(func.lower(models.User.username) == username.lower())
    )
    return result.scalars().first()


async def get_admin_by_email(db: AsyncSession, email: str) -> models.Admin | None:
    """Fetch admin by email asynchronously (case-insensitive)."""
    result = await db.execute(
        select(models.Admin)
        .where(func.lower(models.Admin.email) == email.lower())
    )
    return result.scalars().first()


# Helper: Fetch user by case-insensitive email
async def get_user_by_email(db: AsyncSession, email: str) -> models.User | None:
    """Fetch user by email, useful for login and registration checks)."""
    result = await db.execute(
        select(models.User)
        .where(func.lower(models.User.email) == email.lower())
    )
    return result.scalars().first()


# Helper: Fetch user by case-insensitive phone number
async def get_user_by_phone(db: AsyncSession, phone: str) -> models.User | None:
    """Fetch user by phone, useful for login and registration checks."""
    result = await db.execute(
        select(models.User)
        .where(models.User.phone == phone)
    )
    return result.scalars().first()


# Helper: Fetch user by id
async def get_user_by_id(db: AsyncSession, user_id: int) -> models.User | None:
    """Fetch a single user by primary key ID."""
    result = await db.execute(
        select(models.User)
        .where(models.User.id == user_id)
    )
    return result.scalars().first()


async def get_user_by_telegram_id(
    db: AsyncSession,
    telegram_user_id: str,
) -> models.User | None:
    result = await db.execute(
        select(models.User).where(
            models.User.telegram_user_id == telegram_user_id
        )
    )
    return result.scalars().first()


async def link_telegram_user_to_client(
    db: AsyncSession,
    user_id: int,
    telegram_user_id: str,
) -> bool:
    user = await db.get(models.User, user_id)
    if user is None:
        return False
    existing_user = await get_user_by_telegram_id(db, telegram_user_id)
    if existing_user is not None and existing_user.id != user_id:
        return False
    user.telegram_user_id = telegram_user_id
    await db.commit()
    return True


async def get_upcoming_appointments_for_telegram_user(
    db: AsyncSession,
    telegram_user_id: str,
    now: datetime,
) -> tuple[models.User | None, list[models.Appointment]]:
    now_utc = _normalize_to_utc(now)
    user = await get_user_by_telegram_id(db, telegram_user_id)
    if user is None:
        return None, []
    result = await db.execute(
        select(models.Appointment)
        .where(
            models.Appointment.user_id == user.id,
            models.Appointment.start_time >= now_utc,
        )
        .options(selectinload(models.Appointment.service))
        .order_by(models.Appointment.start_time)
    )
    return user, list(result.scalars().all())


async def save_chat_message(
    db: AsyncSession,
    telegram_user_id: str,
    role: str,
    content: str,
) -> models.ChatMessage:
    message = models.ChatMessage(
        telegram_user_id=telegram_user_id,
        role=role,
        content=content,
    )
    db.add(message)
    await db.commit()
    await db.refresh(message)
    return message


async def get_recent_chat_messages(
    db: AsyncSession,
    telegram_user_id: str,
    now: datetime,
    limit: int = 12,
    session_gap: timedelta = timedelta(hours=12), # defines the inactivity window between conversations
) -> list[models.ChatMessage]:
    """Fetch up to `limit` recent messages for a user if their latest activity is within `session_gap`."""
    now_utc = _normalize_to_utc(now)
    session_start = now_utc - session_gap
    # Find the most recent message timestamp for this user to check if an active session exists.
    latest_message_at = await db.scalar(
        select(func.max(models.ChatMessage.created_at)).where(
            models.ChatMessage.telegram_user_id == telegram_user_id
        )
    )
    # Start fresh with an empty history if there are no prior messages or the gap is too long.
    if (
        latest_message_at is None
        or _normalize_db_timestamp_to_utc(latest_message_at) < session_start
    ):
        return []

    # Query the newest `limit` messages within the active session window.
    result = await db.execute(
        select(models.ChatMessage)
        .where(
            models.ChatMessage.telegram_user_id == telegram_user_id,
            models.ChatMessage.created_at >= session_start,
        )
        .order_by(models.ChatMessage.created_at.desc())
        .limit(limit)
    )
    # Reverse from newest-first back to chronological (oldest-to-newest) order for chat context.
    return list(reversed(result.scalars().all()))


async def create_user(db: AsyncSession, user: schemas.UserCreate) -> models.User:
    """Hash the password and save a new user to the database."""
    # Hash the incoming raw password
    hashed_pwd = hash_password(user.password)

    # Extract input data (username, email, phone) excluding the plain-text password
    user_data = user.model_dump(exclude={"password"})
    user_data["email"] = user.email.lower()  # Normalize email in the dictionary

    # Instantiate the SQLAlchemy model
    new_user = models.User(
        **user_data,
        password_hash=hashed_pwd,
    )
    # Save to DB
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)
    return new_user


# Fetch a paginated list of all users
async def get_users(
        db: AsyncSession,
        skip: int = 0,
        limit: int = 10,
        q: str | None = None,
        is_active: bool | None = None,
) -> tuple[list[models.User], int]:
    # Base Select & Count Statements
    query = select(models.User) # query to fetch the actual user records
    count_query = select(func.count(models.User.id)).select_from(models.User) # to compute the total number of matching rows in a database

    # Build Dynamic Filters
    filters = []

    if q:
        search_pattern = f"%{q.strip()}%"
        filters.append(
            or_(
                models.User.username.ilike(search_pattern),
                models.User.email.ilike(search_pattern),
                models.User.phone.ilike(search_pattern),
            )
        )

    if is_active is not None:
        filters.append(models.User.is_active == is_active) # passing False filters for deactivated accounts

    # Apply Filters to Both Queries
    if filters:
        query = query.where(*filters)
        count_query = count_query.where(*filters)

    # Fetch Filtered Total Count
    total = await db.scalar(count_query) or 0

    # Paginated users query (using the filtered 'query' variable)
    query = query.order_by(models.User.id.desc()).offset(skip).limit(limit)
    result = await db.execute(query)
    users = list(result.scalars().all())

    return users, total


# Fetch paginated appointments for a specific user
async def get_user_appointments(
        db: AsyncSession,
        user_id: int,
        skip: int = 0,
        limit: int = 10) -> tuple[list[models.Appointment], int]| None:

    # Verify user existence
    user_exists = await db.scalar(
        select(models.User.id).where(models.User.id == user_id)
    )
    if not user_exists:
        return None  # Return None so the router can raise 404

    # Get total appointment count for this user
    total = (
            await db.scalar(
        select(func.count())
        .select_from(models.Appointment)
        .where(models.Appointment.user_id == user_id)) or 0
    )

  # Fetch paginated appointments and sort them here
    result = await db.execute(
        select(models.Appointment)
        .where(models.Appointment.user_id == user_id) # Find all appointments of this user
        .options(selectinload(models.Appointment.service)
        ) # Eagerly load service data
        .order_by(models.Appointment.start_time.desc())
        .offset(skip) # Hop over the appointment the frontend has already seen
        .limit(limit)
    )
    appointments = list(result.scalars().all())

    return appointments, total


# Fetches paginated appointments across all clients and guests
async def get_all_appointments_admin(
    db: AsyncSession,
    skip: int = 0,
    limit: int = 10,
    user_id: int | None = None,
    client_email: str | None = None, # Single parameter for guests AND users
) -> tuple[list[models.Appointment], int]:

    # Build filter conditions
    conditions = []
    # Default to False; joining the User table is only required
    # when filtering or searching by attributes stored on the User model (like email).
    needs_user_join = False

    if user_id is not None:
        conditions.append(models.Appointment.user_id == user_id)

    if client_email is not None:
        # Set to True because searching by email requires accessing
        # models.User.email, which lives in the separate User table.
        needs_user_join = True
        conditions.append(
            or_(
                models.User.email.ilike(f"%{client_email}%"),
                models.Appointment.guest_email.ilike(f"%{client_email}%"),
            )
        )
    # Build count query
    count_stmt = select(func.count()).select_from(models.Appointment)
    if needs_user_join:
        count_stmt = count_stmt.outerjoin(models.Appointment.client) # Use outerjoin so guests aren't excluded
    if conditions:
        count_stmt = count_stmt.where(*conditions)

    total = await db.scalar(count_stmt) or 0

    # Fetch paginated appointments sorted by newest start time
    stmt = (
        select(models.Appointment)
        .options(
            selectinload(models.Appointment.service),
            selectinload(models.Appointment.client),
        )
        .order_by(models.Appointment.start_time.desc())
        .offset(skip)
        .limit(limit)
    )

    if needs_user_join:
        stmt = stmt.outerjoin(models.Appointment.client)
    if conditions:
        stmt = stmt.where(*conditions)

    result = await db.execute(stmt)
    appointments = list(result.scalars().unique().all())

    return appointments, total


# Partially update a user record in the database
async def partial_user_update(
        db: AsyncSession,
        user: models.User,
        user_update: schemas.UserUpdate,
        ) -> models.User:
    """Applies passed updates, commits transaction, and returns updated instance."""
    # Use exclude_unset=True to avoid overwriting unsupplied fields with None
    update_data = user_update.model_dump(exclude_unset=True)

    for field, value in update_data.items():
        setattr(user, field, value)

    await db.commit()
    await db.refresh(user)
    return user


async def delete_profile(db: AsyncSession, user: models.User) -> None:
    """Delete an existing user profile."""
    await db.delete(user)
    await db.commit()


async def delete_existing_token(db: AsyncSession, user_id: int) -> None:
    """Delete an existing user token."""
    await db.execute(
        sql_delete(models.PasswordResetToken)
        .where(models.PasswordResetToken.user_id == user_id)
    )


async def create_reset_token(
    db: AsyncSession, user_id: int, token_hash: str, expires_at: datetime
) -> models.PasswordResetToken:
    """Create a new password reset token record."""
    reset_token = models.PasswordResetToken(
        user_id=user_id,
        token_hash=token_hash,
        expires_at=expires_at,
    )
    db.add(reset_token)
    await db.commit()
    await db.refresh(reset_token)
    return reset_token


async def get_reset_token(db: AsyncSession, token_hash: str) -> models.PasswordResetToken:
    """Fetch token record by hash without side effects."""
    result = await db.execute(
        select(models.PasswordResetToken)
        .where(models.PasswordResetToken.token_hash == token_hash)
    )
    return result.scalars().first()


async def delete_token(db: AsyncSession, reset_token: models.PasswordResetToken) -> None:
    """Delete a specific token instance."""
    await db.delete(reset_token)


async def get_services(
        db: AsyncSession,
        skip: int = 0,
        limit: int = 10
) -> tuple[list[models.Service], int]:
    """Fetch a paginated list of all services."""
    # Total services count
    total = (
            await db.scalar(select(func.count()).select_from(models.Service)) or 0
    )

    # Paginated services query
    result = await db.execute(
        select(models.Service)
        .order_by(models.Service.price.asc())
        .offset(skip)
        .limit(limit)
    )
    services = list(result.scalars().all())

    return services, total


# Get service by id
async def get_service_by_id(db: AsyncSession, service_id: int) -> models.Service | None:
    result = await db.execute(
        select(models.Service)
        .where(models.Service.id == service_id)
        .options(selectinload(models.Service.client))
    )
    return result.scalars().first()


# Partially update a user record in the database
async def partial_service_update(
        db: AsyncSession,
        service: models.Service,
        service_update: schemas.ServiceUpdate,
        ) -> models.Service:
    """Applies passed updates, commits transaction, and returns updated instance."""

    update_data = service_update.model_dump(exclude_unset=True)

    for field, value in update_data.items():
        setattr(service, field, value)

    await db.commit()
    await db.refresh(service, attribute_names=["admin"])
    return service


# Delete service
async def delete_service(db: AsyncSession, service: models.Service) -> None:
    """Delete an existing service instance."""
    await db.delete(service)
    await db.commit()


async def check_appointment_conflict(
        db: AsyncSession,
        start_time: datetime,
        end_time: datetime,
        buffer_min: int = settings.appointment_buffer_minutes,
        # # Optional ID of an appointment being rescheduled so it doesn't conflict with itself.
        exclude_appointment_id: int | None = None,
) -> bool:
    # Validate in Rome-local time, then compare/query the absolute UTC instants.
    if not is_appointment_start_time_allowed(start_time):
        return True

    start_utc = _normalize_to_utc(start_time)
    end_utc = _normalize_to_utc(end_time)
    if is_appointment_in_weekly_blocked_window(
        start_utc,
        end_utc,
        buffer_min=buffer_min,
    ):
        return True

    buffer = timedelta(minutes=buffer_min)
    conditions = [
        models.Appointment.start_time < end_utc + buffer,
        models.Appointment.end_time + buffer > start_utc,
    ]
    # When rescheduling an existing booking, ignore its own row in the database;
    # otherwise it could overlap its old time slot and falsely look like a conflict.
    if exclude_appointment_id is not None:
        conditions.append(models.Appointment.id != exclude_appointment_id)
    result = await db.execute(
        select(models.Appointment)
        .where(and_(*conditions))
    )
    existing_appointment = result.scalars().first()

    # True if a conflicting appointment was found, False if none was found.
    return existing_appointment is not None


async def get_or_create_guest_user(
    db: AsyncSession,
    client_name: str,
    client_phone: str,
    client_email: str | None = None
) -> models.User:
    """Check if a client with a given number/email exists and return it. If not, create it."""
    clean_phone = client_phone.strip()
    clean_email = client_email.strip() if client_email else None

    # Search by phone OR email to prevent duplicate key violations
    conditions = [models.User.phone == clean_phone]
    if clean_email:
        conditions.append(models.User.email == clean_email)

    result = await db.execute(
        select(models.User).where(or_(*conditions))
    )
    user = result.scalars().first()

    if user:
        # If phone exists, update their name if they changed it
        user.username = client_name
        await db.commit()
        await db.refresh(user)
        return user

    # Otherwise, create a new guest record
    new_user = models.User(
        username=client_name,  # Safe to duplicate now because unique=False
        phone=clean_phone,
        email=clean_email,
        password_hash="GUEST_NO_PASSWORD",
        is_active=True
    )
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)
    return new_user


async def create_appointment(
        db:AsyncSession,
        appointment: schemas.AppointmentCreate,
        end_time:datetime,
        user_id: int,) -> models.Appointment:

    start_utc = _normalize_to_utc(appointment.start_time)
    end_utc = _normalize_to_utc(end_time)
    # Pass only the database columns for the appointment
    new_appointment = models.Appointment(
        service_id=appointment.service_id,
        start_time=start_utc,
        end_time=end_utc,
        user_id=user_id,
        guest_token=str(uuid.uuid4()),  # Automatically generates a unique token
    )

    db.add(new_appointment)
    await db.commit()
    await db.refresh(new_appointment)
    return new_appointment


async def get_appointment_by_token(
        db: AsyncSession,
        token: str,
)-> models.Appointment | None:
    result = await db.execute(
        select(models.Appointment)
        .where(models.Appointment.guest_token == token)
        .options(
            selectinload(models.Appointment.service),
            selectinload(models.Appointment.client),
        )
    )
    return result.scalar_one_or_none()


async def get_user_appointment_by_id(db: AsyncSession, appointment_id: int, user_id:int,) -> models.Appointment | None:
    result = await db.execute(
        select(models.Appointment)
        .where(
            models.Appointment.id == appointment_id,
            models.Appointment.user_id == user_id,)
    )
    return result.scalars().first()


# Delete an existing appointment instance
async def delete_appointment(db: AsyncSession, appointment:models.Appointment) -> None:
    await db.delete(appointment)
    await db.commit()


async def cancel_upcoming_appointment_for_telegram_user(
    db: AsyncSession,
    telegram_user_id: str,
    appointment_id: int,
    now: datetime,
) -> models.Appointment | None:
    """Delete an upcoming appointment only when it belongs to this Telegram user."""
    if not telegram_user_id.strip():
        return None
    user = await get_user_by_telegram_id(db, telegram_user_id)
    if user is None:
        return None

    result = await db.execute(
        select(models.Appointment)
        .where(
            models.Appointment.id == appointment_id,
            models.Appointment.user_id == user.id,
            models.Appointment.start_time >= _normalize_to_utc(now),
        )
        .options(selectinload(models.Appointment.service))
    )
    appointment = result.scalars().first()
    if appointment is None:
        return None

    await db.delete(appointment)
    await db.commit()
    return appointment


# Fetch an appointment only if it belongs to a service owned by admin_id
async def get_appointment_by_id(db: AsyncSession, appointment_id: int, admin_id:int) -> models.Appointment | None:
    result = await db.execute(
        select(models.Appointment)
        .join(models.Appointment.service)  #  Explicit relationship join
        .where(
            models.Appointment.id == appointment_id,
            models.Service.admin_id == admin_id,  # Scopes query to the current admin's studio
        )
    )
    return result.scalars().first()


# Appointment update by admin
async def update_appointment(
        db: AsyncSession,
        appointment: models.Appointment,
        appointment_update: schemas.AppointmentUpdate,
        ) -> models.Appointment | None:

    update_data = appointment_update.model_dump(
        exclude_unset=True,
        exclude_none=True,
    )

    target_start_time = _normalize_to_utc(
        update_data.get("start_time", appointment.start_time)
    )
    current_start_time = _normalize_to_utc(appointment.start_time)
    target_service_id = update_data.get("service_id", appointment.service_id)
    if target_start_time is None or target_service_id is None:
        raise ValueError("Appointment start time and service are required.")

    target_service = await db.get(models.Service, target_service_id)
    if not target_service:
        return None

    target_end_time = _normalize_to_utc(
        target_start_time + timedelta(minutes=target_service.duration)
    )
    schedule_changed = (
        target_start_time != current_start_time
        or target_service_id != appointment.service_id
    )
    if schedule_changed and not is_appointment_start_time_allowed(target_start_time):
        raise AppointmentOutsideWorkingHoursError(
            "Appointment start time must be between 09:00 and 19:00 Europe/Rome."
        )
    if schedule_changed and await check_appointment_conflict(
        db=db,
        start_time=target_start_time,
        end_time=target_end_time,
        exclude_appointment_id=appointment.id,
    ):
        raise AppointmentConflictError("Time slot already booked.")

    appointment.start_time = target_start_time
    appointment.service_id = target_service_id
    appointment.end_time = target_end_time

    await db.commit()
    await db.refresh(appointment, attribute_names=["service"])
    return appointment

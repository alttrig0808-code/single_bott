import datetime
import os
import sqlite3
import threading
import time

import telebot
from flask import Flask, jsonify
from telebot import types


TOKEN = os.getenv("TELEGRAM_TOKEN", "YOUR_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "123456789"))
DB_PATH = os.getenv("BOT_DB_PATH", "bot.db")
MASTER_CONTACT = os.getenv("MASTER_CONTACT", "Контакты мастера пока не указаны")

bot = telebot.TeleBot(TOKEN)
app = Flask(__name__)

db_lock = threading.Lock()
user_data = {}
admin_states = {}

SERVICES = {
    "cosmo": "Косметология",
    "nails": "Маникюр",
    "brows": "Брови",
    "makeup": "Макияж",
}

WORK_DURATIONS = [60, 90, 120]
BREAK_DURATIONS = [15, 30, 60]


def get_connection():
    return sqlite3.connect(DB_PATH, check_same_thread=False)


conn = get_connection()
cursor = conn.cursor()


def init_db():
    with db_lock:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                service TEXT,
                date TEXT,
                time TEXT,
                end_time TEXT,
                contact TEXT,
                reminder_sent INTEGER DEFAULT 0,
                status TEXT DEFAULT 'confirmed',
                created_at TEXT,
                client_name TEXT,
                client_username TEXT
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS reschedule_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_id INTEGER,
                user_id INTEGER,
                old_date TEXT,
                old_time TEXT,
                old_end_time TEXT,
                new_slot_id INTEGER,
                new_date TEXT,
                new_time TEXT,
                new_end_time TEXT,
                status TEXT DEFAULT 'pending',
                created_at TEXT
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS day_slots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT,
                start_time TEXT,
                end_time TEXT,
                is_break INTEGER DEFAULT 0,
                is_booked INTEGER DEFAULT 0,
                is_closed INTEGER DEFAULT 0,
                source_mode TEXT DEFAULT 'template'
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        conn.commit()

    ensure_column("bookings", "end_time", "TEXT")
    ensure_column("bookings", "reminder_sent", "INTEGER DEFAULT 0")
    ensure_column("bookings", "status", "TEXT DEFAULT 'confirmed'")
    ensure_column("bookings", "created_at", "TEXT")
    ensure_column("bookings", "client_name", "TEXT")
    ensure_column("bookings", "client_username", "TEXT")
    ensure_column("day_slots", "is_closed", "INTEGER DEFAULT 0")
    ensure_column("day_slots", "source_mode", "TEXT DEFAULT 'template'")


def ensure_column(table_name, column_name, definition):
    with db_lock:
        cursor.execute(f"PRAGMA table_info({table_name})")
        columns = [row[1] for row in cursor.fetchall()]
        if column_name not in columns:
            cursor.execute(
                f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}"
            )
            conn.commit()


def set_setting(key, value):
    with db_lock:
        cursor.execute(
            """
            INSERT INTO settings(key, value)
            VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value
            """,
            (key, str(value)),
        )
        conn.commit()


def get_setting(key, default=None):
    with db_lock:
        cursor.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = cursor.fetchone()
    return row[0] if row else default


def is_admin(user_id):
    return user_id == ADMIN_ID


def parse_time_to_minutes(value):
    try:
        hour, minute = value.strip().split(":")
        hour = int(hour)
        minute = int(minute)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None
        return hour * 60 + minute
    except (TypeError, ValueError):
        return None


def minutes_to_time(value):
    hours = value // 60
    minutes = value % 60
    return f"{hours:02d}:{minutes:02d}"


def normalize_date_text(text):
    try:
        value = datetime.datetime.strptime(text.strip(), "%Y-%m-%d").date()
        return value.isoformat()
    except ValueError:
        return None


def next_days_markup(prefix, days=7, include_back=False, back_cb="admin_menu"):
    markup = types.InlineKeyboardMarkup(row_width=2)
    today = datetime.date.today()
    buttons = []
    for offset in range(days):
        current = today + datetime.timedelta(days=offset)
        buttons.append(
            types.InlineKeyboardButton(
                current.strftime("%d.%m"),
                callback_data=f"{prefix}_{current.isoformat()}",
            )
        )
    markup.add(*buttons)
    if include_back:
        markup.add(types.InlineKeyboardButton("Назад", callback_data=back_cb))
    return markup


def get_main_menu(user_id):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
    markup.add("Выбрать услугу", "Мои записи")
    if is_admin(user_id):
        markup.add("Все записи", "Админка")
    return markup


def get_admin_menu():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("График", callback_data="admin_schedule"))
    markup.add(types.InlineKeyboardButton("Календарь записей", callback_data="admin_bookings_calendar"))
    markup.add(types.InlineKeyboardButton("Статистика", callback_data="admin_stats"))
    markup.add(types.InlineKeyboardButton("Закрыть дату", callback_data="admin_close_date"))
    return markup


def get_schedule_menu():
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton("Настроить шаблон", callback_data="schedule_template")
    )
    markup.add(
        types.InlineKeyboardButton("Создать день", callback_data="schedule_create_day")
    )
    markup.add(
        types.InlineKeyboardButton("Редактировать день", callback_data="schedule_edit_day")
    )
    markup.add(
        types.InlineKeyboardButton("Показать шаблон", callback_data="schedule_show_template")
    )
    markup.add(types.InlineKeyboardButton("Назад", callback_data="admin_menu"))
    return markup


def get_template_config():
    start = get_setting("template_start")
    end = get_setting("template_end")
    session_minutes = get_setting("template_session_minutes")
    if not (start and end and session_minutes):
        return None
    return {
        "start": start,
        "end": end,
        "session_minutes": int(session_minutes),
    }


def build_template_slots(start_time, end_time, session_minutes):
    start_minutes = parse_time_to_minutes(start_time)
    end_minutes = parse_time_to_minutes(end_time)
    if start_minutes is None or end_minutes is None:
        return None
    if end_minutes <= start_minutes or session_minutes <= 0:
        return None

    slots = []
    current = start_minutes
    while current + session_minutes <= end_minutes:
        slots.append(
            {
                "type": "work",
                "start": minutes_to_time(current),
                "end": minutes_to_time(current + session_minutes),
                "duration": session_minutes,
            }
        )
        current += session_minutes

    return {
        "slots": slots,
        "shift_start": start_time,
        "shift_end": end_time,
        "actual_end": minutes_to_time(current),
        "unused_minutes": end_minutes - current,
        "overflow_minutes": 0,
    }


def build_manual_timeline(shift_start, shift_end, blocks):
    start_minutes = parse_time_to_minutes(shift_start)
    end_minutes = parse_time_to_minutes(shift_end)
    if start_minutes is None or end_minutes is None or end_minutes <= start_minutes:
        return None

    current = start_minutes
    timeline = []
    for block in blocks:
        block_end = current + block["duration"]
        timeline.append(
            {
                "type": block["type"],
                "start": minutes_to_time(current),
                "end": minutes_to_time(block_end),
                "duration": block["duration"],
            }
        )
        current = block_end

    return {
        "slots": timeline,
        "shift_start": shift_start,
        "shift_end": shift_end,
        "actual_end": minutes_to_time(current),
        "unused_minutes": max(0, end_minutes - current),
        "overflow_minutes": max(0, current - end_minutes),
    }


def minutes_label(value):
    hours = value // 60
    minutes = value % 60
    parts = []
    if hours:
        parts.append(f"{hours} ч")
    if minutes:
        parts.append(f"{minutes} мин")
    return " ".join(parts) if parts else "0 мин"


def format_schedule_preview(schedule, title):
    lines = [title]
    lines.append(
        f"Смена: {schedule['shift_start']}–{schedule['shift_end']}, факт: до {schedule['actual_end']}"
    )
    if schedule["slots"]:
        for index, slot in enumerate(schedule["slots"], start=1):
            label = "Сеанс" if slot["type"] == "work" else "Перерыв"
            lines.append(
                f"{index}. {label}: {slot['start']}–{slot['end']} ({minutes_label(slot['duration'])})"
            )
    else:
        lines.append("Блоков пока нет")

    if schedule["unused_minutes"]:
        lines.append(
            f"Остаток рабочего времени: {minutes_label(schedule['unused_minutes'])}"
        )
    if schedule["overflow_minutes"]:
        lines.append(
            f"Выход за рамки смены: {minutes_label(schedule['overflow_minutes'])}"
        )
    if not schedule["unused_minutes"] and not schedule["overflow_minutes"]:
        lines.append("График полностью совпадает со сменой")
    return "\n".join(lines)


def has_bookings_on_date(date_value):
    with db_lock:
        cursor.execute("SELECT COUNT(*) FROM bookings WHERE date=?", (date_value,))
        count = cursor.fetchone()[0]
    return count > 0


def delete_day_slots(date_value):
    with db_lock:
        cursor.execute("DELETE FROM day_slots WHERE date=?", (date_value,))
        conn.commit()


def save_schedule_to_day(date_value, schedule, source_mode):
    if has_bookings_on_date(date_value):
        return False, "На этой дате уже есть записи. Используй режим редактирования дня."

    delete_day_slots(date_value)
    with db_lock:
        for slot in schedule["slots"]:
            cursor.execute(
                """
                INSERT INTO day_slots(date, start_time, end_time, is_break, is_booked, is_closed, source_mode)
                VALUES (?, ?, ?, ?, 0, 0, ?)
                """,
                (
                    date_value,
                    slot["start"],
                    slot["end"],
                    1 if slot["type"] == "break" else 0,
                    source_mode,
                ),
            )
        conn.commit()
    return True, "График сохранен"


def ensure_template_schedule_for_date(date_value):
    with db_lock:
        cursor.execute("SELECT COUNT(*) FROM day_slots WHERE date=?", (date_value,))
        slots_count = cursor.fetchone()[0]
    if slots_count:
        return

    template = get_template_config()
    if not template:
        return

    schedule = build_template_slots(
        template["start"], template["end"], template["session_minutes"]
    )
    if not schedule:
        return

    with db_lock:
        for slot in schedule["slots"]:
            cursor.execute(
                """
                INSERT INTO day_slots(date, start_time, end_time, is_break, is_booked, is_closed, source_mode)
                VALUES (?, ?, ?, 0, 0, 0, 'template')
                """,
                (date_value, slot["start"], slot["end"]),
            )
        conn.commit()


def get_day_slots(date_value):
    ensure_template_schedule_for_date(date_value)
    with db_lock:
        cursor.execute(
            """
            SELECT id, start_time, end_time, is_break, is_booked, is_closed, source_mode
            FROM day_slots
            WHERE date=?
            ORDER BY start_time
            """,
            (date_value,),
        )
        rows = cursor.fetchall()
    return rows


def get_available_slot_count(date_value):
    ensure_template_schedule_for_date(date_value)
    with db_lock:
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM day_slots
            WHERE date=? AND is_break=0 AND is_booked=0 AND is_closed=0
            """,
            (date_value,),
        )
        count = cursor.fetchone()[0]
    return count


def get_available_dates_map(year, month):
    result = {}
    template = get_template_config()
    for day in range(1, 32):
        try:
            current = datetime.date(year, month, day)
        except ValueError:
            continue
        if current < datetime.date.today():
            continue

        with db_lock:
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM day_slots
                WHERE date=? AND is_break=0 AND is_booked=0 AND is_closed=0
                """,
                (current.isoformat(),),
            )
            count = cursor.fetchone()[0]

        if count == 0 and template:
            generated = build_template_slots(
                template["start"], template["end"], template["session_minutes"]
            )
            count = len(generated["slots"]) if generated else 0

        if count:
            result[day] = count
    return result


def get_calendar(year, month):
    markup = types.InlineKeyboardMarkup(row_width=4)
    available_map = get_available_dates_map(year, month)
    buttons = []
    for day in range(1, 32):
        try:
            current = datetime.date(year, month, day)
        except ValueError:
            continue

        if current < datetime.date.today():
            buttons.append(
                types.InlineKeyboardButton(str(day), callback_data="noop")
            )
            continue

        count = available_map.get(day, 0)
        label = f"{day} ({count})" if count else str(day)
        callback = (
            f"date_{current.isoformat()}" if count else "no_slots_day"
        )
        buttons.append(types.InlineKeyboardButton(label, callback_data=callback))

    markup.add(*buttons)
    markup.row(
        types.InlineKeyboardButton("<", callback_data=f"prev_{year}_{month}"),
        types.InlineKeyboardButton(">", callback_data=f"next_{year}_{month}"),
    )
    markup.add(types.InlineKeyboardButton("Назад", callback_data="back_services"))
    return markup


def get_time_slots_markup(date_value):
    markup = types.InlineKeyboardMarkup()
    rows = get_day_slots(date_value)
    if not rows:
        markup.add(types.InlineKeyboardButton("Назад", callback_data="back_calendar"))
        return markup

    for slot_id, start, end, is_break, is_booked, is_closed, _ in rows:
        if is_break:
            continue
        label = f"{start}–{end}"
        if is_booked:
            label += " занято"
            callback = "busy"
        elif is_closed:
            label += " закрыто"
            callback = "busy"
        else:
            callback = f"slot_{slot_id}"
        markup.add(types.InlineKeyboardButton(label, callback_data=callback))

    markup.add(types.InlineKeyboardButton("Назад", callback_data="back_calendar"))
    return markup


def format_day_view(date_value):
    rows = get_day_slots(date_value)
    lines = [f"График на {date_value}"]
    if not rows:
        lines.append("День еще не создан")
        return "\n".join(lines)

    for index, row in enumerate(rows, start=1):
        slot_id, start, end, is_break, is_booked, is_closed, source_mode = row
        if is_break:
            state = "перерыв"
        elif is_booked:
            state = "занято"
        elif is_closed:
            state = "закрыто"
        else:
            state = "свободно"
        lines.append(f"{index}. {start}–{end} | {state} | {source_mode}")
    return "\n".join(lines)


def get_day_edit_markup(date_value):
    rows = get_day_slots(date_value)
    markup = types.InlineKeyboardMarkup()
    for slot_id, start, end, is_break, is_booked, is_closed, _ in rows:
        if is_break:
            continue
        state = "занято" if is_booked else "закрыто" if is_closed else "открыто"
        toggle_label = "Открыть" if is_closed else "Закрыть"
        if is_booked:
            markup.add(
                types.InlineKeyboardButton(
                    f"{start}–{end} ({state})", callback_data="locked_slot"
                )
            )
        else:
            markup.row(
                types.InlineKeyboardButton(
                    f"{start}–{end} ({state})", callback_data="noop"
                ),
                types.InlineKeyboardButton(
                    toggle_label, callback_data=f"edit_toggle_{slot_id}"
                ),
                types.InlineKeyboardButton(
                    "Удалить", callback_data=f"edit_delete_{slot_id}"
                ),
            )

    markup.add(types.InlineKeyboardButton("Добавить окно", callback_data="edit_add_slot"))
    markup.add(types.InlineKeyboardButton("Назад", callback_data="admin_schedule"))
    return markup


def get_admin_booking_decision_markup(booking_id):
    markup = types.InlineKeyboardMarkup()
    markup.row(
        types.InlineKeyboardButton(
            "Подтвердить", callback_data=f"admin_confirm_{booking_id}"
        ),
        types.InlineKeyboardButton(
            "Отклонить", callback_data=f"admin_decline_{booking_id}"
        ),
    )
    return markup


def get_admin_reschedule_decision_markup(request_id):
    markup = types.InlineKeyboardMarkup()
    markup.row(
        types.InlineKeyboardButton(
            "Подтвердить перенос", callback_data=f"reschedule_confirm_{request_id}"
        ),
        types.InlineKeyboardButton(
            "Отклонить перенос", callback_data=f"reschedule_decline_{request_id}"
        ),
    )
    return markup


def get_user_booking_markup(booking_id, status):
    markup = types.InlineKeyboardMarkup()
    if status == "confirmed":
        markup.add(
            types.InlineKeyboardButton(
                "Перенести запись", callback_data=f"reschedule_start_{booking_id}"
            )
        )
        markup.add(types.InlineKeyboardButton("Отменить", callback_data=f"cancel_{booking_id}"))
    elif status == "pending":
        markup.add(types.InlineKeyboardButton("Отменить заявку", callback_data=f"cancel_{booking_id}"))
    return markup


def get_reschedule_dates_markup(booking_id):
    return next_days_markup(
        f"reschedule_date_{booking_id}", include_back=True, back_cb="back_my_bookings"
    )


def get_reschedule_slots_markup(booking_id, date_value):
    markup = types.InlineKeyboardMarkup()
    rows = get_day_slots(date_value)
    for slot_id, start, end, is_break, is_booked, is_closed, _ in rows:
        if is_break or is_booked or is_closed:
            continue
        markup.add(
            types.InlineKeyboardButton(
                f"{start}–{end}", callback_data=f"reschedule_slot_{booking_id}_{slot_id}"
            )
        )
    markup.add(
        types.InlineKeyboardButton(
            "Назад к датам", callback_data=f"reschedule_start_{booking_id}"
        )
    )
    return markup


def get_admin_bookings_calendar(year, month):
    markup = types.InlineKeyboardMarkup(row_width=4)
    buttons = []
    for day in range(1, 32):
        try:
            current = datetime.date(year, month, day)
        except ValueError:
            continue
        current_iso = current.isoformat()
        with db_lock:
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM bookings
                WHERE date=? AND status != 'cancelled' AND status != 'declined'
                """,
                (current_iso,),
            )
            count = cursor.fetchone()[0]
        label = f"{day} ({count})" if count else str(day)
        callback = f"admin_bookings_date_{current_iso}" if count else "admin_no_bookings_day"
        buttons.append(types.InlineKeyboardButton(label, callback_data=callback))

    markup.add(*buttons)
    markup.row(
        types.InlineKeyboardButton("<", callback_data=f"admin_bookings_prev_{year}_{month}"),
        types.InlineKeyboardButton(">", callback_data=f"admin_bookings_next_{year}_{month}"),
    )
    markup.add(types.InlineKeyboardButton("Назад", callback_data="admin_menu"))
    return markup


def get_admin_day_bookings_markup(date_value):
    markup = types.InlineKeyboardMarkup()
    with db_lock:
        cursor.execute(
            """
            SELECT id, time, end_time, service, status
            FROM bookings
            WHERE date=? AND status != 'cancelled' AND status != 'declined'
            ORDER BY time
            """,
            (date_value,),
        )
        rows = cursor.fetchall()

    for booking_id, start, end, service, status in rows:
        markup.add(
            types.InlineKeyboardButton(
                f"{start}–{end} | {service} | {status_label(status)}",
                callback_data=f"admin_booking_view_{booking_id}",
            )
        )
    markup.add(types.InlineKeyboardButton("Назад к календарю", callback_data="admin_bookings_calendar"))
    return markup


def format_booking_details(booking_id):
    with db_lock:
        cursor.execute(
            """
            SELECT id, user_id, service, date, time, end_time, contact, status,
                   client_name, client_username, created_at
            FROM bookings
            WHERE id=?
            """,
            (booking_id,),
        )
        booking = cursor.fetchone()
    if not booking:
        return "Запись не найдена"

    username = f"@{booking[9]}" if booking[9] else "не указан"
    client_name = booking[8] or "не указано"
    return (
        f"Запись #{booking[0]}\n"
        f"Статус: {status_label(booking[7])}\n"
        f"Услуга: {booking[2]}\n"
        f"Дата и время: {booking[3]} {booking[4]}–{booking[5]}\n"
        f"Имя клиента: {client_name}\n"
        f"Username: {username}\n"
        f"Telegram ID: {booking[1]}\n"
        f"Контакт: {booking[6]}\n"
        f"Создана: {booking[10] or 'не указано'}"
    )


def status_label(status):
    labels = {
        "pending": "на рассмотрении",
        "confirmed": "подтверждена",
        "declined": "отклонена",
        "cancelled": "отменена",
    }
    return labels.get(status, status)


def notify_admin_new_booking(
    booking_id, user_id, client_name, client_username, service, date_value, start, end, contact
):
    username = f"@{client_username}" if client_username else "не указан"
    bot.send_message(
        ADMIN_ID,
        (
            "Новая заявка на запись\n"
            f"#{booking_id} | клиент: {client_name} | {username} | ID {user_id}\n"
            f"{service} | {date_value} | {start}–{end}\n"
            f"Контакт: {contact}"
        ),
        reply_markup=get_admin_booking_decision_markup(booking_id),
    )


def notify_admin_reschedule_request(request_id, booking_id, user_id, service, old_info, new_info):
    bot.send_message(
        ADMIN_ID,
        (
            "Заявка на перенос записи\n"
            f"Запись #{booking_id}, заявка #{request_id}, клиент: {user_id}\n"
            f"{service}\n"
            f"Было: {old_info}\n"
            f"Стало: {new_info}"
        ),
        reply_markup=get_admin_reschedule_decision_markup(request_id),
    )


def open_admin_menu(chat_id):
    bot.send_message(chat_id, "Админка", reply_markup=get_admin_menu())


def open_schedule_menu(chat_id):
    bot.send_message(chat_id, "Управление графиком", reply_markup=get_schedule_menu())


def show_template(chat_id):
    template = get_template_config()
    if not template:
        bot.send_message(chat_id, "Шаблон еще не настроен", reply_markup=get_schedule_menu())
        return

    schedule = build_template_slots(
        template["start"], template["end"], template["session_minutes"]
    )
    bot.send_message(
        chat_id,
        format_schedule_preview(schedule, "Текущий шаблон"),
        reply_markup=get_schedule_menu(),
    )


def clear_admin_state(user_id):
    if user_id in admin_states:
        del admin_states[user_id]


def get_template_duration_markup():
    markup = types.InlineKeyboardMarkup()
    for duration in WORK_DURATIONS:
        markup.add(
            types.InlineKeyboardButton(
                f"Сеанс {minutes_label(duration)}",
                callback_data=f"template_duration_{duration}",
            )
        )
    markup.add(types.InlineKeyboardButton("Назад", callback_data="admin_schedule"))
    return markup


def get_create_day_mode_markup(date_value):
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton(
            "Создать по шаблону", callback_data=f"create_template_{date_value}"
        )
    )
    markup.add(
        types.InlineKeyboardButton(
            "Собрать вручную", callback_data=f"create_manual_{date_value}"
        )
    )
    markup.add(types.InlineKeyboardButton("Назад", callback_data="admin_schedule"))
    return markup


def get_template_save_markup(date_value):
    markup = types.InlineKeyboardMarkup()
    markup.add(
        types.InlineKeyboardButton(
            "Сохранить день", callback_data=f"save_template_day_{date_value}"
        )
    )
    markup.add(types.InlineKeyboardButton("Назад", callback_data="admin_schedule"))
    return markup


def get_manual_builder_markup():
    markup = types.InlineKeyboardMarkup(row_width=2)
    for duration in WORK_DURATIONS:
        markup.add(
            types.InlineKeyboardButton(
                f"Сеанс {minutes_label(duration)}",
                callback_data=f"manual_work_{duration}",
            )
        )
    for duration in BREAK_DURATIONS:
        markup.add(
            types.InlineKeyboardButton(
                f"Перерыв {minutes_label(duration)}",
                callback_data=f"manual_break_{duration}",
            )
        )
    markup.row(
        types.InlineKeyboardButton("Отменить последний", callback_data="manual_undo"),
        types.InlineKeyboardButton("Удалить блок", callback_data="manual_remove_menu"),
    )
    markup.row(
        types.InlineKeyboardButton("Показать итог", callback_data="manual_preview"),
        types.InlineKeyboardButton("Создать график", callback_data="manual_save"),
    )
    markup.add(types.InlineKeyboardButton("Сбросить", callback_data="manual_reset"))
    return markup


def get_manual_force_markup():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("Подтвердить как есть", callback_data="manual_force"))
    markup.add(
        types.InlineKeyboardButton(
            "Продолжить редактирование", callback_data="manual_continue"
        )
    )
    markup.add(types.InlineKeyboardButton("Сбросить", callback_data="manual_reset"))
    return markup


def get_manual_remove_markup(blocks):
    markup = types.InlineKeyboardMarkup()
    for index, block in enumerate(blocks):
        label = "Сеанс" if block["type"] == "work" else "Перерыв"
        markup.add(
            types.InlineKeyboardButton(
                f"Удалить {index + 1}: {label} {minutes_label(block['duration'])}",
                callback_data=f"manual_remove_{index}",
            )
        )
    markup.add(types.InlineKeyboardButton("Назад", callback_data="manual_continue"))
    return markup


def render_manual_builder(chat_id, user_id, extra_text=None):
    state = admin_states[user_id]
    schedule = build_manual_timeline(
        state["shift_start"], state["shift_end"], state["blocks"]
    )
    text = format_schedule_preview(schedule, f"Конструктор дня {state['date']}")
    if extra_text:
        text = f"{extra_text}\n\n{text}"
    bot.send_message(chat_id, text, reply_markup=get_manual_builder_markup())


def save_manual_schedule(user_id):
    state = admin_states[user_id]
    schedule = build_manual_timeline(
        state["shift_start"], state["shift_end"], state["blocks"]
    )
    ok, text = save_schedule_to_day(state["date"], schedule, "manual")
    return ok, text, schedule


def get_contact_value(message):
    if message.contact:
        return message.contact.phone_number
    return message.text.strip()


@bot.message_handler(commands=["start"])
def start(message):
    bot.send_message(
        message.chat.id, "Главное меню", reply_markup=get_main_menu(message.chat.id)
    )


@bot.message_handler(func=lambda m: m.text == "Выбрать услугу")
def choose_service(message):
    markup = types.InlineKeyboardMarkup()
    for key, value in SERVICES.items():
        markup.add(types.InlineKeyboardButton(value, callback_data=f"service_{key}"))
    bot.send_message(message.chat.id, "Выберите услугу", reply_markup=markup)


@bot.message_handler(func=lambda m: m.text == "Мои записи")
def my_bookings(message):
    with db_lock:
        cursor.execute(
            """
            SELECT id, service, date, time, end_time, status
            FROM bookings
            WHERE user_id=? AND status != 'cancelled'
            ORDER BY date, time
            """,
            (message.chat.id,),
        )
        rows = cursor.fetchall()

    if not rows:
        bot.send_message(message.chat.id, "Нет записей")
        return

    for row in rows:
        bot.send_message(
            message.chat.id,
            (
                f"{row[1]} | {row[2]} | {row[3]}–{row[4] or row[3]}\n"
                f"Статус: {status_label(row[5])}"
            ),
            reply_markup=get_user_booking_markup(row[0], row[5]),
        )


@bot.message_handler(func=lambda m: m.text == "Все записи")
def all_bookings(message):
    if not is_admin(message.chat.id):
        return

    with db_lock:
        cursor.execute(
            """
            SELECT id, service, date, time, end_time, contact, status
            FROM bookings
            ORDER BY date, time
            """
        )
        rows = cursor.fetchall()

    if not rows:
        bot.send_message(message.chat.id, "Записей пока нет")
        return

    for row in rows:
        bot.send_message(
            message.chat.id,
            (
                f"#{row[0]} | {row[1]} | {row[2]} | {row[3]}–{row[4] or row[3]} "
                f"| {row[5]} | {status_label(row[6])}"
            ),
        )


@bot.message_handler(func=lambda m: m.text == "Админка")
def admin_menu_entry(message):
    if not is_admin(message.chat.id):
        return
    open_admin_menu(message.chat.id)


@bot.message_handler(content_types=["text", "contact"])
def text_router(message):
    user_id = message.from_user.id

    if is_admin(user_id) and user_id in admin_states:
        state = admin_states[user_id]
        flow = state.get("flow")

        if flow == "template_start":
            time_value = parse_time_to_minutes(message.text)
            if time_value is None:
                bot.send_message(message.chat.id, "Введи время в формате HH:MM")
                return
            state["start"] = minutes_to_time(time_value)
            state["flow"] = "template_end"
            bot.send_message(message.chat.id, "Теперь введи конец смены в формате HH:MM")
            return

        if flow == "template_end":
            time_value = parse_time_to_minutes(message.text)
            if time_value is None:
                bot.send_message(message.chat.id, "Введи время в формате HH:MM")
                return
            state["end"] = minutes_to_time(time_value)
            state["flow"] = "template_duration"
            bot.send_message(
                message.chat.id,
                "Выбери длительность одного сеанса",
                reply_markup=get_template_duration_markup(),
            )
            return

        if flow == "create_day_input":
            date_value = normalize_date_text(message.text)
            if not date_value:
                bot.send_message(message.chat.id, "Введи дату в формате YYYY-MM-DD")
                return
            state["date"] = date_value
            state["flow"] = "create_day_mode"
            bot.send_message(
                message.chat.id,
                f"Как создать график на {date_value}?",
                reply_markup=get_create_day_mode_markup(date_value),
            )
            return

        if flow == "manual_shift_start":
            time_value = parse_time_to_minutes(message.text)
            if time_value is None:
                bot.send_message(message.chat.id, "Введи время в формате HH:MM")
                return
            state["shift_start"] = minutes_to_time(time_value)
            state["flow"] = "manual_shift_end"
            bot.send_message(message.chat.id, "Теперь введи конец смены в формате HH:MM")
            return

        if flow == "manual_shift_end":
            time_value = parse_time_to_minutes(message.text)
            if time_value is None:
                bot.send_message(message.chat.id, "Введи время в формате HH:MM")
                return
            state["shift_end"] = minutes_to_time(time_value)
            state["blocks"] = []
            state["flow"] = "manual_builder"
            render_manual_builder(message.chat.id, user_id)
            return

        if flow == "edit_day_input":
            date_value = normalize_date_text(message.text)
            if not date_value:
                bot.send_message(message.chat.id, "Введи дату в формате YYYY-MM-DD")
                return
            state["date"] = date_value
            ensure_template_schedule_for_date(date_value)
            bot.send_message(
                message.chat.id,
                format_day_view(date_value),
                reply_markup=get_day_edit_markup(date_value),
            )
            return

        if flow == "edit_add_slot":
            parts = [part.strip() for part in message.text.split("-")]
            if len(parts) != 2:
                bot.send_message(message.chat.id, "Введи окно как HH:MM-HH:MM")
                return
            start_time = minutes_to_time(parse_time_to_minutes(parts[0])) if parse_time_to_minutes(parts[0]) is not None else None
            end_time = minutes_to_time(parse_time_to_minutes(parts[1])) if parse_time_to_minutes(parts[1]) is not None else None
            if not start_time or not end_time or parse_time_to_minutes(end_time) <= parse_time_to_minutes(start_time):
                bot.send_message(message.chat.id, "Некорректное окно. Пример: 18:00-19:30")
                return

            date_value = state["date"]
            with db_lock:
                cursor.execute(
                    """
                    SELECT COUNT(*)
                    FROM day_slots
                    WHERE date=? AND start_time=? AND end_time=?
                    """,
                    (date_value, start_time, end_time),
                )
                exists = cursor.fetchone()[0]
                if not exists:
                    cursor.execute(
                        """
                        INSERT INTO day_slots(date, start_time, end_time, is_break, is_booked, is_closed, source_mode)
                        VALUES (?, ?, ?, 0, 0, 0, 'manual')
                        """,
                        (date_value, start_time, end_time),
                    )
                    conn.commit()

            state["flow"] = "edit_day_input"
            bot.send_message(
                message.chat.id,
                format_day_view(date_value),
                reply_markup=get_day_edit_markup(date_value),
            )
            return

        if flow == "close_date_input":
            date_value = normalize_date_text(message.text)
            if not date_value:
                bot.send_message(message.chat.id, "Введи дату в формате YYYY-MM-DD")
                return
            ensure_template_schedule_for_date(date_value)
            with db_lock:
                cursor.execute(
                    """
                    UPDATE day_slots
                    SET is_closed=1
                    WHERE date=? AND is_booked=0 AND is_break=0
                    """,
                    (date_value,),
                )
                conn.commit()
            clear_admin_state(user_id)
            bot.send_message(message.chat.id, f"Дата {date_value} закрыта")
            open_admin_menu(message.chat.id)
            return

    if user_id in user_data and user_data[user_id].get("awaiting_contact"):
        contact = get_contact_value(message)
        slot_id = user_data[user_id]["slot_id"]
        with db_lock:
            cursor.execute(
                """
                SELECT date, start_time, end_time, is_booked, is_closed
                FROM day_slots
                WHERE id=? AND is_break=0
                """,
                (slot_id,),
            )
            slot = cursor.fetchone()

            if not slot or slot[3] or slot[4]:
                bot.send_message(message.chat.id, "Это окно уже недоступно")
                user_data.pop(user_id, None)
                return

            cursor.execute(
                """
                INSERT INTO bookings(
                    user_id, service, date, time, end_time, contact, reminder_sent,
                    status, created_at, client_name, client_username
                )
                VALUES (?, ?, ?, ?, ?, ?, 0, 'pending', ?, ?, ?)
                """,
                (
                    user_id,
                    user_data[user_id]["service"],
                    slot[0],
                    slot[1],
                    slot[2],
                    contact,
                    datetime.datetime.now().isoformat(timespec="seconds"),
                    message.from_user.full_name,
                    message.from_user.username,
                ),
            )
            booking_id = cursor.lastrowid
            cursor.execute(
                "UPDATE day_slots SET is_booked=1 WHERE id=?",
                (slot_id,),
            )
            conn.commit()

        bot.send_message(
            message.chat.id,
            (
                "Заявка на запись отправлена мастеру.\n"
                "Бронь пока на рассмотрении — как только мастер подтвердит, я пришлю сообщение."
            ),
            reply_markup=get_main_menu(user_id),
        )
        notify_admin_new_booking(
            booking_id,
            user_id,
            message.from_user.full_name,
            message.from_user.username,
            user_data[user_id]["service"],
            slot[0],
            slot[1],
            slot[2],
            contact,
        )
        user_data.pop(user_id, None)
        return


@bot.callback_query_handler(func=lambda call: True)
def callback_router(call):
    bot.answer_callback_query(call.id)
    user_id = call.from_user.id
    data = call.data

    if data == "noop":
        return

    if data == "locked_slot":
        bot.answer_callback_query(call.id, "Это окно уже занято записью")
        return

    if data == "back_my_bookings":
        fake_message = call.message
        fake_message.from_user = call.from_user
        my_bookings(fake_message)
        return

    if data.startswith("cancel_"):
        booking_id = int(data.split("_")[1])
        with db_lock:
            cursor.execute(
                "SELECT user_id, date, time, end_time, status FROM bookings WHERE id=?",
                (booking_id,),
            )
            booking = cursor.fetchone()
            if not booking:
                bot.edit_message_text("Запись уже удалена", call.message.chat.id, call.message.message_id)
                return
            if booking[0] != user_id and not is_admin(user_id):
                bot.answer_callback_query(call.id, "Можно отменять только свои записи")
                return
            cursor.execute(
                "UPDATE bookings SET status='cancelled' WHERE id=?",
                (booking_id,),
            )
            cursor.execute(
                """
                UPDATE day_slots
                SET is_booked=0
                WHERE date=? AND start_time=? AND end_time=?
                """,
                (booking[1], booking[2], booking[3]),
            )
            conn.commit()
        bot.edit_message_text("Отменено", call.message.chat.id, call.message.message_id)
        if booking[0] != ADMIN_ID:
            bot.send_message(
                ADMIN_ID,
                f"Запись #{booking_id} отменена клиентом. Было: {booking[1]} {booking[2]}–{booking[3]}",
            )
        return

    if data.startswith("reschedule_start_"):
        booking_id = int(data.split("_")[2])
        with db_lock:
            cursor.execute(
                "SELECT user_id, status FROM bookings WHERE id=?",
                (booking_id,),
            )
            booking = cursor.fetchone()
        if not booking or booking[0] != user_id:
            bot.answer_callback_query(call.id, "Запись не найдена")
            return
        if booking[1] != "confirmed":
            bot.answer_callback_query(call.id, "Перенос доступен только для подтвержденных записей")
            return
        bot.send_message(
            call.message.chat.id,
            "Выберите новую дату для переноса",
            reply_markup=get_reschedule_dates_markup(booking_id),
        )
        return

    if data.startswith("reschedule_date_"):
        _, _, booking_id, date_value = data.split("_", 3)
        booking_id = int(booking_id)
        bot.send_message(
            call.message.chat.id,
            f"Выберите новое время на {date_value}",
            reply_markup=get_reschedule_slots_markup(booking_id, date_value),
        )
        return

    if data.startswith("reschedule_slot_"):
        _, _, booking_id, slot_id = data.split("_")
        booking_id = int(booking_id)
        slot_id = int(slot_id)
        with db_lock:
            cursor.execute(
                """
                SELECT id, user_id, service, date, time, end_time, status
                FROM bookings
                WHERE id=?
                """,
                (booking_id,),
            )
            booking = cursor.fetchone()
            cursor.execute(
                """
                SELECT date, start_time, end_time, is_booked, is_closed
                FROM day_slots
                WHERE id=? AND is_break=0
                """,
                (slot_id,),
            )
            slot = cursor.fetchone()
            if not booking or booking[1] != user_id:
                bot.answer_callback_query(call.id, "Запись не найдена")
                return
            if booking[6] != "confirmed":
                bot.answer_callback_query(call.id, "Перенос доступен только для подтвержденных записей")
                return
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM reschedule_requests
                WHERE booking_id=? AND status='pending'
                """,
                (booking_id,),
            )
            pending_count = cursor.fetchone()[0]
            if pending_count:
                bot.answer_callback_query(call.id, "По этой записи уже есть заявка на перенос")
                return
            if not slot or slot[3] or slot[4]:
                bot.answer_callback_query(call.id, "Новое окно уже недоступно")
                return
            cursor.execute(
                """
                INSERT INTO reschedule_requests(
                    booking_id, user_id, old_date, old_time, old_end_time,
                    new_slot_id, new_date, new_time, new_end_time, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    booking_id,
                    user_id,
                    booking[3],
                    booking[4],
                    booking[5],
                    slot_id,
                    slot[0],
                    slot[1],
                    slot[2],
                    datetime.datetime.now().isoformat(timespec="seconds"),
                ),
            )
            request_id = cursor.lastrowid
            cursor.execute("UPDATE day_slots SET is_booked=1 WHERE id=?", (slot_id,))
            conn.commit()
        bot.send_message(
            call.message.chat.id,
            (
                "Заявка на перенос отправлена мастеру.\n"
                "Текущая запись сохраняется, пока мастер не подтвердит перенос."
            ),
        )
        notify_admin_reschedule_request(
            request_id,
            booking_id,
            user_id,
            booking[2],
            f"{booking[3]} {booking[4]}–{booking[5]}",
            f"{slot[0]} {slot[1]}–{slot[2]}",
        )
        return

    if data.startswith("service_"):
        service_key = data.split("_", 1)[1]
        user_data[user_id] = {"service": SERVICES[service_key]}
        now = datetime.datetime.now()
        bot.edit_message_text(
            "Выберите дату",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=get_calendar(now.year, now.month),
        )
        return

    if data.startswith("date_"):
        date_value = data.split("_", 1)[1]
        user_data.setdefault(user_id, {})
        user_data[user_id]["date"] = date_value
        bot.edit_message_text(
            f"Выберите время на {date_value}",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=get_time_slots_markup(date_value),
        )
        return

    if data.startswith("slot_"):
        slot_id = int(data.split("_")[1])
        user_data.setdefault(user_id, {})
        user_data[user_id]["slot_id"] = slot_id
        user_data[user_id]["awaiting_contact"] = True
        bot.edit_message_text(
            "Отправьте телефон или введите контакт для связи",
            call.message.chat.id,
            call.message.message_id,
        )
        return

    if data == "busy":
        bot.answer_callback_query(call.id, "Это окно недоступно")
        return

    if data == "no_slots_day":
        bot.answer_callback_query(call.id, "На эту дату сейчас нет свободных окон")
        return

    if data == "back_services":
        choose_service(call.message)
        return

    if data == "back_calendar":
        current = datetime.datetime.now()
        bot.edit_message_text(
            "Выберите дату",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=get_calendar(current.year, current.month),
        )
        return

    if data.startswith("prev_") or data.startswith("next_"):
        direction, year, month = data.split("_")
        current = datetime.date(int(year), int(month), 1)
        if direction == "prev":
            current = (current.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
        else:
            if current.month == 12:
                current = current.replace(year=current.year + 1, month=1)
            else:
                current = current.replace(month=current.month + 1)
        bot.edit_message_text(
            "Выберите дату",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=get_calendar(current.year, current.month),
        )
        return

    if not is_admin(user_id):
        return

    if data.startswith("admin_confirm_"):
        booking_id = int(data.split("_")[2])
        with db_lock:
            cursor.execute(
                """
                SELECT user_id, service, date, time, end_time, status
                FROM bookings
                WHERE id=?
                """,
                (booking_id,),
            )
            booking = cursor.fetchone()
            if not booking:
                bot.answer_callback_query(call.id, "Заявка не найдена")
                return
            if booking[5] != "pending":
                bot.answer_callback_query(call.id, "Заявка уже обработана")
                return
            cursor.execute(
                "UPDATE bookings SET status='confirmed' WHERE id=?",
                (booking_id,),
            )
            conn.commit()
        bot.edit_message_text(
            f"Заявка #{booking_id} подтверждена",
            call.message.chat.id,
            call.message.message_id,
        )
        bot.send_message(
            booking[0],
            (
                "Запись подтверждена.\n"
                f"{booking[1]} | {booking[2]} | {booking[3]}–{booking[4]}\n"
                f"Контакты мастера: {MASTER_CONTACT}"
            ),
        )
        return

    if data.startswith("admin_decline_"):
        booking_id = int(data.split("_")[2])
        with db_lock:
            cursor.execute(
                """
                SELECT user_id, service, date, time, end_time, status
                FROM bookings
                WHERE id=?
                """,
                (booking_id,),
            )
            booking = cursor.fetchone()
            if not booking:
                bot.answer_callback_query(call.id, "Заявка не найдена")
                return
            if booking[5] != "pending":
                bot.answer_callback_query(call.id, "Заявка уже обработана")
                return
            cursor.execute(
                "UPDATE bookings SET status='declined' WHERE id=?",
                (booking_id,),
            )
            cursor.execute(
                """
                UPDATE day_slots
                SET is_booked=0
                WHERE date=? AND start_time=? AND end_time=?
                """,
                (booking[2], booking[3], booking[4]),
            )
            conn.commit()
        bot.edit_message_text(
            f"Заявка #{booking_id} отклонена",
            call.message.chat.id,
            call.message.message_id,
        )
        bot.send_message(
            booking[0],
            (
                "К сожалению, мастер не смог подтвердить эту запись.\n"
                "Вы можете выбрать другое свободное время в боте."
            ),
        )
        return

    if data.startswith("reschedule_confirm_"):
        request_id = int(data.split("_")[2])
        with db_lock:
            cursor.execute(
                """
                SELECT id, booking_id, user_id, old_date, old_time, old_end_time,
                       new_slot_id, new_date, new_time, new_end_time, status
                FROM reschedule_requests
                WHERE id=?
                """,
                (request_id,),
            )
            request = cursor.fetchone()
            if not request:
                bot.answer_callback_query(call.id, "Заявка не найдена")
                return
            if request[10] != "pending":
                bot.answer_callback_query(call.id, "Заявка уже обработана")
                return
            cursor.execute(
                """
                UPDATE bookings
                SET date=?, time=?, end_time=?, reminder_sent=0
                WHERE id=?
                """,
                (request[7], request[8], request[9], request[1]),
            )
            cursor.execute(
                """
                UPDATE day_slots
                SET is_booked=0
                WHERE date=? AND start_time=? AND end_time=?
                """,
                (request[3], request[4], request[5]),
            )
            cursor.execute(
                "UPDATE reschedule_requests SET status='confirmed' WHERE id=?",
                (request_id,),
            )
            conn.commit()
        bot.edit_message_text(
            f"Перенос #{request_id} подтвержден",
            call.message.chat.id,
            call.message.message_id,
        )
        bot.send_message(
            request[2],
            (
                "Перенос записи подтвержден.\n"
                f"Новое время: {request[7]} {request[8]}–{request[9]}\n"
                f"Контакты мастера: {MASTER_CONTACT}"
            ),
        )
        return

    if data.startswith("reschedule_decline_"):
        request_id = int(data.split("_")[2])
        with db_lock:
            cursor.execute(
                """
                SELECT user_id, new_slot_id, new_date, new_time, new_end_time, status
                FROM reschedule_requests
                WHERE id=?
                """,
                (request_id,),
            )
            request = cursor.fetchone()
            if not request:
                bot.answer_callback_query(call.id, "Заявка не найдена")
                return
            if request[5] != "pending":
                bot.answer_callback_query(call.id, "Заявка уже обработана")
                return
            cursor.execute(
                "UPDATE reschedule_requests SET status='declined' WHERE id=?",
                (request_id,),
            )
            cursor.execute(
                "UPDATE day_slots SET is_booked=0 WHERE id=?",
                (request[1],),
            )
            conn.commit()
        bot.edit_message_text(
            f"Перенос #{request_id} отклонен",
            call.message.chat.id,
            call.message.message_id,
        )
        bot.send_message(
            request[0],
            (
                "Мастер не подтвердил перенос на выбранное время.\n"
                "Ваша текущая запись остается без изменений."
            ),
        )
        return

    if data == "admin_menu":
        open_admin_menu(call.message.chat.id)
        return

    if data == "admin_bookings_calendar":
        current = datetime.date.today()
        bot.send_message(
            call.message.chat.id,
            "Календарь записей",
            reply_markup=get_admin_bookings_calendar(current.year, current.month),
        )
        return

    if data == "admin_no_bookings_day":
        bot.answer_callback_query(call.id, "На эту дату записей нет")
        return

    if data.startswith("admin_bookings_prev_") or data.startswith("admin_bookings_next_"):
        parts = data.split("_")
        direction = parts[2]
        year = int(parts[3])
        month = int(parts[4])
        current = datetime.date(year, month, 1)
        if direction == "prev":
            current = (current - datetime.timedelta(days=1)).replace(day=1)
        else:
            current = (
                current.replace(year=current.year + 1, month=1)
                if current.month == 12
                else current.replace(month=current.month + 1)
            )
        bot.edit_message_text(
            "Календарь записей",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=get_admin_bookings_calendar(current.year, current.month),
        )
        return

    if data.startswith("admin_bookings_date_"):
        date_value = data.split("_", 3)[3]
        bot.send_message(
            call.message.chat.id,
            f"Записи на {date_value}",
            reply_markup=get_admin_day_bookings_markup(date_value),
        )
        return

    if data.startswith("admin_booking_view_"):
        booking_id = int(data.split("_")[3])
        bot.send_message(call.message.chat.id, format_booking_details(booking_id))
        return

    if data == "admin_schedule":
        open_schedule_menu(call.message.chat.id)
        return

    if data == "admin_stats":
        with db_lock:
            cursor.execute("SELECT COUNT(*) FROM bookings")
            total = cursor.fetchone()[0]
            cursor.execute(
                "SELECT service, COUNT(*) FROM bookings GROUP BY service ORDER BY COUNT(*) DESC"
            )
            grouped = cursor.fetchall()
        lines = [f"Всего записей: {total}"]
        for service, count in grouped:
            lines.append(f"{service}: {count}")
        bot.send_message(call.message.chat.id, "\n".join(lines), reply_markup=get_admin_menu())
        return

    if data == "admin_close_date":
        admin_states[user_id] = {"flow": "close_date_input"}
        bot.send_message(
            call.message.chat.id,
            "Введи дату для закрытия в формате YYYY-MM-DD",
            reply_markup=next_days_markup("closequick", include_back=True, back_cb="admin_menu"),
        )
        return

    if data.startswith("closequick_"):
        date_value = data.split("_", 1)[1]
        ensure_template_schedule_for_date(date_value)
        with db_lock:
            cursor.execute(
                """
                UPDATE day_slots
                SET is_closed=1
                WHERE date=? AND is_booked=0 AND is_break=0
                """,
                (date_value,),
            )
            conn.commit()
        clear_admin_state(user_id)
        bot.send_message(call.message.chat.id, f"Дата {date_value} закрыта", reply_markup=get_admin_menu())
        return

    if data == "schedule_template":
        admin_states[user_id] = {"flow": "template_start"}
        bot.send_message(call.message.chat.id, "Введи начало смены в формате HH:MM")
        return

    if data == "schedule_show_template":
        show_template(call.message.chat.id)
        return

    if data == "schedule_create_day":
        admin_states[user_id] = {"flow": "create_day_input"}
        bot.send_message(
            call.message.chat.id,
            "Введи дату для графика в формате YYYY-MM-DD",
            reply_markup=next_days_markup("createquick", include_back=True, back_cb="admin_schedule"),
        )
        return

    if data.startswith("createquick_"):
        date_value = data.split("_", 1)[1]
        admin_states[user_id] = {"flow": "create_day_mode", "date": date_value}
        bot.send_message(
            call.message.chat.id,
            f"Как создать график на {date_value}?",
            reply_markup=get_create_day_mode_markup(date_value),
        )
        return

    if data == "schedule_edit_day":
        admin_states[user_id] = {"flow": "edit_day_input"}
        bot.send_message(
            call.message.chat.id,
            "Введи дату для редактирования в формате YYYY-MM-DD",
            reply_markup=next_days_markup("editquick", include_back=True, back_cb="admin_schedule"),
        )
        return

    if data.startswith("editquick_"):
        date_value = data.split("_", 1)[1]
        admin_states[user_id] = {"flow": "edit_day_input", "date": date_value}
        ensure_template_schedule_for_date(date_value)
        bot.send_message(
            call.message.chat.id,
            format_day_view(date_value),
            reply_markup=get_day_edit_markup(date_value),
        )
        return

    if data.startswith("template_duration_"):
        duration = int(data.split("_")[2])
        state = admin_states[user_id]
        state["session_minutes"] = duration
        schedule = build_template_slots(state["start"], state["end"], duration)
        if not schedule:
            bot.send_message(call.message.chat.id, "Не удалось собрать шаблон. Проверь время смены.")
            return
        set_setting("template_start", state["start"])
        set_setting("template_end", state["end"])
        set_setting("template_session_minutes", duration)
        clear_admin_state(user_id)
        bot.send_message(
            call.message.chat.id,
            format_schedule_preview(schedule, "Шаблон сохранен"),
            reply_markup=get_schedule_menu(),
        )
        return

    if data.startswith("create_template_"):
        date_value = data.split("_", 2)[2]
        template = get_template_config()
        if not template:
            bot.send_message(call.message.chat.id, "Сначала настрой шаблон")
            return
        schedule = build_template_slots(
            template["start"], template["end"], template["session_minutes"]
        )
        bot.send_message(
            call.message.chat.id,
            format_schedule_preview(schedule, f"Шаблон на {date_value}"),
            reply_markup=get_template_save_markup(date_value),
        )
        return

    if data.startswith("save_template_day_"):
        date_value = data.split("_", 3)[3]
        template = get_template_config()
        if not template:
            bot.send_message(call.message.chat.id, "Сначала настрой шаблон")
            return
        schedule = build_template_slots(
            template["start"], template["end"], template["session_minutes"]
        )
        ok, text = save_schedule_to_day(date_value, schedule, "template")
        bot.send_message(call.message.chat.id, text, reply_markup=get_schedule_menu())
        return

    if data.startswith("create_manual_"):
        date_value = data.split("_", 2)[2]
        admin_states[user_id] = {"flow": "manual_shift_start", "date": date_value}
        bot.send_message(
            call.message.chat.id,
            f"Собираем день {date_value}. Введи начало смены в формате HH:MM",
        )
        return

    if data.startswith("manual_work_"):
        duration = int(data.split("_")[2])
        state = admin_states[user_id]
        state["blocks"].append({"type": "work", "duration": duration})
        render_manual_builder(call.message.chat.id, user_id)
        return

    if data.startswith("manual_break_"):
        duration = int(data.split("_")[2])
        state = admin_states[user_id]
        state["blocks"].append({"type": "break", "duration": duration})
        render_manual_builder(call.message.chat.id, user_id)
        return

    if data == "manual_undo":
        state = admin_states[user_id]
        if state["blocks"]:
            state["blocks"].pop()
        render_manual_builder(call.message.chat.id, user_id)
        return

    if data == "manual_remove_menu":
        blocks = admin_states[user_id]["blocks"]
        if not blocks:
            render_manual_builder(call.message.chat.id, user_id, "Удалять пока нечего")
            return
        bot.send_message(
            call.message.chat.id,
            "Выбери блок для удаления",
            reply_markup=get_manual_remove_markup(blocks),
        )
        return

    if data.startswith("manual_remove_"):
        index = int(data.split("_")[2])
        state = admin_states[user_id]
        if 0 <= index < len(state["blocks"]):
            state["blocks"].pop(index)
        render_manual_builder(call.message.chat.id, user_id)
        return

    if data == "manual_preview":
        render_manual_builder(call.message.chat.id, user_id, "Предпросмотр графика")
        return

    if data == "manual_continue":
        render_manual_builder(call.message.chat.id, user_id, "Продолжаем редактирование")
        return

    if data == "manual_reset":
        state = admin_states[user_id]
        state["blocks"] = []
        render_manual_builder(call.message.chat.id, user_id, "График сброшен")
        return

    if data == "manual_save":
        state = admin_states[user_id]
        schedule = build_manual_timeline(
            state["shift_start"], state["shift_end"], state["blocks"]
        )
        if not schedule["slots"]:
            render_manual_builder(call.message.chat.id, user_id, "Добавь хотя бы один блок")
            return
        if schedule["unused_minutes"] or schedule["overflow_minutes"]:
            bot.send_message(
                call.message.chat.id,
                format_schedule_preview(schedule, "Есть несостыковка со сменой"),
                reply_markup=get_manual_force_markup(),
            )
            return
        ok, text, _ = save_manual_schedule(user_id)
        clear_admin_state(user_id)
        bot.send_message(call.message.chat.id, text, reply_markup=get_schedule_menu())
        return

    if data == "manual_force":
        ok, text, schedule = save_manual_schedule(user_id)
        if ok:
            text = f"{text}\n{format_schedule_preview(schedule, 'Подтверждено как есть')}"
            clear_admin_state(user_id)
            bot.send_message(call.message.chat.id, text, reply_markup=get_schedule_menu())
        else:
            bot.send_message(call.message.chat.id, text, reply_markup=get_schedule_menu())
        return

    if data == "edit_add_slot":
        state = admin_states.setdefault(user_id, {})
        if "date" not in state:
            bot.send_message(call.message.chat.id, "Сначала выбери дату")
            return
        state["flow"] = "edit_add_slot"
        bot.send_message(call.message.chat.id, "Введи новое окно как HH:MM-HH:MM")
        return

    if data.startswith("edit_toggle_"):
        slot_id = int(data.split("_")[2])
        with db_lock:
            cursor.execute(
                "SELECT date, is_closed, is_booked FROM day_slots WHERE id=?",
                (slot_id,),
            )
            row = cursor.fetchone()
            if not row or row[2]:
                bot.answer_callback_query(call.id, "Это окно нельзя изменить")
                return
            cursor.execute(
                "UPDATE day_slots SET is_closed=? WHERE id=?",
                (0 if row[1] else 1, slot_id),
            )
            conn.commit()
        bot.send_message(
            call.message.chat.id,
            format_day_view(row[0]),
            reply_markup=get_day_edit_markup(row[0]),
        )
        return

    if data.startswith("edit_delete_"):
        slot_id = int(data.split("_")[2])
        with db_lock:
            cursor.execute(
                "SELECT date, is_booked FROM day_slots WHERE id=?",
                (slot_id,),
            )
            row = cursor.fetchone()
            if not row or row[1]:
                bot.answer_callback_query(call.id, "Занятое окно удалить нельзя")
                return
            cursor.execute("DELETE FROM day_slots WHERE id=?", (slot_id,))
            conn.commit()
        bot.send_message(
            call.message.chat.id,
            format_day_view(row[0]),
            reply_markup=get_day_edit_markup(row[0]),
        )
        return


def reminder_loop():
    while True:
        with db_lock:
            cursor.execute(
                """
                SELECT id, user_id, service, date, time
                FROM bookings
                WHERE reminder_sent=0
                """
            )
            rows = cursor.fetchall()

        now = datetime.datetime.now()
        for booking_id, user_id, service, date_value, time_value in rows:
            booking_time = datetime.datetime.strptime(
                f"{date_value} {time_value}", "%Y-%m-%d %H:%M"
            )
            delta = booking_time - now
            if 0 < delta.total_seconds() <= 3600:
                bot.send_message(
                    user_id,
                    f"Напоминание: {service} сегодня в {time_value}",
                )
                with db_lock:
                    cursor.execute(
                        "UPDATE bookings SET reminder_sent=1 WHERE id=?",
                        (booking_id,),
                    )
                    conn.commit()
        time.sleep(30)


@app.route("/bookings")
def api_bookings():
    with db_lock:
        cursor.execute(
            """
            SELECT id, service, date, time, end_time, contact, status, client_name, client_username
            FROM bookings
            ORDER BY date, time
            """
        )
        rows = cursor.fetchall()
    return jsonify(rows)


@app.route("/schedule/<date_value>")
def api_schedule(date_value):
    return jsonify(get_day_slots(date_value))


def run_flask():
    app.run(port=5000, use_reloader=False)


init_db()
threading.Thread(target=reminder_loop, daemon=True).start()
threading.Thread(target=run_flask, daemon=True).start()
bot.infinity_polling()

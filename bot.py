import asyncio
import html
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone, timedelta
import aiohttp
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
DB_PATH = "bible.db"

logging.basicConfig(level=logging.INFO)
router = Router()

# Состояния пользователей в памяти
USER_TRANS: dict[int, str] = {}
USER_SEARCH: dict[int, dict] = {}  # {uid: {"q": str, "scope": "ALL"|"OT"|"NT"}}
USER_NOTE_WAIT: dict[int, tuple[int, int, int]] = {}  # {uid: (book_id, chapter, verse)}

BIBLE_BY_MAP = {
    1: ("gen", 1), 2: ("ex", 2), 3: ("lev", 3), 4: ("num", 4), 5: ("deut", 5),
    6: ("josh", 6), 7: ("judg", 7), 8: ("ruth", 8), 9: ("1sam", 9), 10: ("2sam", 10),
    11: ("1kgs", 11), 12: ("2kgs", 12), 13: ("1chr", 13), 14: ("2chr", 14), 15: ("ezra", 15),
    16: ("neh", 16), 17: ("esth", 17), 18: ("job", 18), 19: ("ps", 19), 20: ("prov", 20),
    21: ("eccl", 21), 22: ("song", 22), 23: ("isa", 23), 24: ("jer", 24), 25: ("lam", 25),
    26: ("ezek", 26), 27: ("dan", 27), 28: ("hos", 28), 29: ("joel", 29), 30: ("amos", 30),
    31: ("obad", 31), 32: ("jonah", 32), 33: ("mic", 33), 34: ("nah", 34), 35: ("hab", 35),
    36: ("zeph", 36), 37: ("hag", 37), 38: ("zech", 38), 39: ("mal", 39), 40: ("mt", 40),
    41: ("mk", 41), 42: ("lk", 42), 43: ("jn", 43), 44: ("acts", 44), 45: ("jas", 59),
    46: ("1pet", 60), 47: ("2pet", 61), 48: ("1jn", 62), 49: ("2jn", 63), 50: ("3jn", 64),
    51: ("jude", 65), 52: ("rom", 45), 53: ("1cor", 46), 54: ("2cor", 47), 55: ("gal", 48),
    56: ("eph", 49), 57: ("phil", 50), 58: ("col", 51), 59: ("1thess", 52), 60: ("2thess", 53),
    61: ("1tim", 54), 62: ("2tim", 55), 63: ("titus", 56), 64: ("phlm", 57), 65: ("heb", 58),
    66: ("rev", 66),
}


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS comments_multi (
            source TEXT NOT NULL,
            book_id INTEGER NOT NULL,
            chapter INTEGER NOT NULL,
            verse INTEGER NOT NULL,
            comment_text TEXT NOT NULL,
            PRIMARY KEY (source, book_id, chapter, verse)
        );
        CREATE TABLE IF NOT EXISTS user_notes (
            user_id INTEGER NOT NULL,
            book_id INTEGER NOT NULL,
            chapter INTEGER NOT NULL,
            verse INTEGER NOT NULL,
            note_text TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, book_id, chapter, verse)
        );
        CREATE TABLE IF NOT EXISTS daily_subs (
            user_id INTEGER PRIMARY KEY,
            local_hour INTEGER NOT NULL DEFAULT 8,
            tz_offset INTEGER NOT NULL DEFAULT 10,
            last_sent_date TEXT DEFAULT ''
        );
    """)
    conn.commit()
    return conn


def main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📖 Читать Библию"), KeyboardButton(text="🔍 Поиск по слову")],
            [KeyboardButton(text="✨ Стих дня"), KeyboardButton(text="🔔 Утренний стих")],
            [KeyboardButton(text="🔖 Закладки и заметки"), KeyboardButton(text="🔄 Перевод: Синод / НРП")],
        ],
        resize_keyboard=True,
    )


def chunk_buttons(buttons: list[InlineKeyboardButton], cols: int) -> list[list[InlineKeyboardButton]]:
    return [buttons[i:i + cols] for i in range(0, len(buttons), cols)]


# --- ГЛАВНОЕ МЕНЮ ---

@router.message(CommandStart())
async def cmd_start(message: Message):
    USER_TRANS.setdefault(message.from_user.id, "synod")
    USER_NOTE_WAIT.pop(message.from_user.id, None)
    await message.answer(
        "Добро пожаловать в <b>Библейского помощника</b>!\n\n"
        "• <b>📖 Читать Библию</b> — выбор книги, главы и стиха\n"
        "• <b>Отрывок по ссылке</b> — напишите <code>Ин 3:16</code> или диапазон <code>Ин 3:16-21</code>\n"
        "• <b>🔍 Умный поиск</b> — введите одно или несколько слов (например: <code>вера горы</code>)\n"
        "• <b>🔔 Утренний стих</b> — настройка ежедневной рассылки\n"
        "• <b>✏️ Личные заметки</b> и толкования (Макдональд, Мэтью Генри) внутри каждого стиха.",
        reply_markup=main_menu_kb(),
    )


@router.message(F.text == "🔄 Перевод: Синод / НРП")
async def toggle_translation(message: Message):
    uid = message.from_user.id
    cur = USER_TRANS.get(uid, "synod")
    new_tr = "nrt" if cur == "synod" else "synod"
    USER_TRANS[uid] = new_tr
    label = "Синодальный перевод (SYNOD)" if new_tr == "synod" else "Новый русский перевод (НРП)"
    await message.answer(f"Основной перевод переключен на: <b>{label}</b>")


@router.message(F.text == "🔍 Поиск по слову")
async def ask_search(message: Message):
    USER_NOTE_WAIT.pop(message.from_user.id, None)
    await message.answer(
        "🔎 <b>Умный поиск по всей Библии</b>\n\n"
        "Введите одно или несколько слов (от 3 символов) — бот найдёт стихи, где встречаются <b>все</b> эти слова.\n"
        "<i>Примеры:</i> <code>любовь</code>, <code>вера горы</code>, <code>не бойся я с тобою</code>"
    )
# --- НАВИГАЦИЯ ПО КНИГАМ, ГЛАВАМ И СТИХАМ ---

@router.message(F.text == "📖 Читать Библию")
async def choose_testament(message: Message):
    USER_NOTE_WAIT.pop(message.from_user.id, None)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📜 Ветхий Завет", callback_data="testament:OT"),
            InlineKeyboardButton(text="✝️ Новый Завет", callback_data="testament:NT"),
        ]
    ])
    await message.answer("Выберите раздел Библии:", reply_markup=kb)


@router.callback_query(F.data.startswith("testament:"))
async def list_books(callback: CallbackQuery):
    testament = callback.data.split(":")[1]
    conn = get_db()
    books = conn.execute("SELECT id, short_name FROM books WHERE testament = ? ORDER BY id", (testament,)).fetchall()
    conn.close()

    btns = [InlineKeyboardButton(text=b["short_name"], callback_data=f"book:{b['id']}") for b in books]
    rows = chunk_buttons(btns, 3)
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="back:testament")])
    await callback.message.edit_text("Выберите книгу:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data == "back:testament")
async def back_to_testament(callback: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📜 Ветхий Завет", callback_data="testament:OT"),
            InlineKeyboardButton(text="✝️ Новый Завет", callback_data="testament:NT"),
        ]
    ])
    await callback.message.edit_text("Выберите раздел Библии:", reply_markup=kb)


@router.callback_query(F.data.startswith("book:"))
async def list_chapters(callback: CallbackQuery):
    book_id = int(callback.data.split(":")[1])
    conn = get_db()
    book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    conn.close()

    btns = [
        InlineKeyboardButton(text=str(ch), callback_data=f"chap:{book_id}:{ch}")
        for ch in range(1, book["chapters_count"] + 1)
    ]
    rows = chunk_buttons(btns, 6)
    rows.append([InlineKeyboardButton(text="⬅️ К списку книг", callback_data=f"testament:{book['testament']}")])
    await callback.message.edit_text(
        f"<b>{book['name']}</b> — выберите главу:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


def format_chapter_text(book_name: str, chapter: int, verses: list[sqlite3.Row], trans: str) -> str:
    tr_label = "Синод." if trans == "synod" else "НРП"
    header = f"<b>{book_name}, глава {chapter}</b> ({tr_label})\n\n"
    lines = []
    for v in verses:
        txt = v[trans] or v["synod"] or ""
        lines.append(f"<b>{v['verse']}.</b> {html.escape(txt)}")
    full = header + "\n".join(lines)
    if len(full) > 3950:
        full = full[:3950] + "\n\n<i>...глава обрезана по длине сообщения. Нажмите на номер стиха ниже, чтобы читать подряд.</i>"
    return full


@router.callback_query(F.data.startswith("chap:"))
async def show_chapter(callback: CallbackQuery):
    _, b_str, c_str = callback.data.split(":")
    book_id, chapter = int(b_str), int(c_str)
    trans = USER_TRANS.get(callback.from_user.id, "synod")

    conn = get_db()
    book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    verses = conn.execute(
        "SELECT verse, synod, nrt FROM verses WHERE book_id = ? AND chapter = ? ORDER BY verse",
        (book_id, chapter),
    ).fetchall()
    conn.close()

    text = format_chapter_text(book["name"], chapter, verses, trans)

    v_btns = [
        InlineKeyboardButton(text=f"ст. {v['verse']}", callback_data=f"verse:{book_id}:{chapter}:{v['verse']}")
        for v in verses
    ]
    rows = chunk_buttons(v_btns, 6)

    nav_row = []
    if chapter > 1:
        nav_row.append(InlineKeyboardButton(text="◀️ Пред. глава", callback_data=f"chap:{book_id}:{chapter - 1}"))
    if chapter < book["chapters_count"]:
        nav_row.append(InlineKeyboardButton(text="След. глава ▶️", callback_data=f"chap:{book_id}:{chapter + 1}"))
    if nav_row:
        rows.append(nav_row)

    rows.append([InlineKeyboardButton(text="⬅️ К главам", callback_data=f"book:{book_id}")])
    await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


# --- КАРТОЧКА СТИХА (ПЕРЕЛИСТЫВАНИЕ + ЗАМЕТКИ + ТОЛКОВАНИЯ) ---

def build_verse_card(user_id: int, book_id: int, chapter: int, verse: int) -> tuple[str, InlineKeyboardMarkup]:
    conn = get_db()
    book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    row = conn.execute(
        "SELECT synod, nrt FROM verses WHERE book_id = ? AND chapter = ? AND verse = ?",
        (book_id, chapter, verse),
    ).fetchone()
    is_bm = conn.execute(
        "SELECT 1 FROM bookmarks WHERE user_id = ? AND book_id = ? AND chapter = ? AND verse = ?",
        (user_id, book_id, chapter, verse),
    ).fetchone()
    note_row = conn.execute(
        "SELECT note_text FROM user_notes WHERE user_id = ? AND book_id = ? AND chapter = ? AND verse = ?",
        (user_id, book_id, chapter, verse),
    ).fetchone()

    prev_v = conn.execute(
        """
        SELECT book_id, chapter, verse FROM verses
        WHERE (book_id < ?) OR (book_id = ? AND chapter < ?) OR (book_id = ? AND chapter = ? AND verse < ?)
        ORDER BY book_id DESC, chapter DESC, verse DESC LIMIT 1
        """,
        (book_id, book_id, chapter, book_id, chapter, verse),
    ).fetchone()

    next_v = conn.execute(
        """
        SELECT book_id, chapter, verse FROM verses
        WHERE (book_id > ?) OR (book_id = ? AND chapter > ?) OR (book_id = ? AND chapter = ? AND verse > ?)
        ORDER BY book_id ASC, chapter ASC, verse ASC LIMIT 1
        """,
        (book_id, book_id, chapter, book_id, chapter, verse),
    ).fetchone()
    conn.close()

    if not row:
        return "Стих не найден в базе.", InlineKeyboardMarkup(inline_keyboard=[])

    synod_txt = html.escape(row["synod"] or "—")
    nrt_txt = html.escape(row["nrt"] or "—")

    text = (
        f"📖 <b>{book['name']} {chapter}:{verse}</b>\n\n"
        f"<b>Синодальный перевод:</b>\n{synod_txt}\n\n"
        f"<b>Новый русский перевод (НРП):</b>\n{nrt_txt}"
    )

    if note_row and note_row["note_text"]:
        text += f"\n\n📝 <b>Ваша заметка:</b>\n<i>{html.escape(note_row['note_text'])}</i>"

    step_row = []
    if prev_v:
        step_row.append(
            InlineKeyboardButton(
                text=f"◀️ {prev_v['chapter']}:{prev_v['verse']}",
                callback_data=f"verse:{prev_v['book_id']}:{prev_v['chapter']}:{prev_v['verse']}",
            )
        )
    if next_v:
        step_row.append(
            InlineKeyboardButton(
                text=f"{next_v['chapter']}:{next_v['verse']} ▶️",
                callback_data=f"verse:{next_v['book_id']}:{next_v['chapter']}:{next_v['verse']}",
            )
        )

    bm_label = "🗑 Из закладок" if is_bm else "🔖 В закладки"
    note_label = "✏️ Изм. заметку" if note_row else "✏️ Заметка"

    kb_rows = []
    if step_row:
        kb_rows.append(step_row)
    kb_rows.append([
        InlineKeyboardButton(text="💬 Толкование", callback_data=f"comm_menu:{book_id}:{chapter}:{verse}"),
        InlineKeyboardButton(text=note_label, callback_data=f"note_edit:{book_id}:{chapter}:{verse}"),
    ])
    kb_rows.append([
        InlineKeyboardButton(text=bm_label, callback_data=f"bm_toggle:{book_id}:{chapter}:{verse}"),
        InlineKeyboardButton(text="⬅️ Вся глава", callback_data=f"chap:{book_id}:{chapter}"),
    ])

    return text, InlineKeyboardMarkup(inline_keyboard=kb_rows)


@router.callback_query(F.data.startswith("verse:"))
async def show_verse(callback: CallbackQuery):
    _, b, c, v = callback.data.split(":")
    text, kb = build_verse_card(callback.from_user.id, int(b), int(c), int(v))
    await callback.message.edit_text(text, reply_markup=kb)


# --- ЧТЕНИЕ ДИАПАЗОНА СТИХОВ (НАПРИМЕР: Ин 3:16-21) ---

def build_range_card(user_id: int, book_id: int, chapter: int, v_start: int, v_end: int, trans_override: str | None = None) -> tuple[str, InlineKeyboardMarkup]:
    if v_start > v_end:
        v_start, v_end = v_end, v_start
    trans = trans_override or USER_TRANS.get(user_id, "synod")

    conn = get_db()
    book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
    rows = conn.execute(
        "SELECT verse, synod, nrt FROM verses WHERE book_id = ? AND chapter = ? AND verse BETWEEN ? AND ? ORDER BY verse",
        (book_id, chapter, v_start, v_end),
    ).fetchall()
    conn.close()

    if not rows:
        return "Указанный диапазон стихов не найден.", InlineKeyboardMarkup(inline_keyboard=[])

    tr_label = "Синодальный перевод" if trans == "synod" else "Новый русский перевод (НРП)"
    lines = [f"📖 <b>{book['name']} {chapter}:{rows[0]['verse']}–{rows[-1]['verse']}</b> ({tr_label})\n"]
    for r in rows:
        txt = r[trans] or r["synod"] or ""
        lines.append(f"<b>{r['verse']}.</b> {html.escape(txt)}")

    full = "\n".join(lines)
    if len(full) > 3950:
        full = full[:3950] + "\n\n<i>...отрывок сокращён по лимиту длины сообщения.</i>"

    alt_tr = "nrt" if trans == "synod" else "synod"
    alt_label = "🔄 Показать в НРП" if trans == "synod" else "🔄 Показать в Синод."

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=alt_label, callback_data=f"rng:{book_id}:{chapter}:{v_start}:{v_end}:{alt_tr}"),
            InlineKeyboardButton(text=f"🔎 Открыть ст. {v_start}", callback_data=f"verse:{book_id}:{chapter}:{v_start}"),
        ],
        [
            InlineKeyboardButton(text="⬅️ Открыть всю главу", callback_data=f"chap:{book_id}:{chapter}"),
        ],
    ])
    return full, kb


@router.callback_query(F.data.startswith("rng:"))
async def switch_range_translation(callback: CallbackQuery):
    _, b, c, vs, ve, tr = callback.data.split(":")
    text, kb = build_range_card(callback.from_user.id, int(b), int(c), int(vs), int(ve), trans_override=tr)
    await callback.message.edit_text(text, reply_markup=kb)
# --- ЛИЧНЫЕ ЗАМЕТКИ К СТИХАМ ---

@router.callback_query(F.data.startswith("note_edit:"))
async def prompt_note(callback: CallbackQuery):
    _, b, c, v = callback.data.split(":")
    book_id, chapter, verse = int(b), int(c), int(v)
    uid = callback.from_user.id
    USER_NOTE_WAIT[uid] = (book_id, chapter, verse)

    conn = get_db()
    existing = conn.execute(
        "SELECT note_text FROM user_notes WHERE user_id = ? AND book_id = ? AND chapter = ? AND verse = ?",
        (uid, book_id, chapter, verse),
    ).fetchone()
    conn.close()

    buttons = [[InlineKeyboardButton(text="❌ Отмена", callback_data=f"note_cancel:{book_id}:{chapter}:{verse}")]]
    if existing:
        buttons.insert(0, [InlineKeyboardButton(text="🗑 Удалить заметку", callback_data=f"note_del:{book_id}:{chapter}:{verse}")])

    await callback.message.answer(
        "✏️ Напишите текст вашей заметки к этому стиху ответным сообщением:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("note_cancel:"))
async def cancel_note(callback: CallbackQuery):
    USER_NOTE_WAIT.pop(callback.from_user.id, None)
    await callback.message.edit_text("Добавление заметки отменено.")


@router.callback_query(F.data.startswith("note_del:"))
async def delete_note(callback: CallbackQuery):
    _, b, c, v = callback.data.split(":")
    book_id, chapter, verse = int(b), int(c), int(v)
    uid = callback.from_user.id
    USER_NOTE_WAIT.pop(uid, None)

    conn = get_db()
    conn.execute(
        "DELETE FROM user_notes WHERE user_id = ? AND book_id = ? AND chapter = ? AND verse = ?",
        (uid, book_id, chapter, verse),
    )
    conn.commit()
    conn.close()

    await callback.message.edit_text("🗑 Заметка удалена.")
    text, kb = build_verse_card(uid, book_id, chapter, verse)
    await callback.message.answer(text, reply_markup=kb)


# --- УМНЫЙ ПОИСК ПО НЕСКОЛЬКИМ СЛОВАМ И ЗАВЕТАМ ---

def run_bible_search(query: str, scope: str = "ALL", page: int = 0, per_page: int = 7) -> tuple[str, InlineKeyboardMarkup]:
    q_clean = query.strip()
    words = [w.lower() for w in re.split(r"\s+", q_clean) if len(w) >= 2]
    if not words:
        words = [q_clean.lower()]

    conn = get_db()
    if scope in ("OT", "NT"):
        rows = conn.execute(
            """
            SELECT v.book_id, v.chapter, v.verse, v.synod, v.nrt, b.short_name
            FROM verses v JOIN books b ON b.id = v.book_id
            WHERE b.testament = ?
            ORDER BY v.book_id, v.chapter, v.verse
            """,
            (scope,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT v.book_id, v.chapter, v.verse, v.synod, v.nrt, b.short_name
            FROM verses v JOIN books b ON b.id = v.book_id
            ORDER BY v.book_id, v.chapter, v.verse
            """
        ).fetchall()
    conn.close()

    matches = []
    for r in rows:
        s_low = (r["synod"] or "").lower()
        n_low = (r["nrt"] or "").lower()
        if all(w in s_low for w in words) or all(w in n_low for w in words):
            matches.append(r)

    scope_names = {"ALL": "Вся Библия", "OT": "Ветхий Завет", "NT": "Новый Завет"}
    filter_row = [
        InlineKeyboardButton(text=("✅ Все" if scope == "ALL" else "Все"), callback_data="srch_scope:ALL"),
        InlineKeyboardButton(text=("✅ Ветхий" if scope == "OT" else "Ветхий"), callback_data="srch_scope:OT"),
        InlineKeyboardButton(text=("✅ Новый" if scope == "NT" else "Новый"), callback_data="srch_scope:NT"),
    ]

    total = len(matches)
    if total == 0:
        return (
            f"По запросу <b>«{html.escape(q_clean)}»</b> ({scope_names[scope]}) ничего не найдено.\n"
            "Попробуйте переключить фильтр Завета ниже или сократить окончания слов.",
            InlineKeyboardMarkup(inline_keyboard=[filter_row]),
        )

    total_pages = (total - 1) // per_page + 1
    page = max(0, min(page, total_pages - 1))
    chunk = matches[page * per_page : (page + 1) * per_page]

    lines = [f"🔍 <b>«{html.escape(q_clean)}»</b> • {scope_names[scope]} (найдено: {total}, стр. {page + 1}/{total_pages})\n"]
    btns = []

    for r in chunk:
        ref = f"{r['short_name']} {r['chapter']}:{r['verse']}"
        s_txt = r["synod"] or ""
        src_txt = s_txt if all(w in s_txt.lower() for w in words) else (r["nrt"] or "")
        snippet = src_txt if len(src_txt) <= 105 else src_txt[:102] + "..."
        lines.append(f"• <b>{ref}</b> — {html.escape(snippet)}")
        btns.append(
            InlineKeyboardButton(
                text=ref,
                callback_data=f"verse:{r['book_id']}:{r['chapter']}:{r['verse']}",
            )
        )

    kb_rows = [filter_row] + chunk_buttons(btns, 4)

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"srch_page:{page - 1}"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"srch_page:{page + 1}"))
    if nav_row:
        kb_rows.append(nav_row)

    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


@router.callback_query(F.data.startswith("srch_scope:"))
async def search_change_scope(callback: CallbackQuery):
    scope = callback.data.split(":")[1]
    uid = callback.from_user.id
    state = USER_SEARCH.get(uid)
    if not state:
        await callback.answer("Поисковый запрос устарел. Отправьте слова заново.")
        return
    state["scope"] = scope
    text, kb = run_bible_search(state["q"], scope=scope, page=0)
    await callback.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data.startswith("srch_page:"))
async def search_pagination(callback: CallbackQuery):
    page = int(callback.data.split(":")[1])
    state = USER_SEARCH.get(callback.from_user.id)
    if not state:
        await callback.answer("Поисковый запрос устарел. Отправьте слова заново.")
        return
    text, kb = run_bible_search(state["q"], scope=state["scope"], page=page)
    await callback.message.edit_text(text, reply_markup=kb)
# --- ТОЛКОВАНИЯ (МАКДОНАЛЬД, МЭТЬЮ ГЕНРИ, ПРИМЕЧАНИЯ) ---

@router.callback_query(F.data.startswith("comm_menu:"))
async def commentary_menu(callback: CallbackQuery):
    _, b, c, v = callback.data.split(":")
    book_id, chapter, verse = int(b), int(c), int(v)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📘 Уильям Макдональд", callback_data=f"comm_src:mcd:{book_id}:{chapter}:{verse}")],
        [InlineKeyboardButton(text="📙 Мэтью Генри", callback_data=f"comm_src:mhc:{book_id}:{chapter}:{verse}")],
        [InlineKeyboardButton(text="📝 Примечания из базы", callback_data=f"comm_src:db:{book_id}:{chapter}:{verse}")],
        [InlineKeyboardButton(text="⬅️ Назад к стиху", callback_data=f"verse:{book_id}:{chapter}:{verse}")],
    ])
    await callback.message.edit_text("Выберите автора толкования:", reply_markup=kb)


async def fetch_commentary_by_source(source: str, book_id: int, chapter: int, verse: int) -> str:
    conn = get_db()
    if source == "db":
        old = conn.execute(
            "SELECT comment_text FROM comments_cache WHERE book_id = ? AND chapter = ? AND verse = ?",
            (book_id, chapter, verse),
        ).fetchone()
        conn.close()
        return old["comment_text"] if old else "Для этого стиха нет встроенного примечания в базе. Попробуйте выбрать Макдональда или Мэтью Генри."

    cached = conn.execute(
        "SELECT comment_text FROM comments_multi WHERE source = ? AND book_id = ? AND chapter = ? AND verse = ?",
        (source, book_id, chapter, verse),
    ).fetchone()
    if cached:
        conn.close()
        return cached["comment_text"]

    slug, b_by_num = BIBLE_BY_MAP.get(book_id, ("gen", 1))
    base = "https://" + "bible.by"
    url = f"{base}/mcdonald/{b_by_num}/{chapter}/" if source == "mcd" else f"{base}/mhc/{slug}/{chapter}/"
    title = "📘 Комментарий Уильяма Макдональда" if source == "mcd" else "📙 Толкование Мэтью Генри"

    extracted = ""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    async with aiohttp.ClientSession(headers=headers) as session:
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status == 200:
                    soup = BeautifulSoup(await resp.text(), "html.parser")
                    blocks = [
                        p.get_text(" ", strip=True)
                        for p in soup.find_all(["p", "div"])
                        if len(p.get_text(strip=True)) > 70 and not p.find(["p", "div"])
                    ]
                    verse_blocks = [
                        p for p in blocks
                        if re.match(rf"^(Ст\.|Стих)?\s*{verse}\b", p)
                        or f"{chapter}:{verse}" in p[:25]
                        or f" {verse}." in p[:18]
                    ]
                    if verse_blocks:
                        extracted = f"<b>{title}</b>\n\n" + "\n\n".join(verse_blocks[:3])
                    elif blocks:
                        extracted = f"<b>{title} (обзор главы {chapter})</b>\n\n" + "\n\n".join(blocks[:3])
        except Exception:
            pass

    if not extracted:
        conn.close()
        return f"Не удалось загрузить {title} для этого стиха с сайта. Попробуйте выбрать другой источник."

    if len(extracted) > 3600:
        extracted = extracted[:3600] + "..."

    conn.execute(
        "INSERT OR REPLACE INTO comments_multi (source, book_id, chapter, verse, comment_text) VALUES (?, ?, ?, ?, ?)",
        (source, book_id, chapter, verse, extracted),
    )
    conn.commit()
    conn.close()
    return extracted


@router.callback_query(F.data.startswith("comm_src:"))
async def show_commentary_source(callback: CallbackQuery):
    _, source, b, c, v = callback.data.split(":")
    book_id, chapter, verse = int(b), int(c), int(v)
    await callback.answer("Загружаю толкование...")
    comment = await fetch_commentary_by_source(source, book_id, chapter, verse)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Другой комментатор", callback_data=f"comm_menu:{book_id}:{chapter}:{verse}")],
        [InlineKeyboardButton(text="⬅️ Назад к стиху", callback_data=f"verse:{book_id}:{chapter}:{verse}")],
    ])
    await callback.message.edit_text(comment, reply_markup=kb)
# --- ЗАКЛАДКИ И ЗАМЕТКИ ---

@router.callback_query(F.data.startswith("bm_toggle:"))
async def toggle_bookmark(callback: CallbackQuery):
    _, b, c, v = callback.data.split(":")
    book_id, chapter, verse = int(b), int(c), int(v)
    uid = callback.from_user.id

    conn = get_db()
    exists = conn.execute(
        "SELECT 1 FROM bookmarks WHERE user_id = ? AND book_id = ? AND chapter = ? AND verse = ?",
        (uid, book_id, chapter, verse),
    ).fetchone()
    if exists:
        conn.execute(
            "DELETE FROM bookmarks WHERE user_id = ? AND book_id = ? AND chapter = ? AND verse = ?",
            (uid, book_id, chapter, verse),
        )
        msg = "Удалено из закладок"
    else:
        conn.execute(
            "INSERT INTO bookmarks (user_id, book_id, chapter, verse) VALUES (?, ?, ?, ?)",
            (uid, book_id, chapter, verse),
        )
        msg = "Добавлено в закладки!"
    conn.commit()
    conn.close()

    await callback.answer(msg)
    text, kb = build_verse_card(uid, book_id, chapter, verse)
    await callback.message.edit_text(text, reply_markup=kb)


@router.message(F.text == "🔖 Закладки и заметки")
async def list_bookmarks_and_notes(message: Message):
    USER_NOTE_WAIT.pop(message.from_user.id, None)
    uid = message.from_user.id
    conn = get_db()
    bm_rows = conn.execute("""
        SELECT bm.book_id, bm.chapter, bm.verse, b.short_name
        FROM bookmarks bm JOIN books b ON b.id = bm.book_id
        WHERE bm.user_id = ?
    """, (uid,)).fetchall()
    note_rows = conn.execute("""
        SELECT un.book_id, un.chapter, un.verse, b.short_name
        FROM user_notes un JOIN books b ON b.id = un.book_id
        WHERE un.user_id = ?
    """, (uid,)).fetchall()
    conn.close()

    items: dict[tuple[int, int, int], str] = {}
    for r in bm_rows:
        items[(r["book_id"], r["chapter"], r["verse"])] = f"🔖 {r['short_name']} {r['chapter']}:{r['verse']}"
    for r in note_rows:
        key = (r["book_id"], r["chapter"], r["verse"])
        prefix = "🔖📝" if key in items else "📝"
        items[key] = f"{prefix} {r['short_name']} {r['chapter']}:{r['verse']}"

    if not items:
        await message.answer("У вас пока нет закладок и заметок. Откройте любой стих и нажмите «🔖 В закладки» или «✏️ Заметка».")
        return

    btns = [
        InlineKeyboardButton(text=label, callback_data=f"verse:{b}:{c}:{v}")
        for (b, c, v), label in items.items()
    ]
    await message.answer(
        "Ваши закладки (🔖) и стихи с заметками (📝):",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=chunk_buttons(btns, 2)),
    )


# --- СТИХ ДНЯ И УТРЕННЯЯ РАССЫЛКА ПО РАСПИСАНИЮ ---

@router.message(F.text == "✨ Стих дня")
async def verse_of_the_day(message: Message):
    USER_NOTE_WAIT.pop(message.from_user.id, None)
    conn = get_db()
    row = conn.execute("SELECT book_id, chapter, verse FROM verses ORDER BY RANDOM() LIMIT 1").fetchone()
    conn.close()
    if not row:
        await message.answer("База пуста.")
        return
    text, kb = build_verse_card(message.from_user.id, row["book_id"], row["chapter"], row["verse"])
    await message.answer("✨ <b>Стих дня</b>\n\n" + text, reply_markup=kb)


def build_daily_settings_ui(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    conn = get_db()
    sub = conn.execute("SELECT local_hour, tz_offset FROM daily_subs WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()

    if sub:
        tz = sub["tz_offset"]
        tz_str = f"UTC+{tz}" if tz >= 0 else f"UTC{tz}"
        status = f"✅ Включена на <b>{sub['local_hour']:02d}:00</b> ({tz_str})"
    else:
        status = "❌ Выключена"

    text = (
        f"🔔 <b>Утренняя рассылка «Стиха дня»</b>\n\n"
        f"Статус: {status}\n\n"
        "Выберите удобный час для получения утреннего стиха (по умолчанию часовой пояс UTC+10, Владивосток):"
    )

    hours = [7, 8, 9, 10, 12, 20]
    h_btns = [InlineKeyboardButton(text=f"⏰ {h:02d}:00", callback_data=f"dsub_set:{h}") for h in hours]
    rows = chunk_buttons(h_btns, 3)

    if sub:
        tz_btns = [
            InlineKeyboardButton(text="Москва (UTC+3)", callback_data="dsub_tz:3"),
            InlineKeyboardButton(text="Владивосток (UTC+10)", callback_data="dsub_tz:10"),
        ]
        rows.append(tz_btns)
        rows.append([InlineKeyboardButton(text="🔕 Отключить рассылку", callback_data="dsub_off")])

    return text, InlineKeyboardMarkup(inline_keyboard=rows)
@router.message(F.text == "🔔 Утренний стих")
async def daily_sub_menu(message: Message):
    USER_NOTE_WAIT.pop(message.from_user.id, None)
    text, kb = build_daily_settings_ui(message.from_user.id)
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("dsub_set:"))
async def daily_sub_set_hour(callback: CallbackQuery):
    hour = int(callback.data.split(":")[1])
    uid = callback.from_user.id
    conn = get_db()
    conn.execute(
        """
        INSERT INTO daily_subs (user_id, local_hour, tz_offset) VALUES (?, ?, 10)
        ON CONFLICT(user_id) DO UPDATE SET local_hour = excluded.local_hour
        """,
        (uid, hour),
    )
    conn.commit()
    conn.close()
    await callback.answer(f"Установлено на {hour:02d}:00!")
    text, kb = build_daily_settings_ui(uid)
    await callback.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data.startswith("dsub_tz:"))
async def daily_sub_set_tz(callback: CallbackQuery):
    tz = int(callback.data.split(":")[1])
    uid = callback.from_user.id
    conn = get_db()
    conn.execute("UPDATE daily_subs SET tz_offset = ? WHERE user_id = ?", (tz, uid))
    conn.commit()
    conn.close()
    await callback.answer("Часовой пояс обновлен!")
    text, kb = build_daily_settings_ui(uid)
    await callback.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data == "dsub_off")
async def daily_sub_off(callback: CallbackQuery):
    uid = callback.from_user.id
    conn = get_db()
    conn.execute("DELETE FROM daily_subs WHERE user_id = ?", (uid,))
    conn.commit()
    conn.close()
    await callback.answer("Рассылка отключена")
    text, kb = build_daily_settings_ui(uid)
    await callback.message.edit_text(text, reply_markup=kb)


async def daily_scheduler_loop(bot: Bot):
    while True:
        try:
            now_utc = datetime.now(timezone.utc)
            conn = get_db()
            subs = conn.execute("SELECT user_id, local_hour, tz_offset, last_sent_date FROM daily_subs").fetchall()
            for s in subs:
                user_now = now_utc + timedelta(hours=s["tz_offset"])
                today_str = user_now.strftime("%Y-%m-%d")
                if user_now.hour == s["local_hour"] and s["last_sent_date"] != today_str:
                    row = conn.execute("SELECT book_id, chapter, verse FROM verses ORDER BY RANDOM() LIMIT 1").fetchone()
                    if row:
                        text, kb = build_verse_card(s["user_id"], row["book_id"], row["chapter"], row["verse"])
                        try:
                            await bot.send_message(
                                s["user_id"],
                                "🌅 <b>Доброе утро! Ваш стих дня:</b>\n\n" + text,
                                reply_markup=kb,
                            )
                            conn.execute(
                                "UPDATE daily_subs SET last_sent_date = ? WHERE user_id = ?",
                                (today_str, s["user_id"]),
                            )
                            conn.commit()
                        except Exception:
                            pass
            conn.close()
        except Exception as e:
            logging.error(f"Scheduler error: {e}")
        await asyncio.sleep(60)


# --- ОБРАБОТКА ТЕКСТА: ЗАМЕТКА, ДИАПАЗОН (Ин 3:16-21), ССЫЛКА (Ин 3:16) ИЛИ ПОИСК ---

@router.message(F.text)
async def handle_text_query(message: Message):
    uid = message.from_user.id
    raw_text = (message.text or "").strip()

    if uid in USER_NOTE_WAIT:
        book_id, chapter, verse = USER_NOTE_WAIT.pop(uid)
        conn = get_db()
        conn.execute(
            """
            INSERT INTO user_notes (user_id, book_id, chapter, verse, note_text)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, book_id, chapter, verse) DO UPDATE SET note_text = excluded.note_text
            """,
            (uid, book_id, chapter, verse, raw_text[:1000]),
        )
        conn.commit()
        conn.close()
        text, kb = build_verse_card(uid, book_id, chapter, verse)
        await message.answer("✅ Заметка сохранена!\n\n" + text, reply_markup=kb)
        return

    m = re.match(r"^\s*([1-4]?\s*[А-Яа-яЁё]+)\.?\s+(\d+)\s*[:.,]\s*(\d+)(?:\s*[-–—]\s*(\d+))?\s*$", raw_text)
    if m:
        raw_book = m.group(1).replace(" ", "").lower()
        chapter = int(m.group(2))
        v_start = int(m.group(3))
        v_end = int(m.group(4)) if m.group(4) else None

        conn = get_db()
        books = conn.execute("SELECT id, name, short_name FROM books").fetchall()
        conn.close()

        found_id = None
        for b in books:
            if raw_book in (b["short_name"].lower(), b["name"].lower()) or b["name"].lower().startswith(raw_book):
                found_id = b["id"]
                break

        if found_id:
            if v_end and v_end != v_start:
                text, kb = build_range_card(uid, found_id, chapter, v_start, v_end)
            else:
                text, kb = build_verse_card(uid, found_id, chapter, v_start)
            await message.answer(text, reply_markup=kb)
            return

    if len(raw_text) < 3:
        await message.answer("Введите слово или фразу длиной от 3 символов (или ссылку вида <code>Ин 3:16-21</code>).")
        return

    USER_SEARCH[uid] = {"q": raw_text, "scope": "ALL"}
    text, kb = run_bible_search(raw_text, scope="ALL", page=0)
    await message.answer(text, reply_markup=kb)


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения")
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    asyncio.create_task(daily_scheduler_loop(bot))
    print("Бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

import asyncio
import html
import logging
import os
import re
import sqlite3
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

USER_TRANS: dict[int, str] = {}
USER_SEARCH: dict[int, str] = {}

# (slug для mhc/lop, номер книги на bible.by для mcdonald)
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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS comments_multi (
            source TEXT NOT NULL,
            book_id INTEGER NOT NULL,
            chapter INTEGER NOT NULL,
            verse INTEGER NOT NULL,
            comment_text TEXT NOT NULL,
            PRIMARY KEY (source, book_id, chapter, verse)
        )
    """)
    conn.commit()
    return conn


def main_menu_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📖 Читать Библию"), KeyboardButton(text="🔍 Поиск по слову")],
            [KeyboardButton(text="✨ Стих дня"), KeyboardButton(text="🔖 Мои закладки")],
            [KeyboardButton(text="🔄 Перевод: Синод / НРП")],
        ],
        resize_keyboard=True,
    )


def chunk_buttons(buttons: list[InlineKeyboardButton], cols: int) -> list[list[InlineKeyboardButton]]:
    return [buttons[i:i + cols] for i in range(0, len(buttons), cols)]


# --- ГЛАВНОЕ МЕНЮ ---

@router.message(CommandStart())
async def cmd_start(message: Message):
    USER_TRANS.setdefault(message.from_user.id, "synod")
    await message.answer(
        "Добро пожаловать в <b>Библейского помощника</b>!\n\n"
        "• Нажмите <b>📖 Читать Библию</b> для выбора книги и главы\n"
        "• Напишите ссылку (например: <code>Ин 3:16</code>), чтобы открыть конкретный стих\n"
        "• Или напишите <b>любое слово / фразу</b> (например: <code>вера</code> или <code>не бойся</code>) для поиска по всей Библии.",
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
    await message.answer(
        "Введите слово или фразу для поиска по всей Библии (от 3 символов).\n"
        "Например: <code>любовь</code> или <code>горчичное зерно</code>"
    )


# --- НАВИГАЦИЯ ПО КНИГАМ, ГЛАВАМ И СТИХАМ ---

@router.message(F.text == "📖 Читать Библию")
async def choose_testament(message: Message):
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


# --- КАРТОЧКА СТИХА С ПЕРЕЛИСТЫВАНИЕМ ПОДРЯД ---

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

    prev_v = conn.execute(
        """
        SELECT book_id, chapter, verse FROM verses
        WHERE (book_id < ?)
           OR (book_id = ? AND chapter < ?)
           OR (book_id = ? AND chapter = ? AND verse < ?)
        ORDER BY book_id DESC, chapter DESC, verse DESC
        LIMIT 1
        """,
        (book_id, book_id, chapter, book_id, chapter, verse),
    ).fetchone()

    next_v = conn.execute(
        """
        SELECT book_id, chapter, verse FROM verses
        WHERE (book_id > ?)
           OR (book_id = ? AND chapter > ?)
           OR (book_id = ? AND chapter = ? AND verse > ?)
        ORDER BY book_id ASC, chapter ASC, verse ASC
        LIMIT 1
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
    kb_rows = []
    if step_row:
        kb_rows.append(step_row)
    kb_rows.append([
        InlineKeyboardButton(text="💬 Толкование", callback_data=f"comm_menu:{book_id}:{chapter}:{verse}"),
        InlineKeyboardButton(text=bm_label, callback_data=f"bm_toggle:{book_id}:{chapter}:{verse}"),
    ])
    kb_rows.append([
        InlineKeyboardButton(text="⬅️ Вся глава", callback_data=f"chap:{book_id}:{chapter}"),
    ])

    return text, InlineKeyboardMarkup(inline_keyboard=kb_rows)


@router.callback_query(F.data.startswith("verse:"))
async def show_verse(callback: CallbackQuery):
    _, b, c, v = callback.data.split(":")
    text, kb = build_verse_card(callback.from_user.id, int(b), int(c), int(v))
    await callback.message.edit_text(text, reply_markup=kb)
# --- ПОИСК ПО СЛОВАМ И ФРАЗАМ ПО ВСЕЙ БИБЛИИ ---

def run_bible_search(query: str, page: int = 0, per_page: int = 8) -> tuple[str, InlineKeyboardMarkup]:
    q_clean = query.strip()
    q_lower = q_clean.lower()

    conn = get_db()
    rows = conn.execute(
        """
        SELECT v.book_id, v.chapter, v.verse, v.synod, v.nrt, b.short_name
        FROM verses v
        JOIN books b ON b.id = v.book_id
        ORDER BY v.book_id, v.chapter, v.verse
        """
    ).fetchall()
    conn.close()

    matches = []
    for r in rows:
        s_txt = r["synod"] or ""
        n_txt = r["nrt"] or ""
        if q_lower in s_txt.lower() or q_lower in n_txt.lower():
            matches.append(r)

    total = len(matches)
    if total == 0:
        return (
            f"По запросу <b>«{html.escape(q_clean)}»</b> ничего не найдено.\n"
            "Попробуйте изменить окончание слова (например, вместо <code>любви</code> введите <code>любов</code>).",
            InlineKeyboardMarkup(inline_keyboard=[]),
        )

    total_pages = (total - 1) // per_page + 1
    page = max(0, min(page, total_pages - 1))
    chunk = matches[page * per_page : (page + 1) * per_page]

    lines = [f"🔍 Поиск: <b>«{html.escape(q_clean)}»</b> (найдено: {total}, стр. {page + 1}/{total_pages})\n"]
    btns = []

    for r in chunk:
        ref = f"{r['short_name']} {r['chapter']}:{r['verse']}"
        src_txt = r["synod"] if q_lower in (r["synod"] or "").lower() else (r["nrt"] or "")
        snippet = src_txt if len(src_txt) <= 110 else src_txt[:107] + "..."
        lines.append(f"• <b>{ref}</b> — {html.escape(snippet)}")
        btns.append(
            InlineKeyboardButton(
                text=ref,
                callback_data=f"verse:{r['book_id']}:{r['chapter']}:{r['verse']}",
            )
        )

    kb_rows = chunk_buttons(btns, 4)

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"srch_page:{page - 1}"))
    if page < total_pages - 1:
        nav_row.append(InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"srch_page:{page + 1}"))
    if nav_row:
        kb_rows.append(nav_row)

    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


@router.callback_query(F.data.startswith("srch_page:"))
async def search_pagination(callback: CallbackQuery):
    page = int(callback.data.split(":")[1])
    query = USER_SEARCH.get(callback.from_user.id, "")
    if not query:
        await callback.answer("Поисковый запрос устарел. Отправьте слово заново.")
        return
    text, kb = run_bible_search(query, page=page)
    await callback.message.edit_text(text, reply_markup=kb)


# --- МЕНЮ И ЗАГРУЗКА ТОЛКОВАНИЙ (МАКДОНАЛЬД, МЭТЬЮ ГЕНРИ, ПРИМЕЧАНИЯ) ---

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

    if source == "mcd":
        url = f"{base}/mcdonald/{b_by_num}/{chapter}/"
        title = "📘 Комментарий Уильяма Макдональда"
    else:
        url = f"{base}/mhc/{slug}/{chapter}/"
        title = "📙 Толкование Мэтью Генри"

    extracted = ""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    async with aiohttp.ClientSession(headers=headers) as session:
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status == 200:
                    page_html = await resp.text()
                    soup = BeautifulSoup(page_html, "html.parser")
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


# --- ЗАКЛАДКИ ---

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


@router.message(F.text == "🔖 Мои закладки")
async def list_bookmarks(message: Message):
    uid = message.from_user.id
    conn = get_db()
    rows = conn.execute("""
        SELECT bm.book_id, bm.chapter, bm.verse, b.short_name
        FROM bookmarks bm
        JOIN books b ON b.id = bm.book_id
        WHERE bm.user_id = ?
        ORDER BY bm.created_at DESC
    """, (uid,)).fetchall()
    conn.close()

    if not rows:
        await message.answer("У вас пока нет закладок. Откройте любой стих и нажмите «🔖 В закладки».")
        return

    btns = [
        InlineKeyboardButton(
            text=f"{r['short_name']} {r['chapter']}:{r['verse']}",
            callback_data=f"verse:{r['book_id']}:{r['chapter']}:{r['verse']}",
        )
        for r in rows
    ]
    await message.answer("Ваши сохраненные стихи:", reply_markup=InlineKeyboardMarkup(inline_keyboard=chunk_buttons(btns, 3)))


# --- СТИХ ДНЯ ---

@router.message(F.text == "✨ Стих дня")
async def verse_of_the_day(message: Message):
    conn = get_db()
    row = conn.execute("SELECT book_id, chapter, verse FROM verses ORDER BY RANDOM() LIMIT 1").fetchone()
    conn.close()
    if not row:
        await message.answer("База пуста.")
        return
    text, kb = build_verse_card(message.from_user.id, row["book_id"], row["chapter"], row["verse"])
    await message.answer("✨ <b>Стих дня</b>\n\n" + text, reply_markup=kb)


# --- ОБРАБОТКА ТЕКСТА: ССЫЛКА НА СТИХ ("Ин 3:16") ИЛИ ПОИСК ПО СЛОВУ ---

@router.message(F.text)
async def handle_text_query(message: Message):
    raw_text = (message.text or "").strip()

    m = re.match(r"^\s*([1-4]?\s*[А-Яа-яЁё]+)\.?\s+(\d+)\s*[:.,]\s*(\d+)\s*$", raw_text)
    if m:
        raw_book = m.group(1).replace(" ", "").lower()
        chapter, verse = int(m.group(2)), int(m.group(3))

        conn = get_db()
        books = conn.execute("SELECT id, name, short_name FROM books").fetchall()
        conn.close()

        found_id = None
        for b in books:
            if raw_book in (b["short_name"].lower(), b["name"].lower()) or b["name"].lower().startswith(raw_book):
                found_id = b["id"]
                break

        if found_id:
            text, kb = build_verse_card(message.from_user.id, found_id, chapter, verse)
            await message.answer(text, reply_markup=kb)
            return

    if len(raw_text) < 3:
        await message.answer("Введите слово или фразу длиной от 3 символов (или ссылку вида <code>Ин 3:16</code>).")
        return

    USER_SEARCH[message.from_user.id] = raw_text
    text, kb = run_bible_search(raw_text, page=0)
    await message.answer(text, reply_markup=kb)


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения")
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    print("Бот запущен!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

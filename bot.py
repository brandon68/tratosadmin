import html
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application


def env_str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def normalize_chat_id(raw: str) -> int | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.startswith("100") and not cleaned.startswith("-"):
        cleaned = f"-{cleaned}"
    try:
        return int(cleaned)
    except ValueError:
        return None


BOT_TOKEN = env_str("TELEGRAM_BOT_TOKEN")
WEBHOOK_DOMAIN = env_str("RAILWAY_PUBLIC_DOMAIN").removeprefix("https://").removeprefix("http://")
WEBHOOK_SECRET = env_str("WEBHOOK_SECRET") or "change_me_secret"
ALLOWED_CHAT_ID = normalize_chat_id(env_str("ALLOWED_CHAT_ID"))
DEAL_ROOM_INVITE_LINK = env_str("DEAL_ROOM_INVITE_LINK")
PORT = int(env_str("PORT", "8080"))
DB_PATH = env_str("DB_PATH", "/app/data/tratos.db")

DEFAULT_ADMINS = [
    {"id": 5504611412, "name": "Juan Perez", "username": "juanper33z"},
]


def load_admins() -> list[dict[str, Any]]:
    raw = env_str("ADMIN_IDS_JSON")
    if not raw:
        return DEFAULT_ADMINS
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list) and parsed:
            return parsed
    except json.JSONDecodeError:
        pass
    return DEFAULT_ADMINS


ADMINS = load_admins()
ADMIN_IDS = {int(a["id"]) for a in ADMINS if a.get("id")}

INVITE_LINK_RE = re.compile(r"https?://(?:t\.me|telegram\.me|telegram\.dog)/\S+", re.IGNORECASE)


class DealStates(StatesGroup):
    waiting_counterparty = State()
    waiting_amount = State()
    waiting_room_link = State()
    waiting_rating_note = State()


def calculate_fee(amount: int) -> tuple[int, str]:
    """Calcula la comisión según la tabla: $1-599 -> $30, $600-999 -> $50, >= $1000 -> 5%."""
    if amount < 600:
        return 30, "Comisión fija"
    if amount < 1000:
        return 50, "Comisión fija"
    fee = round(amount * 0.05)
    return fee, "Comisión (5%)"


def extract_invite_link(text: str) -> str | None:
    match = INVITE_LINK_RE.search((text or "").strip())
    return match.group(0).rstrip(">).,") if match else None


def init_db() -> None:
    db_file = Path(DB_PATH)
    if db_file.parent and str(db_file.parent) != ".":
        db_file.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS deals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                creator_id INTEGER NOT NULL,
                creator_username TEXT,
                role TEXT NOT NULL,
                counterparty TEXT NOT NULL,
                counterparty_id INTEGER,
                admin_id INTEGER NOT NULL,
                admin_name TEXT NOT NULL,
                amount_mxn INTEGER NOT NULL DEFAULT 0,
                fee_mxn INTEGER NOT NULL DEFAULT 0,
                total_mxn INTEGER NOT NULL DEFAULT 0,
                amount TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDIENTE',
                room_invite_link TEXT,
                outcome_note TEXT,
                closed_by_id INTEGER,
                room_chat_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                closed_at TIMESTAMP
            )
            """
        )
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(deals)").fetchall()
        }
        migrations = {
            "counterparty_id": "ALTER TABLE deals ADD COLUMN counterparty_id INTEGER",
            "amount_mxn": "ALTER TABLE deals ADD COLUMN amount_mxn INTEGER NOT NULL DEFAULT 0",
            "fee_mxn": "ALTER TABLE deals ADD COLUMN fee_mxn INTEGER NOT NULL DEFAULT 0",
            "total_mxn": "ALTER TABLE deals ADD COLUMN total_mxn INTEGER NOT NULL DEFAULT 0",
            "room_invite_link": "ALTER TABLE deals ADD COLUMN room_invite_link TEXT",
            "outcome_note": "ALTER TABLE deals ADD COLUMN outcome_note TEXT",
            "closed_by_id": "ALTER TABLE deals ADD COLUMN closed_by_id INTEGER",
            "room_chat_id": "ALTER TABLE deals ADD COLUMN room_chat_id INTEGER",
            "closed_at": "ALTER TABLE deals ADD COLUMN closed_at TIMESTAMP",
        }
        for col, sql in migrations.items():
            if col not in existing_cols:
                conn.execute(sql)
        conn.commit()


def register_user(user) -> None:
    if not user:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, username, full_name, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user.id, (user.username or "").lower(), user.full_name or ""),
        )
        conn.commit()


def find_user_by_handle(handle: str) -> int | None:
    clean = handle.strip().lstrip("@").lower()
    if clean.isdigit():
        return int(clean)
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT user_id FROM users WHERE username = ? LIMIT 1",
            (clean,),
        ).fetchone()
    return int(row[0]) if row else None


def is_admin_user(user_id: int | None) -> bool:
    return user_id is not None and user_id in ADMIN_IDS


def is_private_chat(chat_type: str) -> bool:
    return chat_type == "private"


def is_group_allowed(message: Message) -> bool:
    if message.chat.type == "private":
        return True
    return ALLOWED_CHAT_ID is not None and message.chat.id == ALLOWED_CHAT_ID


def sticky_start_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🚀 Iniciar")]],
        resize_keyboard=True,
        is_persistent=True,
    )


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🤝 Crear trato", callback_data="deal:new")],
            [InlineKeyboardButton(text="🛡️ Administradores", callback_data="admins:list")],
            [InlineKeyboardButton(text="📋 Mis tratos", callback_data="deals:mine")],
        ]
    )


def admins_kb(prefix: str = "admins:info") -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, admin in enumerate(ADMINS):
        label = admin.get("name") or f"Admin {idx + 1}"
        rows.append([InlineKeyboardButton(text=f"🛡️ {label}", callback_data=f"{prefix}:{idx}")])
    rows.append([InlineKeyboardButton(text="⬅️ Volver", callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def role_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🛒 Soy comprador", callback_data="deal:role:buyer")],
            [InlineKeyboardButton(text="🏷️ Soy vendedor", callback_data="deal:role:seller")],
            [InlineKeyboardButton(text="🏠 Menú principal", callback_data="menu:main")],
        ]
    )


def counterparty_kb(role: str) -> InlineKeyboardMarkup:
    target = "vendedor" if role == "buyer" else "comprador"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🔎 Buscar {target}",
                    switch_inline_query_current_chat="",
                )
            ],
            [InlineKeyboardButton(text="❌ Cancelar", callback_data="menu:main")],
            [InlineKeyboardButton(text="🏠 Menú principal", callback_data="menu:main")],
        ]
    )


def amount_prompt_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Cancelar", callback_data="menu:main")],
            [InlineKeyboardButton(text="🏠 Menú principal", callback_data="menu:main")],
        ]
    )


def confirm_amount_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Confirmar y enviar trato", callback_data="deal:confirm")],
            [InlineKeyboardButton(text="✏️ Corregir monto", callback_data="deal:edit_amount")],
            [InlineKeyboardButton(text="❌ Cancelar y volver", callback_data="menu:main")],
        ]
    )


def sent_deal_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔎 Ver solicitud", callback_data=f"deal:view:{deal_id}")],
            [InlineKeyboardButton(text="📋 Mis tratos", callback_data="deals:mine")],
            [InlineKeyboardButton(text="🏠 Menú principal", callback_data="menu:main")],
        ]
    )


def admin_decision_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Aceptar trato", callback_data=f"admin:accept:{deal_id}"),
                InlineKeyboardButton(text="❌ Rechazar trato", callback_data=f"admin:reject:{deal_id}"),
            ],
        ]
    )


def cancel_link_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Cancelar envío de link", callback_data=f"admin:cancel_link:{deal_id}")],
        ]
    )


def ready_room_kb(
    deal_id: int,
    role: str,
    room_link: str,
    bot_username: str,
    include_share: bool = True,
) -> InlineKeyboardMarkup:
  target = "vendedor" if role == "buyer" else "comprador"
  bot_mention = f"@{bot_username}" if bot_username else "el bot"
  share_text = quote(
      f"Únete al trato #{deal_id} aquí:\n\n"
      f"Te recomiendo también registrarte en {bot_mention} "
      "para facilitar futuros tratos y que el bot te avise en automático."
  )
  share_url = f"https://t.me/share/url?url={quote(room_link)}&text={share_text}"

  rows: list[list[InlineKeyboardButton]] = [
      [InlineKeyboardButton(text="🟢 Unirme al grupo", url=room_link)],
  ]
  if include_share:
    rows.append([
        InlineKeyboardButton(
            text=f"📤 Compartir link al {target}", url=share_url
        )
    ])
  rows.append([
      InlineKeyboardButton(text="🏠 Menú principal", callback_data="menu:main")
  ])
  return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_room_kb(deal_id: int, role: str, room_link: str, bot_username: str) -> InlineKeyboardMarkup:
    kb = ready_room_kb(deal_id, role, room_link, bot_username, include_share=True)
    kb.inline_keyboard.insert(
        0,
        [InlineKeyboardButton(text="⭐ Calificar trato", callback_data=f"deal:rate:{deal_id}")],
    )
    return kb


def rate_deal_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👍 Bueno", callback_data=f"deal:rate_set:{deal_id}:BUENO"),
                InlineKeyboardButton(text="👎 Malo", callback_data=f"deal:rate_set:{deal_id}:MAL"),
            ],
            [InlineKeyboardButton(text="🏠 Menú principal", callback_data="menu:main")],
        ]
    )


def rating_note_kb(deal_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏭️ Omitir nota", callback_data=f"deal:rate_skip:{deal_id}")],
        ]
    )


def fee_table_text() -> str:
    return (
        "💲 <b>Tabla de cobros del administrador seleccionado</b>\n\n"
        "• $1–599 → <b>$30</b>\n"
        "• $600–999 → <b>$50</b>\n"
        "• Desde $1,000 → <b>5%</b>\n\n"
        "✍️ <b>Ingresa el monto del trato en pesos enteros</b> (ejemplo: <code>4000</code>).\n"
        "<i>La comisión indicada se sumará al monto de tu trato.</i>"
    )


def parse_deal_command(text: str) -> tuple[int | None, str]:
    parts = (text or "").split(maxsplit=2)
    if len(parts) < 2:
        return None, ""
    raw_id = parts[1].lstrip("#").strip()
    if not raw_id.isdigit():
        return None, ""
    note = parts[2].strip() if len(parts) >= 3 else ""
    return int(raw_id), note


async def close_deal(
    message: Message,
    outcome: str,
    command_name: str,
) -> None:
    if not message.from_user or not is_admin_user(message.from_user.id):
        return
    if not is_group_allowed(message):
        return

    deal_id, note = parse_deal_command(message.text or "")
    if deal_id is None:
        await message.answer(f"⚠️ Uso: /{command_name} <id_trato> [motivo o comentario]")
        return

    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT id, status, creator_username, counterparty, amount FROM deals WHERE id = ?",
            (deal_id,),
        ).fetchone()
        if not row:
            await message.answer(f"⚠️ No existe el trato #{deal_id}.")
            return

        conn.execute(
            """
            UPDATE deals
            SET status = ?, outcome_note = ?, closed_by_id = ?, closed_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (outcome, note or None, message.from_user.id, deal_id),
        )
        conn.commit()

    _, _, creator_u, counterparty, amount = row
    badge = "👍" if outcome == "BUENO" else "👎"
    note_line = f"\n• 📝 Nota: {html.escape(note)}" if note else ""
    await message.answer(
        f"{badge} <b>Trato #{deal_id} cerrado como {outcome}</b>\n"
        f"• 👥 Partes: {html.escape(str(creator_u))} ↔ {html.escape(str(counterparty))}\n"
        f"• 💰 Monto: {html.escape(str(amount))}"
        f"{note_line}",
        parse_mode="HTML",
    )


dp = Dispatcher(storage=MemoryStorage())


@dp.message(Command("info"))
async def cmd_info(message: Message) -> None:
    if not is_group_allowed(message):
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("ℹ️ Uso: /info @usuario")
        return

    target = parts[1].strip()
    target_clean = target.lstrip("@").lower()
    target_safe = html.escape(target)

    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT id, counterparty, creator_username, amount, admin_name, status, outcome_note
            FROM deals
            WHERE LOWER(REPLACE(COALESCE(creator_username, ''), '@', '')) = ?
               OR LOWER(REPLACE(COALESCE(counterparty, ''), '@', '')) = ?
            ORDER BY id DESC
            """,
            (target_clean, target_clean),
        ).fetchall()

    if not rows:
        await message.answer(
            f"📊 <b>Historial de {target_safe}</b>\n📭 Sin tratos registrados todavía.",
            parse_mode="HTML",
        )
        return

    buenos = sum(1 for r in rows if r[5] == "BUENO")
    malos = sum(1 for r in rows if r[5] == "MAL")
    pendientes = sum(
        1 for r in rows if r[5] in ("PENDIENTE_ADMIN", "ESPERANDO_LINK_GRUPO", "PENDIENTE", "ACEPTADO")
    )

    lines = [
        f"📊 <b>Historial de {target_safe}</b>",
        f"Total: <b>{len(rows)}</b> | 👍 Buenos: <b>{buenos}</b> | 👎 Malos: <b>{malos}</b> | ⏳ Activos: <b>{pendientes}</b>\n",
    ]
    for deal_id, counterparty, creator_username, amount, admin_name, status, note in rows[:10]:
        note_txt = f" (📝 {html.escape(str(note))})" if note else ""
        lines.append(
            f"• <b>#{deal_id}</b> | {html.escape(str(amount))} | "
            f"<b>{html.escape(str(status))}</b>{note_txt}"
        )

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("bueno"))
async def cmd_bueno(message: Message) -> None:
    await close_deal(message, "BUENO", "bueno")


@dp.message(Command("mal"))
async def cmd_mal(message: Message) -> None:
    await close_deal(message, "MAL", "mal")


@dp.message(Command("vincular"))
async def cmd_vincular(message: Message) -> None:
    if not message.from_user or not is_admin_user(message.from_user.id):
        return
    if message.chat.type == "private":
        await message.answer("ℹ️ Usa /vincular <id_trato> dentro del grupo del trato.")
        return

    deal_id, _ = parse_deal_command(message.text or "")
    if deal_id is None:
        await message.answer("ℹ️ Uso: /vincular <id_trato>")
        return

    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "UPDATE deals SET room_chat_id = ? WHERE id = ?",
            (message.chat.id, deal_id),
        )
        conn.commit()
    if cur.rowcount == 0:
        await message.answer(f"⚠️ No existe el trato #{deal_id}.")
    else:
        await message.answer(f"🔗 Grupo vinculado al trato #{deal_id}.")


@dp.message(Command("pendientes"))
async def cmd_pendientes(message: Message) -> None:
    if not message.from_user or not is_admin_user(message.from_user.id):
        return
    if not is_group_allowed(message):
        return

    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT id, creator_username, counterparty, amount, status
            FROM deals
            WHERE status IN ('PENDIENTE_ADMIN', 'ESPERANDO_LINK_GRUPO', 'PENDIENTE', 'ACEPTADO')
            ORDER BY id DESC
            LIMIT 15
            """
        ).fetchall()

    if not rows:
        await message.answer("✅ No hay tratos pendientes.")
        return

    lines = ["⏳ <b>Tratos pendientes</b>"]
    for deal_id, creator_u, counterparty, amount, status in rows:
        lines.append(
            f"• #{deal_id}: {html.escape(str(creator_u))} ↔ {html.escape(str(counterparty))} "
            f"({html.escape(str(amount))}) [{html.escape(str(status))}]"
        )
    lines.append("\n💡 Cierra con /bueno <id> [nota] o /mal <id> [nota]")
    await message.answer("\n".join(lines), parse_mode="HTML")


async def run_start_flow(message: Message, state: FSMContext, bot: Bot, raw_arg: str = "") -> None:
    if not is_private_chat(message.chat.type):
        return
    register_user(message.from_user)
    await state.clear()

    if raw_arg.startswith("trato_"):
        raw_id = raw_arg.replace("trato_", "").strip()
        if raw_id.isdigit():
            deal_id = int(raw_id)
            with sqlite3.connect(DB_PATH) as conn:
                row = conn.execute(
                    "SELECT id, creator_id, role, counterparty, room_invite_link, status FROM deals WHERE id = ?",
                    (deal_id,),
                ).fetchone()
                if row and message.from_user and message.from_user.id != row[1]:
                    conn.execute(
                        "UPDATE deals SET counterparty_id = ? WHERE id = ?",
                        (message.from_user.id, deal_id),
                    )
                    conn.commit()
                    room_link = row[4] or DEAL_ROOM_INVITE_LINK
                    if room_link:
                        me = await bot.get_me()
                        kb = ready_room_kb(deal_id, row[2], room_link, me.username or "", include_share=False)
                        await message.answer(
                            f"🟢 <b>Trato #{deal_id} · El grupo ya está listo; entra para continuar.</b>",
                            reply_markup=kb,
                            parse_mode="HTML",
                        )
                    else:
                        await message.answer(
                            f"⏳ <b>Trato #{deal_id}</b>\n"
                            "Ya quedaste registrado como contraparte. El administrador aún está preparando el enlace del grupo.",
                            reply_markup=sticky_start_kb(),
                            parse_mode="HTML",
                        )
                    return

    text = (
        "🛡️ <b>GRUPO TRATOS</b>\n"
        "Registro y mediación de tratos con administradores.\n"
        "Selecciona una opción:"
    )
    await message.answer(text, reply_markup=sticky_start_kb(), parse_mode="HTML")
    await message.answer("👇 <b>Menú principal</b>", reply_markup=main_menu_kb(), parse_mode="HTML")


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, bot: Bot) -> None:
    parts = (message.text or "").split(maxsplit=1)
    raw_arg = parts[1].strip() if len(parts) == 2 else ""
    await run_start_flow(message, state, bot, raw_arg=raw_arg)


@dp.message(F.text.in_({"🚀 Iniciar", "Iniciar", "iniciar"}))
async def msg_sticky_start(message: Message, state: FSMContext, bot: Bot) -> None:
    if not is_private_chat(message.chat.type):
        return
    await run_start_flow(message, state, bot, raw_arg="")


@dp.callback_query(F.data == "menu:main")
async def cb_main_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    await state.clear()
    await callback.message.edit_text(
        "🛡️ <b>GRUPO TRATOS</b>\nSelecciona una opción:",
        reply_markup=main_menu_kb(),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data == "admins:list")
async def cb_admins_list(callback: CallbackQuery) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    lines = ["🛡️ <b>Administradores disponibles</b>"]
    for admin in ADMINS:
        uname = f" (@{admin['username']})" if admin.get("username") else ""
        lines.append(f"• {html.escape(str(admin.get('name', 'Admin')))}{html.escape(uname)}")
    await callback.message.edit_text(
        "\n".join(lines),
        reply_markup=admins_kb(prefix="admins:info"),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("admins:info:"))
async def cb_admin_info(callback: CallbackQuery) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    idx = int(callback.data.split(":")[-1])
    admin = ADMINS[idx] if 0 <= idx < len(ADMINS) else {}
    uname = f"@{admin['username']}" if admin.get("username") else "Sin @usuario"
    await callback.message.edit_text(
        f"🛡️ <b>Administrador:</b> {html.escape(str(admin.get('name', 'Admin')))}\n"
        f"👤 <b>Usuario:</b> {html.escape(uname)}",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⬅️ Volver", callback_data="admins:list")]]
        ),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data == "deal:new")
async def cb_deal_new(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    await state.clear()
    await callback.message.edit_text(
        "🤝 ¿Eres comprador o vendedor en este trato?",
        reply_markup=role_kb(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("deal:role:"))
async def cb_deal_role(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    role = callback.data.split(":")[-1]
    target = "vendedor" if role == "buyer" else "comprador"
    await state.set_state(DealStates.waiting_counterparty)
    await state.update_data(role=role)
    await callback.message.edit_text(
        f"👤 ¿A quién quieres agregar como {target}? Envía su @usuario o ID.",
        reply_markup=counterparty_kb(role),
    )
    await callback.answer()


@dp.message(DealStates.waiting_counterparty)
async def msg_counterparty(message: Message, state: FSMContext) -> None:
    if not is_private_chat(message.chat.type) or not message.text:
        return
    await state.update_data(counterparty=message.text.strip())
    await message.answer(
        "🛡️ Selecciona al administrador del trato:",
        reply_markup=admins_kb(prefix="deal:admin"),
    )


@dp.callback_query(F.data.startswith("deal:admin:"))
async def cb_deal_admin(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    idx = int(callback.data.split(":")[-1])
    admin = ADMINS[idx] if 0 <= idx < len(ADMINS) else {"id": 5504611412, "name": "Juan Perez"}
    await state.update_data(admin_id=int(admin.get("id", 0)), admin_name=str(admin.get("name", "Admin")))
    await state.set_state(DealStates.waiting_amount)
    await callback.message.edit_text(
        fee_table_text(),
        reply_markup=amount_prompt_kb(),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data == "deal:edit_amount")
async def cb_deal_edit_amount(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    await state.set_state(DealStates.waiting_amount)
    await callback.message.edit_text(
        fee_table_text(),
        reply_markup=amount_prompt_kb(),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(DealStates.waiting_amount)
async def msg_amount(message: Message, state: FSMContext) -> None:
    if not is_private_chat(message.chat.type) or not message.text:
        return
    raw = message.text.strip().replace("$", "").replace(",", "")
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("⚠️ Ingresa solo el monto en pesos enteros positivos (ejemplo: 4000).")
        return

    amount_mxn = int(raw)
    fee_mxn, fee_label = calculate_fee(amount_mxn)
    total_mxn = amount_mxn + fee_mxn
    await state.update_data(
        amount_mxn=amount_mxn,
        fee_mxn=fee_mxn,
        total_mxn=total_mxn,
        fee_label=fee_label,
    )
    await message.answer(
        f"💲 <b>Revisa el monto antes de enviar el trato.</b>\n\n"
        f"• <b>Importe del trato:</b> ${amount_mxn:,} MXN\n"
        f"• <b>{fee_label}:</b> +${fee_mxn:,} MXN\n"
        f"• <b>Total a transferir:</b> ${total_mxn:,} MXN",
        reply_markup=confirm_amount_kb(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "deal:confirm")
async def cb_deal_confirm(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    data = await state.get_data()
    if "amount_mxn" not in data:
        await callback.answer("Primero ingresa el monto.", show_alert=True)
        return

    role = data.get("role", "buyer")
    counterparty = str(data.get("counterparty", "N/A"))
    admin_id = int(data.get("admin_id", 5504611412))
    admin_name = str(data.get("admin_name", "Juan Perez"))
    amount_mxn = int(data["amount_mxn"])
    fee_mxn = int(data["fee_mxn"])
    total_mxn = int(data["total_mxn"])
    fee_label = str(data.get("fee_label", "Comisión fija"))
    amount_str = f"${amount_mxn:,} MXN (Total ${total_mxn:,} MXN)"
    user = callback.from_user
    creator_label = user.username or user.full_name

    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO deals (
                chat_id, creator_id, creator_username, role,
                counterparty, admin_id, admin_name,
                amount_mxn, fee_mxn, total_mxn, amount, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDIENTE_ADMIN')
            """,
            (
                callback.message.chat.id,
                user.id,
                creator_label,
                role,
                counterparty,
                admin_id,
                admin_name,
                amount_mxn,
                fee_mxn,
                total_mxn,
                amount_str,
            ),
        )
        deal_id = cur.lastrowid
        conn.commit()

    await state.clear()

    await callback.message.edit_text(
        f"💲 <b>Trato #{deal_id} · Solicitud enviada al administrador ({html.escape(admin_name)}).</b> "
        f"Te avisaré cuando la acepte y prepare el grupo. Puedes verla en 📋 <b>Mis tratos</b>.\n\n"
        f"• <b>Importe del trato:</b> ${amount_mxn:,} MXN\n"
        f"• <b>{fee_label}:</b> +${fee_mxn:,} MXN\n"
        f"• <b>Total a transferir:</b> ${total_mxn:,} MXN",
        reply_markup=sent_deal_kb(deal_id),
        parse_mode="HTML",
    )

    role_txt = "Comprador" if role == "buyer" else "Vendedor"
    try:
        await bot.send_message(
            chat_id=admin_id,
            text=(
                f"🔔 <b>Nueva solicitud de trato #{deal_id}</b>\n\n"
                f"• <b>Solicitante:</b> {html.escape(str(creator_label))} ({role_txt})\n"
                f"• <b>Contraparte:</b> {html.escape(counterparty)}\n"
                f"• <b>Importe:</b> ${amount_mxn:,} MXN\n"
                f"• <b>{fee_label}:</b> +${fee_mxn:,} MXN\n"
                f"• <b>Total a transferir:</b> ${total_mxn:,} MXN"
            ),
            reply_markup=admin_decision_kb(deal_id),
            parse_mode="HTML",
        )
    except Exception:
        await callback.message.answer(
            f"⚠️ No se pudo notificar al administrador ({html.escape(admin_name)}). "
            "Asegúrate de que haya iniciado el bot en privado.",
            parse_mode="HTML",
        )

    await callback.answer()


@dp.callback_query(F.data.startswith("admin:accept:"))
async def cb_admin_accept(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin_user(callback.from_user.id):
        await callback.answer("Solo el administrador puede aceptar tratos.", show_alert=True)
        return

    deal_id = int(callback.data.split(":")[-1])
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT id, creator_id, role, counterparty, status FROM deals WHERE id = ?",
            (deal_id,),
        ).fetchone()
        if not row:
            await callback.answer("Trato no encontrado.", show_alert=True)
            return
        if row[4] not in ("PENDIENTE_ADMIN", "PENDIENTE", "ESPERANDO_LINK_GRUPO"):
            await callback.answer(f"Este trato ya está en estado {row[4]}.")
            return
        conn.execute(
            "UPDATE deals SET status = 'ESPERANDO_LINK_GRUPO' WHERE id = ?",
            (deal_id,),
        )
        conn.commit()

    _, creator_id, role, counterparty, _ = row
    await state.set_state(DealStates.waiting_room_link)
    await state.update_data(pending_deal_id=deal_id)

    prompt = (
        f"✅ <b>Trato #{deal_id} aceptado.</b>\n"
        f"• 👥 Partes: {html.escape(str(counterparty))}\n\n"
        "🔗 Crea el grupo y <b>envíame aquí el enlace de invitación</b> (ej. <code>https://t.me/+...</code>).\n"
        "⏳ Hasta que envíes el link no avisaré al comprador ni al vendedor."
    )
    if callback.message and is_private_chat(callback.message.chat.type):
        await callback.message.edit_text(
            prompt,
            reply_markup=cancel_link_kb(deal_id),
            parse_mode="HTML",
        )
    else:
        await callback.message.answer(
            prompt,
            reply_markup=cancel_link_kb(deal_id),
            parse_mode="HTML",
        )
    await callback.answer("Envía el enlace del grupo")


@dp.callback_query(F.data.startswith("admin:cancel_link:"))
async def cb_admin_cancel_link(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin_user(callback.from_user.id):
        await callback.answer("Solo el administrador puede cancelar.", show_alert=True)
        return
    deal_id = int(callback.data.split(":")[-1])
    data = await state.get_data()
    if data.get("pending_deal_id") == deal_id:
        await state.clear()
    if callback.message:
        await callback.message.edit_text(
            f"⏸️ <b>Trato #{deal_id}</b> · Envío de enlace pausado. "
            "Cuando quieras enviarlo, usa /pendientes o vuelve a aceptar.",
            parse_mode="HTML",
        )
    await callback.answer("Cancelado")


@dp.message(DealStates.waiting_room_link)
async def msg_room_link(message: Message, state: FSMContext, bot: Bot) -> None:
    if not message.from_user or not is_admin_user(message.from_user.id):
        return
    if not is_private_chat(message.chat.type) or not message.text:
        return

    data = await state.get_data()
    deal_id = data.get("pending_deal_id")
    if not deal_id:
        await state.clear()
        return

    room_link = extract_invite_link(message.text)
    if not room_link:
        await message.answer(
            "⚠️ Envía un enlace válido de Telegram (ejemplo: <code>https://t.me/+abcdef...</code>).",
            parse_mode="HTML",
        )
        return

    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT id, creator_id, role, counterparty, counterparty_id FROM deals WHERE id = ?",
            (deal_id,),
        ).fetchone()
        if not row:
            await state.clear()
            await message.answer(f"⚠️ No se encontró el trato #{deal_id}.")
            return
        conn.execute(
            "UPDATE deals SET room_invite_link = ?, status = 'ACEPTADO' WHERE id = ?",
            (room_link, deal_id),
        )
        conn.commit()

    _, creator_id, role, counterparty, saved_cp_id = row
    await state.clear()

    me = await bot.get_me()
    bot_username = me.username or ""
    creator_kb = ready_room_kb(deal_id, role, room_link, bot_username, include_share=True)
    cp_kb = ready_room_kb(deal_id, role, room_link, bot_username, include_share=False)
    admin_kb = admin_room_kb(deal_id, role, room_link, bot_username)

    cp_id = saved_cp_id or find_user_by_handle(str(counterparty))
    sent_to_cp = False
    if cp_id and cp_id != creator_id:
        try:
            await bot.send_message(
                chat_id=cp_id,
                text=(
                    f"🟢 <b>Trato #{deal_id} · El grupo ya está listo; entra para continuar.</b>"
                ),
                reply_markup=cp_kb,
                parse_mode="HTML",
            )
            sent_to_cp = True
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute(
                    "UPDATE deals SET counterparty_id = ? WHERE id = ?",
                    (cp_id, deal_id),
                )
                conn.commit()
        except Exception:
            sent_to_cp = False

    target = "vendedor" if role == "buyer" else "comprador"
    if sent_to_cp:
        cp_notice = (
            f"✅ <b>Contraparte registrada:</b> {html.escape(str(counterparty))} está registrado en el bot "
            "y ya le envié el enlace del grupo."
        )
    else:
        cp_notice = (
            f"⚠️ <b>Contraparte no registrada o sin chat activo:</b> {html.escape(str(counterparty))} "
            f"no recibió mensaje automático. Compártele tú el enlace del {target} con los botones de abajo."
        )

    try:
        await bot.send_message(
            chat_id=creator_id,
            text=(
                f"🟢 <b>Trato #{deal_id} · El grupo ya está listo; entra para continuar.</b>\n\n"
                f"{cp_notice}"
            ),
            reply_markup=creator_kb,
            parse_mode="HTML",
        )
        sent_to_creator = True
    except Exception:
        sent_to_creator = False

    await message.answer(
        f"✅ <b>Enlace guardado para el trato #{deal_id}.</b>\n"
        f"• 👤 Creador notificado: {'Sí' if sent_to_creator else 'No (no inició el bot)'}\n"
        f"• 👥 Contraparte ({html.escape(str(counterparty))}) notificada: {'Sí' if sent_to_cp else 'No (compártele el link)'}",
        reply_markup=admin_kb,
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("deal:rate:"))
async def cb_deal_rate(callback: CallbackQuery) -> None:
    if not callback.from_user or not is_admin_user(callback.from_user.id):
        await callback.answer("Solo el administrador puede calificar este trato.", show_alert=True)
        return
    deal_id = int(callback.data.split(":")[-1])
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT id, creator_username, counterparty, amount, status FROM deals WHERE id = ?",
            (deal_id,),
        ).fetchone()
    if not row:
        await callback.answer("Trato no encontrado.", show_alert=True)
        return

    _, creator_u, counterparty, amount, status = row
    text = (
        f"⭐ <b>Calificar Trato #{deal_id}</b>\n"
        f"• 👥 Partes: {html.escape(str(creator_u))} ↔ {html.escape(str(counterparty))}\n"
        f"• 💰 Monto: {html.escape(str(amount))}\n"
        f"• 📌 Estado actual: <b>{html.escape(str(status))}</b>\n\n"
        "Elige cómo cerró este trato:"
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=rate_deal_kb(deal_id), parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data.startswith("deal:rate_set:"))
async def cb_deal_rate_set(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin_user(callback.from_user.id):
        await callback.answer("Solo el administrador puede calificar este trato.", show_alert=True)
        return
    _, _, raw_id, outcome = callback.data.split(":")
    deal_id = int(raw_id)
    outcome = "BUENO" if outcome == "BUENO" else "MAL"

    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            UPDATE deals
            SET status = ?, closed_by_id = ?, closed_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (outcome, callback.from_user.id, deal_id),
        )
        conn.commit()
    if cur.rowcount == 0:
        await callback.answer("Trato no encontrado.", show_alert=True)
        return

    await state.set_state(DealStates.waiting_rating_note)
    await state.update_data(rating_deal_id=deal_id, rating_outcome=outcome)

    badge = "👍" if outcome == "BUENO" else "👎"
    if callback.message:
        await callback.message.edit_text(
            f"{badge} <b>Trato #{deal_id} marcado como {outcome}.</b>\n"
            "📝 Escribe una nota corta para el historial (ej. <i>entrega ok</i>) o pulsa <b>⏭️ Omitir nota</b>.",
            reply_markup=rating_note_kb(deal_id),
            parse_mode="HTML",
        )
    await callback.answer("Calificación guardada")


@dp.callback_query(F.data.startswith("deal:rate_skip:"))
async def cb_deal_rate_skip(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not is_admin_user(callback.from_user.id):
        await callback.answer()
        return
    deal_id = int(callback.data.split(":")[-1])
    await state.clear()
    if callback.message:
        await callback.message.edit_text(
            f"📌 <b>Trato #{deal_id} guardado en el historial sin nota.</b>",
            reply_markup=main_menu_kb(),
            parse_mode="HTML",
        )
    await callback.answer()


@dp.message(DealStates.waiting_rating_note)
async def msg_rating_note(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin_user(message.from_user.id):
        return
    if not is_private_chat(message.chat.type) or not message.text:
        return
    data = await state.get_data()
    deal_id = data.get("rating_deal_id")
    outcome = data.get("rating_outcome", "BUENO")
    note = message.text.strip()
    await state.clear()

    if not deal_id:
        return

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE deals SET outcome_note = ? WHERE id = ?",
            (note, int(deal_id)),
        )
        conn.commit()

    badge = "👍" if outcome == "BUENO" else "👎"
    await message.answer(
        f"{badge} <b>Trato #{deal_id} ({outcome}) actualizado en el historial.</b>\n"
        f"📝 Nota: {html.escape(note)}",
        reply_markup=main_menu_kb(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("admin:reject:"))
async def cb_admin_reject(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not callback.from_user or not is_admin_user(callback.from_user.id):
        await callback.answer("Solo el administrador puede rechazar tratos.", show_alert=True)
        return

    deal_id = int(callback.data.split(":")[-1])
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT id, creator_id, status FROM deals WHERE id = ?",
            (deal_id,),
        ).fetchone()
        if not row:
            await callback.answer("Trato no encontrado.", show_alert=True)
            return
        if row[2] not in ("PENDIENTE_ADMIN", "PENDIENTE", "ESPERANDO_LINK_GRUPO"):
            await callback.answer(f"Este trato ya está en estado {row[2]}.")
            return
        conn.execute(
            "UPDATE deals SET status = 'RECHAZADO' WHERE id = ?",
            (deal_id,),
        )
        conn.commit()

    data = await state.get_data()
    if data.get("pending_deal_id") == deal_id:
        await state.clear()

    _, creator_id, _ = row
    if callback.message:
        await callback.message.edit_text(f"❌ <b>Trato #{deal_id} rechazado.</b>", parse_mode="HTML")

    try:
        await bot.send_message(
            chat_id=creator_id,
            text=(
                f"❌ <b>Trato #{deal_id} rechazado por el administrador.</b>\n"
                "Puedes verificar los datos e intentarlo de nuevo."
            ),
            parse_mode="HTML",
        )
    except Exception:
        pass

    await callback.answer("Trato rechazado")


@dp.callback_query(F.data.startswith("deal:view:"))
async def cb_deal_view(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    deal_id = int(callback.data.split(":")[-1])
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT id, role, counterparty, counterparty_id, status, room_invite_link FROM deals WHERE id = ?",
            (deal_id,),
        ).fetchone()
    if not row:
        await callback.answer("Trato no encontrado.", show_alert=True)
        return

    _, role, counterparty, counterparty_id, status, room_invite_link = row
    me = await bot.get_me()
    bot_username = me.username or ""
    effective_link = room_invite_link or DEAL_ROOM_INVITE_LINK

    if effective_link:
        is_adm = callback.from_user and is_admin_user(callback.from_user.id)
        kb = (
            admin_room_kb(deal_id, role, effective_link, bot_username)
            if is_adm
            else ready_room_kb(deal_id, role, effective_link, bot_username, include_share=True)
        )
        await callback.message.edit_text(
            f"🟢 <b>Trato #{deal_id} · Grupo listo</b>\n\n"
            f"• 📌 <b>Estado:</b> {html.escape(str(status))}\n"
            f"• 👤 <b>Contraparte:</b> {html.escape(str(counterparty))}",
            reply_markup=kb,
            parse_mode="HTML",
        )
    else:
        await callback.message.edit_text(
            f"⏳ <b>Trato #{deal_id}</b>\n\n"
            f"• 📌 <b>Estado:</b> {html.escape(str(status))}\n"
            f"• 👤 <b>Contraparte:</b> {html.escape(str(counterparty))}\n"
            "Esperando que el administrador envíe el enlace del grupo.",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="🏠 Menú principal", callback_data="menu:main")]]
            ),
            parse_mode="HTML",
        )
    await callback.answer()


@dp.callback_query(F.data == "deals:mine")
async def cb_deals_mine(callback: CallbackQuery) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    user_id = callback.from_user.id
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT id, counterparty, amount, admin_name, status, outcome_note
            FROM deals
            WHERE creator_id = ? OR counterparty_id = ?
            ORDER BY id DESC
            LIMIT 10
            """,
            (user_id, user_id),
        ).fetchall()

    if not rows:
        text = "📋 <b>Mis tratos</b>\n📭 No tienes tratos registrados todavía."
    else:
        lines = ["📋 <b>Mis tratos (últimos 10)</b>"]
        for deal_id, counterparty, amount, admin_name, status, note in rows:
            note_txt = f" (📝 {html.escape(str(note))})" if note else ""
            lines.append(
                f"• #{deal_id} | {html.escape(str(counterparty))} | "
                f"{html.escape(str(amount))} | <b>{html.escape(str(status))}</b>{note_txt}"
            )
        text = "\n".join(lines)

    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⬅️ Volver", callback_data="menu:main")]]
        ),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.inline_query()
async def inline_search_user(query: InlineQuery) -> None:
    q = query.query.strip().lstrip("@")
    if not q:
        await query.answer([], cache_time=1)
        return
    result = InlineQueryResultArticle(
        id="user_match",
        title=f"👤 Seleccionar @{q}",
        description="Insertar usuario en el trato",
        input_message_content=InputTextMessageContent(message_text=f"@{q}"),
    )
    await query.answer([result], cache_time=1)


async def configure_commands(bot: Bot) -> None:
    private_cmds = [BotCommand(command="start", description="Iniciar")]
    await bot.set_my_commands(private_cmds, scope=BotCommandScopeDefault())

    if ALLOWED_CHAT_ID is not None:
        group_cmds = [BotCommand(command="info", description="Historial de @usuario")]
        try:
            await bot.set_my_commands(
                group_cmds,
                scope=BotCommandScopeChat(chat_id=ALLOWED_CHAT_ID),
            )
        except Exception:
            pass


async def on_startup(bot: Bot) -> None:
    init_db()
    await configure_commands(bot)
    if WEBHOOK_DOMAIN:
        url = f"https://{WEBHOOK_DOMAIN}/webhook"
        await bot.set_webhook(url=url, secret_token=WEBHOOK_SECRET)


async def on_shutdown(bot: Bot) -> None:
    await bot.delete_webhook(drop_pending_updates=False)


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Falta TELEGRAM_BOT_TOKEN en las variables de entorno.")

    bot = Bot(token=BOT_TOKEN)
    app = web.Application()
    app.on_startup.append(lambda _: on_startup(bot))
    app.on_shutdown.append(lambda _: on_shutdown(bot))

    handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=WEBHOOK_SECRET,
    )
    handler.register(app, path="/webhook")
    setup_application(app, dp, bot=bot)
    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()

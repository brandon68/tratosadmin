import html
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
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


class DealStates(StatesGroup):
    waiting_counterparty = State()
    waiting_amount = State()


def init_db() -> None:
    db_file = Path(DB_PATH)
    if db_file.parent and str(db_file.parent) != ".":
        db_file.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS deals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                creator_id INTEGER NOT NULL,
                creator_username TEXT,
                role TEXT NOT NULL,
                counterparty TEXT NOT NULL,
                admin_id INTEGER NOT NULL,
                admin_name TEXT NOT NULL,
                amount TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDIENTE',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.commit()


def is_private_chat(chat_type: str) -> bool:
    return chat_type == "private"


def is_info_allowed_chat(message: Message) -> bool:
    if message.chat.type == "private":
        return True
    return ALLOWED_CHAT_ID is not None and message.chat.id == ALLOWED_CHAT_ID


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Crear trato", callback_data="deal:new")],
            [InlineKeyboardButton(text="Administradores", callback_data="admins:list")],
            [InlineKeyboardButton(text="Mis tratos", callback_data="deals:mine")],
        ]
    )


def admins_kb(prefix: str = "admins:info") -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for idx, admin in enumerate(ADMINS):
        label = admin.get("name") or f"Admin {idx + 1}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"{prefix}:{idx}")])
    rows.append([InlineKeyboardButton(text="Volver", callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def role_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Soy comprador", callback_data="deal:role:buyer")],
            [InlineKeyboardButton(text="Soy vendedor", callback_data="deal:role:seller")],
            [InlineKeyboardButton(text="Menú principal", callback_data="menu:main")],
        ]
    )


def counterparty_kb(role: str) -> InlineKeyboardMarkup:
    target = "vendedor" if role == "buyer" else "comprador"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"Buscar {target}",
                    switch_inline_query_current_chat="",
                )
            ],
            [InlineKeyboardButton(text="Cancelar", callback_data="menu:main")],
            [InlineKeyboardButton(text="Menú principal", callback_data="menu:main")],
        ]
    )


dp = Dispatcher(storage=MemoryStorage())


@dp.message(Command("info"))
async def cmd_info(message: Message) -> None:
    if not is_info_allowed_chat(message):
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("Uso: /info @usuario")
        return

    target = parts[1].strip()
    target_clean = target.lstrip("@").lower()
    target_safe = html.escape(target)

    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT id, role, counterparty, creator_username, amount, admin_name, status
            FROM deals
            WHERE LOWER(REPLACE(COALESCE(creator_username, ''), '@', '')) = ?
               OR LOWER(REPLACE(COALESCE(counterparty, ''), '@', '')) = ?
            ORDER BY id DESC
            """,
            (target_clean, target_clean),
        ).fetchall()

    if not rows:
        await message.answer(
            f"<b>Historial de {target_safe}</b>\nSin tratos registrados todavía.",
            parse_mode="HTML",
        )
        return

    lines = [
        f"<b>Historial de {target_safe}</b>",
        f"Total de tratos: <b>{len(rows)}</b>\n",
    ]
    for deal_id, role, counterparty, creator_username, amount, admin_name, status in rows[:10]:
        lines.append(
            f"• <b>#{deal_id}</b> | {html.escape(str(amount))} | "
            f"Admin: {html.escape(str(admin_name))} | {html.escape(str(status))}"
        )

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    if not is_private_chat(message.chat.type):
        return
    await state.clear()
    text = (
        "<b>GRUPO TRATOS</b>\n"
        "Registro y mediación de tratos con administradores.\n"
        "Selecciona una opción:"
    )
    await message.answer(text, reply_markup=main_menu_kb(), parse_mode="HTML")


@dp.callback_query(F.data == "menu:main")
async def cb_main_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    await state.clear()
    await callback.message.edit_text(
        "<b>GRUPO TRATOS</b>\nSelecciona una opción:",
        reply_markup=main_menu_kb(),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data == "admins:list")
async def cb_admins_list(callback: CallbackQuery) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    lines = ["<b>Administradores disponibles</b>"]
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
        f"<b>Administrador:</b> {html.escape(str(admin.get('name', 'Admin')))}\n"
        f"<b>Usuario:</b> {html.escape(uname)}",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Volver", callback_data="admins:list")]]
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
        "¿Eres comprador o vendedor en este trato?",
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
        f"¿A quién quieres agregar como {target}? Envía su @usuario o ID.",
        reply_markup=counterparty_kb(role),
    )
    await callback.answer()


@dp.message(DealStates.waiting_counterparty)
async def msg_counterparty(message: Message, state: FSMContext) -> None:
    if not is_private_chat(message.chat.type) or not message.text:
        return
    await state.update_data(counterparty=message.text.strip())
    await state.set_state(DealStates.waiting_amount)
    await message.answer("Indica el monto o concepto del trato (ej. 500 MXN - Cuenta):")


@dp.message(DealStates.waiting_amount)
async def msg_amount(message: Message, state: FSMContext) -> None:
    if not is_private_chat(message.chat.type) or not message.text:
        return
    await state.update_data(amount=message.text.strip())
    await message.answer(
        "Selecciona al administrador del trato:",
        reply_markup=admins_kb(prefix="deal:admin"),
    )


@dp.callback_query(F.data.startswith("deal:admin:"))
async def cb_deal_admin(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not is_private_chat(callback.message.chat.type):
        await callback.answer()
        return
    idx = int(callback.data.split(":")[-1])
    admin = ADMINS[idx] if 0 <= idx < len(ADMINS) else {"id": 0, "name": "Admin"}
    data = await state.get_data()
    role = data.get("role", "buyer")
    counterparty = str(data.get("counterparty", "N/A"))
    amount = str(data.get("amount", "N/A"))
    user = callback.from_user
    creator_label = user.username or user.full_name

    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO deals (
                chat_id, creator_id, creator_username, role,
                counterparty, admin_id, admin_name, amount, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDIENTE')
            """,
            (
                callback.message.chat.id,
                user.id,
                creator_label,
                role,
                counterparty,
                int(admin.get("id", 0)),
                str(admin.get("name", "Admin")),
                amount,
            ),
        )
        deal_id = cur.lastrowid
        conn.commit()

    await state.clear()
    await callback.message.edit_text(
        f"<b>Trato #{deal_id} registrado</b>\n"
        f"• Rol: {'Comprador' if role == 'buyer' else 'Vendedor'}\n"
        f"• Contraparte: {html.escape(counterparty)}\n"
        f"• Monto/Concepto: {html.escape(amount)}\n"
        f"• Admin asignado: {html.escape(str(admin.get('name', 'Admin')))}\n"
        f"• Estado: PENDIENTE",
        reply_markup=main_menu_kb(),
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
            SELECT id, counterparty, amount, admin_name, status
            FROM deals
            WHERE creator_id = ?
            ORDER BY id DESC
            LIMIT 10
            """,
            (user_id,),
        ).fetchall()

    if not rows:
        text = "<b>Mis tratos</b>\nNo tienes tratos registrados todavía."
    else:
        lines = ["<b>Mis tratos (últimos 10)</b>"]
        for deal_id, counterparty, amount, admin_name, status in rows:
            lines.append(
                f"#{deal_id} | {html.escape(str(counterparty))} | "
                f"{html.escape(str(amount))} | Admin: {html.escape(str(admin_name))} | "
                f"{html.escape(str(status))}"
            )
        text = "\n".join(lines)

    await callback.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Volver", callback_data="menu:main")]]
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
        title=f"Seleccionar @{q}",
        description="Insertar usuario en el trato",
        input_message_content=InputTextMessageContent(message_text=f"@{q}"),
    )
    await query.answer([result], cache_time=1)


async def on_startup(bot: Bot) -> None:
    init_db()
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

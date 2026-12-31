import asyncio
import logging
import os
from datetime import datetime, timezone

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATABASE_PATH = os.getenv("DATABASE_PATH", "bot.db")
ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().isdigit()
}
REQUIRED_CHANNELS = [
    value.strip()
    for value in os.getenv("REQUIRED_CHANNELS", "").split(",")
    if value.strip()
]
PAYMENT_CHANNEL = os.getenv("PAYMENT_CHANNEL", "").strip()

logging.basicConfig(level=logging.INFO)
router = Router()


class RedeemStates(StatesGroup):
    waiting_player_id = State()
    waiting_card_number = State()


class AdminStates(StatesGroup):
    waiting_user_id = State()
    waiting_coin_amount = State()
    waiting_channel = State()


async def init_db():
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                first_name TEXT,
                username TEXT,
                balance INTEGER NOT NULL DEFAULT 0,
                referred_by INTEGER,
                is_blocked INTEGER NOT NULL DEFAULT 0,
                referral_rewarded INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                details TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                cost INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS promo_codes (
                code TEXT PRIMARY KEY,
                coins INTEGER NOT NULL,
                claimed_by INTEGER,
                claimed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS referral_events (
                user_id INTEGER PRIMARY KEY,
                referrer_id INTEGER NOT NULL,
                rewarded INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        await db.commit()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def ensure_user(message: Message, referred_by: int | None = None):
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (id, first_name, username, referred_by, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                first_name=excluded.first_name,
                username=excluded.username
            """,
            (
                message.from_user.id,
                message.from_user.first_name or "",
                message.from_user.username or "",
                referred_by,
                utc_now(),
            ),
        )
        await db.commit()


async def get_user(user_id: int):
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE id = ?", (user_id,)) as cursor:
            return await cursor.fetchone()


async def is_blocked(user_id: int) -> bool:
    user = await get_user(user_id)
    return bool(user and user["is_blocked"])


async def change_balance(user_id: int, amount: int) -> int:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            "UPDATE users SET balance = balance + ? WHERE id = ?",
            (amount, user_id),
        )
        await db.commit()
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT balance FROM users WHERE id = ?", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return int(row["balance"] if row else 0)


async def subscription_missing(bot: Bot, user_id: int) -> list[str]:
    missing = []
    for channel in REQUIRED_CHANNELS:
        try:
            member = await bot.get_chat_member(channel, user_id)
            if member.status not in {
                ChatMemberStatus.MEMBER,
                ChatMemberStatus.ADMINISTRATOR,
                ChatMemberStatus.CREATOR,
            }:
                missing.append(channel)
        except TelegramBadRequest:
            missing.append(channel)
    return missing


async def process_referral(bot: Bot, user_id: int) -> str | None:
    user = await get_user(user_id)
    if not user:
        return None

    missing = await subscription_missing(bot, user_id)
    if missing:
        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute(
                "UPDATE users SET referral_rewarded = 0 WHERE id = ?", (user_id,)
            )
            await db.commit()
        return None

    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM referral_events WHERE user_id = ?", (user_id,)
        ) as cursor:
            event = await cursor.fetchone()

        if event and event["rewarded"]:
            return None

        async with db.execute(
            "SELECT referred_by, referral_rewarded FROM users WHERE id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()

        if not row or not row["referred_by"]:
            return None
        if row["referral_rewarded"]:
            return None

        referrer_id = int(row["referred_by"])
        await db.execute(
            "INSERT OR REPLACE INTO referral_events "
            "(user_id, referrer_id, rewarded) VALUES (?, ?, 1)",
            (user_id, referrer_id),
        )
        await db.execute(
            "UPDATE users SET balance = balance + 10 WHERE id = ?",
            (referrer_id,),
        )
        await db.execute(
            "UPDATE users SET referral_rewarded = 1 WHERE id = ?",
            (user_id,),
        )
        await db.commit()
        return str(referrer_id)


async def reconcile_referrals(bot: Bot, user_id: int):
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM referral_events WHERE user_id = ? AND rewarded = 1",
            (user_id,),
        ) as cursor:
            event = await cursor.fetchone()
    if not event:
        return

    missing = await subscription_missing(bot, user_id)
    if missing:
        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute(
                "UPDATE referral_events SET rewarded = 0 WHERE user_id = ?",
                (user_id,),
            )
            await db.execute(
                "UPDATE users SET balance = balance - 10 WHERE id = ?",
                (event["referrer_id"],),
            )
            await db.execute(
                "UPDATE users SET referral_rewarded = 0 WHERE id = ?",
                (user_id,),
            )
            await db.commit()


@router.chat_member()
async def channel_member_changed(event: ChatMemberUpdated):
    await reconcile_referrals(event.bot, event.from_user.id)


def main_keyboard(is_admin: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="💰 Balans", callback_data="balance"),
            InlineKeyboardButton(text="🔗 Referral havola", callback_data="referral"),
        ],
        [
            InlineKeyboardButton(text="💎 Almaz yechish", callback_data="redeem"),
            InlineKeyboardButton(text="🎡 Baraban", callback_data="wheel"),
        ],
        [
            InlineKeyboardButton(text="🧾 Mening arizalarim", callback_data="applications"),
            InlineKeyboardButton(text="💳 To‘lov kanali", callback_data="payment"),
        ],
    ]
    if is_admin:
        rows.append([InlineKeyboardButton(text="🛡 Admin panel", callback_data="admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def enforce_access(message: Message) -> bool:
    if await is_blocked(message.from_user.id):
        await message.answer("🚫 Siz botdan bloklangansiz.")
        return False
    missing = await subscription_missing(message.bot, message.from_user.id)
    if missing:
        text = "Botdan foydalanish uchun quyidagi kanallarga obuna bo‘ling:\n\n"
        keyboard = [
            [InlineKeyboardButton(text=f"📢 {channel}", url=f"https://t.me/{channel.lstrip('@')}")]
            for channel in missing
        ]
        keyboard.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="check_subscription")])
        await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard))
        return False
    await reconcile_referrals(message.bot, message.from_user.id)
    return True


@router.message(CommandStart())
async def start(message: Message):
    referred_by = None
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2 and parts[1].startswith("ref_"):
        try:
            referred_by = int(parts[1].removeprefix("ref_"))
        except ValueError:
            pass
    if referred_by == message.from_user.id:
        referred_by = None
    await ensure_user(message, referred_by)
    if await is_blocked(message.from_user.id):
        await message.answer("🚫 Siz botdan bloklangansiz.")
        return
    await process_referral(message.bot, message.from_user.id)
    if await enforce_access(message):
        await message.answer(
            "🎮 FFDiamondsBotga xush kelibsiz!",
            reply_markup=main_keyboard(message.from_user.id in ADMIN_IDS),
        )


@router.callback_query(F.data == "check_subscription")
async def check_subscription(callback: CallbackQuery):
    await callback.answer()
    if await is_blocked(callback.from_user.id):
        await callback.message.answer("🚫 Siz botdan bloklangansiz.")
        return
    missing = await subscription_missing(callback.bot, callback.from_user.id)
    if missing:
        await callback.answer("Obuna hali to‘liq emas.", show_alert=True)
        return
    await reconcile_referrals(callback.bot, callback.from_user.id)
    await process_referral(callback.bot, callback.from_user.id)
    await callback.message.answer(
        "✅ Obuna tasdiqlandi!",
        reply_markup=main_keyboard(callback.from_user.id in ADMIN_IDS),
    )


@router.callback_query(F.data == "balance")
async def balance(callback: CallbackQuery):
    await callback.answer()
    if not await enforce_access(callback.message):
        return
    user = await get_user(callback.from_user.id)
    await callback.message.answer(
        f"💰 Sizning balansingiz: <b>{user['balance']}</b> coin",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Bosh menyu", callback_data="main")]
        ]),
    )


@router.callback_query(F.data == "main")
async def main_menu(callback: CallbackQuery):
    await callback.answer()
    await callback.message.answer(
        "Asosiy menyu:",
        reply_markup=main_keyboard(callback.from_user.id in ADMIN_IDS),
    )


@router.callback_query(F.data == "referral")
async def referral(callback: CallbackQuery):
    await callback.answer()
    if not await enforce_access(callback.message):
        return
    bot = await callback.bot.get_me()
    link = f"https://t.me/{bot.username}?start=ref_{callback.from_user.id}"
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT COUNT(*) AS count FROM users WHERE referred_by = ?",
            (callback.from_user.id,),
        ) as cursor:
            invited = await cursor.fetchone()
    await callback.message.answer(
        "🔗 Referral havolangiz:\n"
        f"<code>{link}</code>\n\n"
        f"👥 Yig‘ilgan do‘stlar: {invited['count']}\n"
        "🎁 Har bir valid do‘st uchun 10 coin.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Bosh menyu", callback_data="main")]
        ]),
    )


@router.callback_query(F.data == "redeem")
async def redeem(callback: CallbackQuery):
    await callback.answer()
    if not await enforce_access(callback.message):
        return
    user = await get_user(callback.from_user.id)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💎 110 Almaz — 110 coin", callback_data="redeem:diamonds"),
        ],
        [
            InlineKeyboardButton(text="💳 10 000 so‘m — 110 coin", callback_data="redeem:cash_10000"),
        ],
        [
            InlineKeyboardButton(text="⭐ Weekly Lite — 60 coin", callback_data="redeem:weekly"),
        ],
        [
            InlineKeyboardButton(text="💳 5 000 so‘m — 60 coin", callback_data="redeem:cash_5000"),
        ],
        [InlineKeyboardButton(text="⬅️ Bosh menyu", callback_data="main")],
    ])
    await callback.message.answer(
        f"Balans: {user['balance']} coin\nYechish turini tanlang:",
        reply_markup=keyboard,
    )


@router.callback_query(F.data.startswith("redeem:"))
async def redeem_item(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    kind = callback.data.split(":", 1)[1]
    costs = {
        "diamonds": 110,
        "weekly": 60,
        "cash_10000": 110,
        "cash_5000": 60,
    }
    names = {
        "diamonds": "110 Almaz",
        "weekly": "Weekly Lite",
        "cash_10000": "10 000 so‘m",
        "cash_5000": "5 000 so‘m",
    }
    user = await get_user(callback.from_user.id)
    cost = costs[kind]
    if user["balance"] < cost:
        await callback.answer(
            f"Balans yetarli emas. Kerak: {cost} coin.",
            show_alert=True,
        )
        return
    await state.set_state(RedeemStates.waiting_player_id)
    await state.update_data(kind=kind, cost=cost, name=names[kind])
    await callback.message.answer("Free Fire Player ID yoki hisob maʼlumotini yuboring:")


@router.message(RedeemStates.waiting_player_id)
async def redeem_player_id(message: Message, state: FSMContext):
    data = await state.get_data()
    if data["kind"].startswith("cash_"):
        await state.update_data(details=f"Player ID: {message.text}\nKarta raqami: ")
        await state.set_state(RedeemStates.waiting_card_number)
        await message.answer("To‘lov uchun karta raqamingizni yuboring:")
        return
    await create_application(message, state, f"Player ID: {message.text}")


@router.message(RedeemStates.waiting_card_number)
async def redeem_card(message: Message, state: FSMContext):
    data = await state.get_data()
    await create_application(
        message,
        state,
        f"Player ID: {data['details'].split('Player ID: ', 1)[1].splitlines()[0]}\n"
        f"Karta raqami: {message.text}",
    )


async def create_application(message: Message, state: FSMContext, details: str):
    data = await state.get_data()
    user = await get_user(message.from_user.id)
    if user["balance"] < data["cost"]:
        await state.clear()
        await message.answer("Balans yetarli emas.")
        return

    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            "INSERT INTO applications "
            "(user_id, kind, details, status, cost, created_at) "
            "VALUES (?, ?, ?, 'pending', ?, ?)",
            (
                message.from_user.id,
                data["name"],
                details,
                data["cost"],
                utc_now(),
            ),
        )
        await db.commit()
        async with db.execute(
            "SELECT last_insert_rowid()"
        ) as cursor:
            row = await cursor.fetchone()
            application_id = row[0]

    await change_balance(message.from_user.id, -data["cost"])
    await state.clear()
    await message.answer(
        f"✅ Ariza #{application_id} yuborildi. Admin tasdig‘ini kuting."
    )
    admin_text = (
        f"🧾 Yangi ariza #{application_id}\n"
        f"Foydalanuvchi: <code>{message.from_user.id}</code>\n"
        f"Username: @{message.from_user.username or '-'}\n"
        f"Mahsulot: {data['name']}\n"
        f"Narx: {data['cost']} coin\n"
        f"{details}"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"app_approve:{application_id}"),
            InlineKeyboardButton(text="❌ Rad etish", callback_data=f"app_reject:{application_id}"),
        ]
    ])
    bot = message.bot
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, admin_text, reply_markup=keyboard)
        except TelegramBadRequest:
            pass
    if PAYMENT_CHANNEL:
        try:
            await bot.send_message(PAYMENT_CHANNEL, admin_text)
        except TelegramBadRequest:
            pass


@router.callback_query(F.data == "applications")
async def applications(callback: CallbackQuery):
    await callback.answer()
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT id, kind, status, cost, created_at FROM applications "
            "WHERE user_id = ? ORDER BY id DESC LIMIT 10",
            (callback.from_user.id,),
        ) as cursor:
            rows = await cursor.fetchall()
    if not rows:
        await callback.message.answer("Arizalar topilmadi.")
        return
    text = "🧾 Oxirgi arizalar:\n\n"
    status_icons = {"pending": "🟡", "approved": "✅", "rejected": "❌"}
    for row in rows:
        text += (
            f"{status_icons.get(row['status'], '•')} #{row['id']} — "
            f"{row['kind']} — {row['cost']} coin — {row['status']}\n"
        )
    await callback.message.answer(text)


@router.callback_query(F.data == "payment")
async def payment(callback: CallbackQuery):
    await callback.answer()
    await callback.message.answer(
        "💳 To‘lov kanali bu yerga admin tomondan ulanadi.\n"
        "Telegram to‘lov kanali uchun @PAYMENT_CHANNEL_USERNAME o‘rniga "
        "haqiqiy kanal username qo‘yiladi."
    )


@router.callback_query(F.data == "wheel")
async def wheel(callback: CallbackQuery):
    await callback.answer()
    if not await enforce_access(callback.message):
        return
    await callback.message.answer("🎡 Baraban aylanishi boshlandi...")
    await asyncio.sleep(0.5)
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT code, coins FROM promo_codes "
            "WHERE claimed_by IS NULL ORDER BY RANDOM() LIMIT 1"
        ) as cursor:
            code = await cursor.fetchone()
        if code:
            await db.execute(
                "UPDATE promo_codes SET claimed_by = ?, claimed_at = ? WHERE code = ?",
                (callback.from_user.id, utc_now(), code["code"]),
            )
            await db.execute(
                "UPDATE users SET balance = balance + ? WHERE id = ?",
                (code["coins"], callback.from_user.id),
            )
            await db.commit()
            await callback.message.answer(
                f"🎉 Tabriklaymiz! <code>{code['code']}</code>\n"
                f"+{code['coins']} coin."
            )
        else:
            await callback.message.answer("🎡 Hozircha promo kodlar qolmagan.")


@router.callback_query(F.data == "admin")
async def admin(callback: CallbackQuery):
    await callback.answer()
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Ruxsat yo‘q.", show_alert=True)
        return
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕/➖ Coin", callback_data="admin_balance")],
        [InlineKeyboardButton(text="🚫/✅ Blok", callback_data="admin_block")],
        [InlineKeyboardButton(text="📢 Majburiy kanal qo‘shish", callback_data="admin_channel")],
        [InlineKeyboardButton(text="📊 Statistika", callback_data="admin_stats")],
        [InlineKeyboardButton(text="🎟 Promo kod qo‘shish", callback_data="admin_promocode")],
        [InlineKeyboardButton(text="⬅️ Bosh menyu", callback_data="main")],
    ])
    await callback.message.answer("🛡 Admin panel", reply_markup=keyboard)


@router.callback_query(F.data.startswith("app_"))
async def app_decision(callback: CallbackQuery):
    await callback.answer()
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Ruxsat yo‘q.", show_alert=True)
        return
    action, application_id_text = callback.data.split(":", 1)
    application_id = int(application_id_text)
    status = "approved" if action == "app_approve" else "rejected"
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM applications WHERE id = ?",
            (application_id,),
        ) as cursor:
            application = await cursor.fetchone()
        if not application:
            await callback.answer("Ariza topilmadi.", show_alert=True)
            return
        if application["status"] != "pending":
            await callback.answer("Ariza allaqachon ko‘rilgan.", show_alert=True)
            return
        await db.execute(
            "UPDATE applications SET status = ? WHERE id = ?",
            (status, application_id),
        )
        await db.commit()
    if status == "rejected":
        await change_balance(application["user_id"], application["cost"])
    try:
        await callback.bot.send_message(
            application["user_id"],
            (
                f"✅ Ariza #{application_id} tasdiqlandi."
                if status == "approved"
                else f"❌ Ariza #{application_id} rad etildi.\n"
                     f"{application['cost']} coin balansga qaytarildi."
            ),
        )
    except TelegramBadRequest:
        pass
    if PAYMENT_CHANNEL:
        try:
            await callback.bot.send_message(
                PAYMENT_CHANNEL,
                (
                    f"🧾 Ariza #{application_id}\n"
                    f"Holat: {'✅ Tasdiqlandi' if status == 'approved' else '❌ Rad etildi'}\n"
                    f"Foydalanuvchi: <code>{application['user_id']}</code>\n"
                    f"{application['details']}"
                ),
            )
        except TelegramBadRequest:
            pass
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(f"Ariza #{application_id}: {status}")


@router.callback_query(F.data == "admin_stats")
async def admin_stats(callback: CallbackQuery):
    await callback.answer()
    if callback.from_user.id not in ADMIN_IDS:
        return
    async with aiosqlite.connect(DATABASE_PATH) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as cursor:
            users = (await cursor.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM applications WHERE status = 'pending'"
        ) as cursor:
            pending = (await cursor.fetchone())[0]
        async with db.execute(
            "SELECT COUNT(*) FROM users WHERE is_blocked = 1"
        ) as cursor:
            blocked = (await cursor.fetchone())[0]
        async with db.execute("SELECT SUM(balance) FROM users") as cursor:
            total_coins = (await cursor.fetchone())[0] or 0
    await callback.message.answer(
        "📊 Statistika\n\n"
        f"👥 Jami foydalanuvchilar: {users}\n"
        f"🟡 Kutilayotgan arizalar: {pending}\n"
        f"🚫 Bloklangan: {blocked}\n"
        f"💰 Jami coin: {total_coins}"
    )


@router.callback_query(F.data == "admin_balance")
async def admin_balance(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if callback.from_user.id not in ADMIN_IDS:
        return
    await state.set_state(AdminStates.waiting_user_id)
    await state.update_data(action="balance")
    await callback.message.answer(
        "Coin qo‘shish/ayirish uchun formatda yuboring:\n"
        "<code>USER_ID AMOUNT</code>\n"
        "Misol: <code>123456789 50</code> yoki <code>123456789 -20</code>"
    )


@router.callback_query(F.data == "admin_block")
async def admin_block(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if callback.from_user.id not in ADMIN_IDS:
        return
    await state.set_state(AdminStates.waiting_user_id)
    await state.update_data(action="block")
    await callback.message.answer(
        "Bloklash uchun: <code>USER_ID block</code>\n"
        "Blokdan yechish uchun: <code>USER_ID unblock</code>"
    )


@router.callback_query(F.data == "admin_channel")
async def admin_channel(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if callback.from_user.id not in ADMIN_IDS:
        return
    await state.set_state(AdminStates.waiting_channel)
    await callback.message.answer(
        "Majburiy kanal username yuboring: <code>@kanalname</code>"
    )


@router.callback_query(F.data == "admin_promocode")
async def admin_promocode(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if callback.from_user.id not in ADMIN_IDS:
        return
    await state.set_state(AdminStates.waiting_coin_amount)
    await state.update_data(action="promocode")
    await callback.message.answer(
        "Promo kod qo‘shish: <code>CODE COIN</code>\n"
        "Masalan: <code>FREE10 10</code>"
    )


@router.message(AdminStates.waiting_channel)
async def add_channel(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await state.clear()
        return
    channel = (message.text or "").strip()
    if not channel.startswith("@"):
        await message.answer("Kanal @ bilan boshlanishi kerak.")
        return
    if channel not in REQUIRED_CHANNELS:
        REQUIRED_CHANNELS.append(channel)
    await state.clear()
    await message.answer(f"✅ Majburiy kanal qo‘shildi: {channel}\n"
                         "Render’da ham o‘zgarmas bo‘lishi uchun "
                         "REQUIRED_CHANNELS muhitiga qo‘shing.")


@router.message(AdminStates.waiting_user_id)
async def admin_user_action(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await state.clear()
        return
    data = await state.get_data()
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer("Format xato.")
        return
    try:
        user_id = int(parts[0])
    except ValueError:
        await message.answer("Foydalanuvchi ID raqam bo‘lishi kerak.")
        return
    user = await get_user(user_id)
    if not user:
        await message.answer("Foydalanuvchi botda topilmadi.")
        await state.clear()
        return

    if data["action"] == "balance":
        try:
            amount = int(parts[1])
        except ValueError:
            await message.answer("Coin miqdori raqam bo‘lishi kerak.")
            return
        balance = await change_balance(user_id, amount)
        await message.answer(
            f"✅ {user_id} balans: {balance} coin "
            f"({'+' if amount >= 0 else ''}{amount})"
        )
    elif data["action"] == "block":
        is_block = parts[1].lower() == "block"
        if parts[1].lower() not in {"block", "unblock"}:
            await message.answer("Faqat block yoki unblock.")
            await state.clear()
            return
        async with aiosqlite.connect(DATABASE_PATH) as db:
            await db.execute(
                "UPDATE users SET is_blocked = ? WHERE id = ?",
                (int(is_block), user_id),
            )
            await db.commit()
        await message.answer(
            f"✅ {user_id} {'bloklandi' if is_block else 'blokdan chiqarildi'}."
        )
    await state.clear()


@router.message(AdminStates.waiting_coin_amount)
async def add_promocode(message: Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        await state.clear()
        return
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer("Format: <code>CODE COIN</code>")
        return
    code = parts[0].upper()
    try:
        coins = int(parts[1])
    except ValueError:
        await message.answer("Coin miqdori raqam bo‘lishi kerak.")
        return
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO promo_codes (code, coins) VALUES (?, ?)",
            (code, coins),
        )
        await db.commit()
    await state.clear()
    await message.answer(f"✅ Promo kod qo‘shildi: {code} — {coins} coin")


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is required")
    if not ADMIN_IDS:
        logging.warning("ADMIN_IDS is empty; admin features will be unavailable")
    await init_db()
    bot = Bot(BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

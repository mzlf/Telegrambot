"""
DTEK Kyiv-region outage bot - reads DisconSchedule.fact with Playwright.
"""
import asyncio
import html
import logging
import os
import time
from datetime import datetime, timedelta

import pytz
import redis
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv
from playwright.async_api import async_playwright

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

# ============================= CONFIG =============================
TOKEN = os.getenv("BOT_TOKEN")

REDIS_HOST = os.getenv("REDIS_HOST")
REDIS_PORT = int(os.getenv("REDIS_PORT", 17778))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD")

GROUP = os.getenv("GROUP", "GPV4.1")
SITE_URL = "https://www.dtek-krem.com.ua/ua/shutdowns"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
)

CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", 300))
CACHE_TTL = 90
DEFAULT_ATTENTION = "Актуальних повідомлень немає."
TZ = pytz.timezone("Europe/Kiev")

OFFSET_USERS = {}
env_offsets = os.getenv("OFFSET_USERS")
if env_offsets:
    try:
        for pair in env_offsets.split(","):
            uid_str, offset_str = pair.split(":")
            OFFSET_USERS[int(uid_str.strip())] = int(offset_str.strip())
    except Exception as e:
        logging.error("Failed to parse OFFSET_USERS from env: %s", e)
else:
    OFFSET_USERS = {
        1437149670: 1,
        6072460838: -3,
    }

bot = Bot(token=TOKEN)
dp = Dispatcher()

redis_client = redis.Redis(
    host=REDIS_HOST,
    port=REDIS_PORT,
    decode_responses=True,
    username="default",
    password=REDIS_PASSWORD,
)

fetch_lock = asyncio.Lock()
_cache = {"ts": 0.0, "snap": None}

# Playwright state
playwright = None
browser = None


def now_kyiv():
    return datetime.now(TZ)


async def rcall(fn, *args, **kwargs):
    return await asyncio.to_thread(fn, *args, **kwargs)


# ============================= PARSING HELPERS =============================
def day_to_slots(day: dict) -> list:
    """Convert a day's schedule dict to a list of 48 emoji slots (30 min each)."""
    slots = []
    for h in range(1, 25):
        v = day.get(str(h), "yes")
        slots.append("🔴" if v in ("no", "first") else "🟢")
        slots.append("🔴" if v in ("no", "second") else "🟢")
    return slots


def parse_schedules_from_fact(fact: dict) -> dict:
    """Extract schedules for the configured GROUP from the fact object."""
    result = {}
    for ts, groups in (fact.get("data") or {}).items():
        day = groups.get(GROUP)
        if not day:
            continue
        slots = day_to_slots(day)
        result[int(ts)] = {
            "date": datetime.fromtimestamp(int(ts), TZ).date(),
            "slots": slots,
            "sig": "".join(slots),
        }
    return dict(sorted(result.items()))


def day_title(d, now) -> str:
    delta = (d - now.date()).days
    label = {0: "на сегодня", 1: "на завтра"}.get(delta, "на")
    return f"{label} {d.strftime('%d.%m.%Y')}"


# ============================= FETCHING =============================
async def start_browser():
    """Start the browser, or restart it if it has died."""
    global playwright, browser
    if browser and browser.is_connected():
        return
    await stop_browser()
    playwright = await async_playwright().start()
    browser = await playwright.chromium.launch(
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
    )


async def stop_browser():
    global playwright, browser
    try:
        if browser:
            await browser.close()
    except Exception:
        pass
    try:
        if playwright:
            await playwright.stop()
    except Exception:
        pass
    playwright = browser = None


async def fetch_fact_via_playwright() -> dict:
    await start_browser()
    page = await browser.new_page(user_agent=USER_AGENT, locale="uk-UA")
    try:
        await page.goto(SITE_URL, wait_until="domcontentloaded", timeout=60000)
        try:
            handle = await page.wait_for_function(
                "() => typeof DisconSchedule !== 'undefined' && DisconSchedule.fact",
                timeout=45000,
                polling=500,
            )
        except Exception:
            # Show what the site actually sent us (e.g. an anti-bot page)
            logging.error(
                "No fact. Title: %r, HTML start: %s",
                await page.title(),
                (await page.content())[:500],
            )
            raise
        return await handle.json_value()
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def get_snapshot(force=False):
    async with fetch_lock:
        if not force and _cache["snap"] and (time.monotonic() - _cache["ts"] < CACHE_TTL):
            return _cache["snap"]

        try:
            fact = await fetch_fact_via_playwright()
            if not fact or "data" not in fact:
                raise RuntimeError("Invalid 'fact' structure.")

            schedules = parse_schedules_from_fact(fact)
            if not schedules:
                raise RuntimeError(f"Group {GROUP} not found in schedule data.")

            snap = {
                "schedules": schedules,
                "updated": fact.get("update", fact.get("updateFact", "---")),
                "attention": DEFAULT_ATTENTION,
            }
            _cache["ts"] = time.monotonic()
            _cache["snap"] = snap
            logging.info("✅ Snapshot updated. Group %s has %d days of data.", GROUP, len(schedules))
            return snap
        except Exception as e:
            if _cache["snap"]:
                logging.warning("⚠️ Fetch failed, using cached snapshot: %s", e)
                return _cache["snap"]
            raise


# ============================= TIME CALC & RENDERING =============================
def h_str(h):
    return str(int(h)) if h % 1 == 0 else str(h)


def format_time(h, m):
    if h == 0 and m == 0:
        return "меньше минуты"
    if h == 0:
        return f"{m} мин"
    if m == 0:
        return f"{h}ч"
    return f"{h}ч {m} мин"


def slots_to_text(slots: list, hour_offset: int = 0) -> str:
    def fmt(i):
        m = ((i + hour_offset * 2) % 48) * 30
        return f"{m // 60:02d}:{m % 60:02d}"

    lines, start = [], 0
    for i in range(1, 49):
        if i == 48 or slots[i] != slots[start]:
            if slots[start] == "🔴":
                lines.append(f"🔴{fmt(start)} — {fmt(i)}🔴")
            start = i
    return "\n".join(lines) or "🟢 Отключений нет"


def calculate_time_left(schedules: dict) -> str:
    now = now_kyiv()
    by_date = {d["date"]: d for d in schedules.values()}

    today = by_date.get(now.date())
    if not today:
        return "⚠️ <b>На сайте пока нет графика на сегодня.</b>\n"
    tomorrow = by_date.get(now.date() + timedelta(days=1))

    timeline = today["slots"] + (tomorrow["slots"] if tomorrow else [])
    minutes_now = now.hour * 60 + now.minute
    idx = minutes_now // 30
    current = timeline[idx]

    events, state = [], current
    for i in range(idx + 1, len(timeline)):
        if timeline[i] != state:
            diff = i * 30 - minutes_now
            label = "<b>До включения</b>" if timeline[i] == "🟢" else "<b>До выключения</b>"
            events.append(f" ↳ {label}: {format_time(diff // 60, diff % 60)}")
            state = timeline[i]
            if len(events) >= 2:
                break

    status = "🔋 Свет есть" if current == "🟢" else "🪫 Света нет"
    res = "💡 <b>ИНФОРМАЦИЯ ПО СЕТИ</b>\n"
    res += f" ↳ <b>Сейчас</b>: {status}\n"
    res += ("\n".join(events) + "\n") if events else " ↳ ✨<b>Изменений не планируется</b>\n"

    res += "📊 <b>Статистика</b>\n"
    res += (
        f" ↳ <b>Сегодня</b>: 🔋 {h_str(today['slots'].count('🟢') / 2)} ч | "
        f"🪫 {h_str(today['slots'].count('🔴') / 2)} ч\n"
    )
    if tomorrow:
        res += (
            f" ↳ <b>Завтра</b>: 🔋 {h_str(tomorrow['slots'].count('🟢') / 2)} ч | "
            f"🪫 {h_str(tomorrow['slots'].count('🔴') / 2)} ч\n"
        )
    return res


def render_message(snap: dict, header: str, user_id=None) -> str:
    offset = OFFSET_USERS.get(int(user_id), 0) if user_id else 0
    display_now = now_kyiv() + timedelta(hours=offset)

    by_date = {d["date"]: d for d in snap["schedules"].values()}
    today_date = display_now.date()
    tomorrow_date = today_date + timedelta(days=1)

    today = by_date.get(today_date)
    tomorrow = by_date.get(tomorrow_date)

    blocks = []

    if today:
        text = slots_to_text(today["slots"], hour_offset=offset)
        blocks.append(f"⚡{day_title(today_date, display_now)}⚡\n{text}")
    else:
        blocks.append(
            f"⚡на сегодня {today_date.strftime('%d.%m.%Y')}⚡\n⚠️ График на сегодня отсутствует"
        )

    if tomorrow:
        text = slots_to_text(tomorrow["slots"], hour_offset=offset)
        blocks.append(f"⚡{day_title(tomorrow_date, display_now)}⚡\n{text}")
    else:
        blocks.append(
            f"⚡на завтра {tomorrow_date.strftime('%d.%m.%Y')}⚡\n"
            f"⚠️ График на завтра отсутствует, нужно подождать пока появится"
        )

    blocks_str = "\n\n".join(blocks)

    return (
        f"{header}\n"
        f"<pre>{blocks_str}</pre>\n"
        f"{calculate_time_left(snap['schedules'])}"
        f"<pre>🕒 Обновлено: {html.escape(snap['updated'])}</pre>"
    )


# ============================= UI HELPERS =============================
async def delete_message_after(message: types.Message, sleep_time: int):
    await asyncio.sleep(sleep_time)
    try:
        await message.delete()
    except Exception:
        pass


def get_kb():
    return types.ReplyKeyboardMarkup(
        keyboard=[
            [types.KeyboardButton(text="⚡ Показать график")],
            [types.KeyboardButton(text="🔔 Мониторинг")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Выберите действие в меню 👇",
    )


# ============================= MONITORING =============================
async def monitoring_task():
    while True:
        try:
            users = await rcall(redis_client.smembers, "monitoring_users")
            if users:
                snap = await get_snapshot(force=True)

                changed = False
                for ts, d in snap["schedules"].items():
                    key = f"sched2:{GROUP}:{ts}"
                    old = await rcall(redis_client.get, key)
                    if old != d["sig"]:
                        changed = True
                    await rcall(redis_client.set, key, d["sig"], ex=172800)

                if changed:
                    logging.info("📢 Schedule changed, notifying users")
                    builder = InlineKeyboardBuilder()
                    builder.row(
                        types.InlineKeyboardButton(
                            text="🔹 Информация на сегодня", callback_data="show_att"
                        )
                    )

                    for uid in users:
                        try:
                            msg = render_message(snap, "🔔 <b>ГРАФИК ИЗМЕНИЛСЯ</b>", user_id=int(uid))
                            await bot.send_message(
                                int(uid), msg, reply_markup=builder.as_markup(), parse_mode="HTML"
                            )
                            await asyncio.sleep(0.05)
                        except Exception as e:
                            logging.error("Broadcast to %s failed: %s", uid, e)
        except Exception as e:
            logging.warning("⚠️ Monitoring loop error: %s", e)
        await asyncio.sleep(CHECK_INTERVAL)


# ============================= HANDLERS =============================
@dp.message(Command("start"))
async def start_cmd(m: types.Message):
    await m.answer("Бот запущен.", reply_markup=get_kb())


@dp.message(F.text.contains("график") | F.text.contains("Показать"))
async def manual(m: types.Message):
    builder = InlineKeyboardBuilder()
    builder.row(
        types.InlineKeyboardButton(text="📢 Уведомление Укрэнерго", callback_data="show_att")
    )

    try:
        snap = await get_snapshot()
    except Exception:
        logging.exception("Manual schedule fetch failed for user %s", m.from_user.id)
        await m.answer(
            "❌ <b>Ошибка:</b> график временно недоступен. Проверьте логи.",
            parse_mode="HTML",
        )
        return

    await m.answer(
        render_message(snap, "💡<b>ГРАФИК ОТКЛЮЧЕНИЙ</b>", user_id=m.from_user.id),
        reply_markup=builder.as_markup(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "show_att")
async def callback_att(call: types.CallbackQuery):
    snap = _cache["snap"]
    text = snap["attention"] if snap else "Информация отсутствует."
    info_msg = await call.message.answer(
        f"📢 <b>Уведомление Укрэнерго:</b>\n\n{html.escape(text)}", parse_mode="HTML"
    )
    await call.answer()
    asyncio.create_task(delete_message_after(info_msg, 120))


@dp.message(
    F.text.contains("мониторинг") | F.text.contains("Мониторинг") | F.text.contains("🔔")
)
async def toggle(m: types.Message):
    uid = str(m.from_user.id)
    if await rcall(redis_client.sismember, "monitoring_users", uid):
        await rcall(redis_client.srem, "monitoring_users", uid)
        await m.answer("Мониторинг выключен.")
    else:
        await rcall(redis_client.sadd, "monitoring_users", uid)
        await m.answer("Мониторинг включен.")


@dp.message(F.text)
async def default_handler(m: types.Message):
    await m.answer("Пожалуйста, выберите действие из меню ниже:", reply_markup=get_kb())


# ============================= WEB SERVER FOR UPTIMEROBOT =============================
async def handle_ping(request):
    return web.Response(text="Bot is alive and running!")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    app.router.add_get("/health", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 10000))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    logging.info("🌐 HTTP Ping server started on port %s", port)


# ============================= MAIN =============================
async def warm_up():
    try:
        await get_snapshot(force=True)
        logging.info("✅ Warm-up done")
    except Exception:
        logging.exception("Warm-up failed (will retry on demand)")


async def main():
    background = [
        asyncio.create_task(warm_up()),
        asyncio.create_task(monitoring_task()),
        asyncio.create_task(start_web_server()),
    ]
    try:
        await dp.start_polling(bot)
    finally:
        for t in background:
            t.cancel()
        await stop_browser()


if __name__ == "__main__":
    asyncio.run(main())

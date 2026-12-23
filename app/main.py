import asyncio, logging
import uvicorn
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from .bot import background_jobs, build_dispatcher
from .config import get_settings
from .db import Base, SessionLocal, engine
from . import models  # noqa: F401  (register tables)
from .services import seed_defaults
from .web import app, set_bot

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("main")


async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    s = get_settings()
    async with SessionLocal() as session:
        await seed_defaults(session, s.admin_username, s.admin_password)
    log.info("database ready")


async def run():
    settings = get_settings()
    await init_db()
    tasks = []
    bot = None
    if settings.run_bot and settings.bot_token:
        bot = Bot(settings.bot_token,
                  default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        set_bot(bot)
        dp = build_dispatcher()
        await bot.delete_webhook(drop_pending_updates=True)
        tasks.append(asyncio.create_task(
            dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())))
        tasks.append(asyncio.create_task(background_jobs(bot)))
        log.info("bot polling started (single instance only — keep Railway replicas = 1)")
    else:
        log.warning("BOT_TOKEN missing or RUN_BOT=false — web admin only")
    server = uvicorn.Server(uvicorn.Config(app, host=settings.host, port=settings.port,
                                           log_level="info"))
    tasks.append(asyncio.create_task(server.serve()))
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(run())

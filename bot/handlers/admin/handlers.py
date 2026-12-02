from aiogram import Router

from utils.admin_check import AdminFilter

from bot.handlers.admin.panel import router as _panel_router
from bot.handlers.admin.misc import router as _misc_router
from bot.handlers.admin.incidents import router as _incidents_router
from bot.handlers.admin.subscriptions import router as _subscriptions_router

router = Router(name="admin")
router.message.filter(AdminFilter())
router.callback_query.filter(AdminFilter())

router.include_router(_panel_router)
router.include_router(_misc_router)
router.include_router(_incidents_router)
router.include_router(_subscriptions_router)

CATALOG = {
    "help.home": {
        "en": ("<b>Help — Project 1984</b>\n\n"
               "Pick a section to see its commands:"),
        "ru": ("<b>Справка — Project 1984</b>\n\n"
               "Выберите раздел, чтобы посмотреть команды:"),
    },
    "help.btn.close": {"en": "Close", "ru": "Закрыть"},
    "help.btn.back": {"en": "‹ Back", "ru": "‹ Назад"},
    "help.sec.osu.label": {"en": "osu!", "ru": "osu!"},
    "help.sec.osu.body": {
        "en": ("<b>Basic commands</b>\n\n"
               "<code>pf</code> — your profile card\n"
               "<code>rs</code> — last played beatmap, any mode (<code>rs taiko</code>, <code>rs m</code> for one)\n"
               "<code>tpp</code> — your top plays\n"
               "<code>tp [N] [name]</code> — top play #N as a card (<code>tp 3</code>, <code>tp mania 1</code>)\n"
               "<code>update [name]</code> — what changed since the last update: pp, rank and new top plays\n"
               "<code>lb</code> — group leaderboard\n"
               "<code>rk [mode]</code> — the group ranked by pp in osu!, taiko, catch or mania\n"
               "<code>mt</code> — your osu! team\n"
               "<code>tm [nickname / @tag]</code> — your team, a player's team (or reply to their message) or a team by its tag\n"
               "<code>find &lt;nickname&gt;</code> — who in this group linked that osu! account\n"
               "<code>lbm [id/link]</code> — group map leaderboard with stable and lazer tabs\n"
               "Send an osu! map or score link to open its card.\n"
               "<code>map &lt;accuracy&gt; [mods]</code> — estimate PP in reply to a card\n"
               "<code>tt</code> — title collection\n"
               "<code>st &lt;title&gt;</code> — wear one, <code>st off</code> to "
               "take it off\n"
               "<code>rf</code> — forced synchronization with the osu! API"),
        "ru": ("<b>Основные команды</b>\n\n"
               "<code>pf</code> — карточка твоего профиля\n"
               "<code>rs</code> — последняя сыгранная карта в любом режиме (<code>rs taiko</code>, <code>rs m</code> — в одном)\n"
               "<code>tpp</code> — твои топ-плеи\n"
               "<code>tp [N] [ник]</code> — топ-плей №N карточкой (<code>tp 3</code>, <code>tp mania 1</code>)\n"
               "<code>update [ник]</code> — что изменилось с прошлого раза: pp, ранг и новое в топе\n"
               "<code>lb</code> — лидерборд беседы\n"
               "<code>rk [режим]</code> — рейтинг беседы по pp в osu!, taiko, catch или mania\n"
               "<code>mt</code> — твоя команда osu!\n"
               "<code>tm [ник / @тег]</code> — твоя команда, команда игрока (или ответом на его сообщение) или команда по тегу\n"
               "<code>find &lt;ник&gt;</code> — кто в беседе привязал этот osu!-аккаунт\n"
               "<code>lbm [id/ссылка]</code> — лидерборд карты в беседе, вкладки stable и lazer\n"
               "Отправь ссылку osu! на карту или скор, чтобы открыть карточку.\n"
               "<code>map &lt;точность&gt; [моды]</code> — оценить PP ответом на карточку\n"
               "<code>tt</code> — коллекция титулов\n"
               "<code>st &lt;титул&gt;</code> — надеть титул, "
               "<code>st снять</code> — снять\n"
               "<code>rf</code> — принудительная синхронизация с osu! API"),
    },

    "start.welcome": {
        "en": ("<b>1984 | Global & Competitive</b>\n"
               "{sep}\n\n"
               "Welcome, <b>{name}</b>.\n"
               "You've been granted access to the surveillance system.\n\n"
               "<b>Quick start:</b>\n"
               "• <code>register [nickname]</code> — Link your osu! account\n"
               "• <code>pf</code> — Stats and rank\n"
               "• <code>rs</code> — Last played beatmap, any mode (<code>rs taiko</code>, <code>rs m</code> for one)\n"
               "• <code>tpp</code> — Top plays\n"
               "• <code>tt</code> — Title collection\n"
               "• <code>lb</code> — Leaderboard\n"
               "• <code>help</code> — Full list of directives\n\n"
               "<i>Big Brother is watching your rank.</i>"),
        "ru": ("<b>1984 | Global & Competitive</b>\n"
               "{sep}\n\n"
               "Добро пожаловать, <b>{name}</b>.\n"
               "Вам предоставлен доступ к системе наблюдения.\n\n"
               "<b>Быстрый старт:</b>\n"
               "• <code>register [никнейм]</code> — Привязать osu! аккаунт\n"
               "• <code>pf</code> — Статистика и ранг\n"
               "• <code>rs</code> — Последняя сыгранная карта в любом режиме (<code>rs taiko</code>, <code>rs m</code> — в одном)\n"
               "• <code>tpp</code> — Топ-плеи\n"
               "• <code>tt</code> — Коллекция титулов\n"
               "• <code>lb</code> — Таблица лидеров\n"
               "• <code>help</code> — Полный список директив\n\n"
               "<i>Большой Брат следит за вашим рангом.</i>"),
    },

    "help.sec.account.label": {"en": "Account", "ru": "Аккаунт"},
    "help.sec.account.body": {
        "en": ("<b>Account</b>\n\n"
               "<code>reg [name]</code> — register your osu! account in a group\n"
               "<code>link</code> — link osu! via OAuth\n"
               "<code>relink</code> — re-link OAuth (keeps your progress)\n"
               "<code>unlink</code> — unlink the account (30-day cooldown)\n"
               "<code>sts</code> — language, command mode, titles and render skin\n"
               "<code>group</code> / <code>switch</code> — pick which group a "
               "direct message counts for\n\n"
               "<b>Replay videos</b>\n"
               "Send an <code>.osr</code> from osu!standard or osu!mania to the bot. "
               "In a DM, choose a group first. A worker from that group renders the video and the bot sends it back in the DM.\n"
               "Send an <code>.osk</code> or skin ZIP to use it for renders.\n"
               "Witness in Dossier can post a play to a shared group with buttons for the map and its leaderboard.\n\n"
               "<code>start</code> / <code>help</code> — greeting / this help"),
        "ru": ("<b>Аккаунт</b>\n\n"
               "<code>reg [ник]</code> — зарегистрировать osu!-аккаунт в беседе\n"
               "<code>link</code> — привязать osu! аккаунт через OAuth\n"
               "<code>relink</code> — перепривязать OAuth (без потери прогресса)\n"
               "<code>unlink</code> — отвязать аккаунт (откат 30 дней)\n"
               "<code>sts</code> — язык, режим команд, титулы и скин для рендера\n"
               "<code>group</code> / <code>switch</code> — выбрать, за какую "
               "беседу считается переписка в личке\n\n"
               "<b>Видео из реплеев</b>\n"
               "Отправь боту <code>.osr</code> из osu!standard или osu!mania. "
               "В личке сначала выбери беседу. Воркер из неё отрендерит видео, и бот пришлёт его в личку.\n"
               "Отправь <code>.osk</code> или ZIP со скином, чтобы использовать его для рендера.\n"
               "Witness в Dossier может отправить скор в общую беседу с кнопками карты и её лидерборда.\n\n"
               "<code>start</code> / <code>help</code> — приветствие / эта справка"),
    },

}

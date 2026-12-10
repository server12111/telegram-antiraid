from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText, SendDocument, SendMessage
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from aiogram.utils.formatting import Bold, CustomEmoji, Text

# Custom emoji and alternative glyphs from the supplied Animated Emoji.html.
PALETTE = {
    "brand": ("🎯", "5350460637182993292"),
    "home": ("🏠", "5465226866321268133"),
    "channel": ("📣", "5469903029144657419"),
    "group": ("👥", "5372926953978341366"),
    "profile": ("👤", "5373012449597335010"),
    "scan": ("🔍", "5188217332748527444"),
    "review": ("👀", "5424885441100782420"),
    "incident": ("🔔", "5242628160297641831"),
    "stats": ("📊", "5431577498364158238"),
    "trend": ("📈", "5373001317042101552"),
    "journal": ("📝", "5334882760735598374"),
    "archive": ("📁", "5433653135799228968"),
    "settings": ("🧰", "5449428597922079323"),
    "yes": ("✅", "5427009714745517609"),
    "no": ("❌", "5465665476971471368"),
    "close": ("✖️", "5226660202035554522"),
    "refresh": ("🔄", "5264727218734524899"),
    "add": ("➕", "5226945370684140473"),
    "help": ("❓", "5467666648263564704"),
    "export": ("📤", "5433614747381538714"),
    "link": ("🔗", "5375129357373165375"),
    "message": ("💬", "5465300082628763143"),
}
ALTERNATIVE_EMOJI = {identifier: glyph for glyph, identifier in PALETTE.values()}

BUTTON_DESIGN = {
    "home": ("home", None),
    "help": ("help", None),
    "connect": ("add", "success"),
    "chat": ("message", "primary"),
    "scan": ("scan", "primary"),
    "newscan": ("scan", "success"),
    "scanjob": ("refresh", "primary"),
    "pause": ("close", None),
    "resume": ("yes", "success"),
    "cancel": ("close", "danger"),
    "export": ("export", "success"),
    "clusters": ("group", "primary"),
    "cluster": ("group", "primary"),
    "profiles": ("profile", "primary"),
    "review": ("review", "primary"),
    "inspect": ("profile", "primary"),
    "incidents": ("incident", "primary"),
    "incident": ("incident", "primary"),
    "stats": ("stats", "primary"),
    "campaigns": ("channel", "primary"),
    "journal": ("archive", "primary"),
    "settings": ("settings", None),
    "mode": ("settings", "primary"),
    "disconnect": ("no", "danger"),
    "purge": ("no", "danger"),
    "cancelpurge": ("close", None),
    "modcancel": ("close", None),
    "prepareban": ("no", "danger"),
    "prepareremove": ("no", "danger"),
    "dismiss": ("yes", "success"),
    "approve": ("yes", "success"),
    "adminadd": ("add", "primary"),
    "adminok": ("yes", "success"),
    "admincancel": ("close", None),
    "opaccount": ("profile", "primary"),
    "opselect": ("profile", "primary"),
    "opqr": ("link", "primary"),
    "opstatus": ("refresh", "primary"),
    "opaudit": ("export", "success"),
    "opmembers": ("group", "primary"),
    "opreport": ("refresh", "primary"),
    "verify": ("yes", "success"),
}


def screen(icon: str, title: str, body: str | Text = "") -> Text:
    glyph, identifier = PALETTE[icon]
    heading = Text(CustomEmoji(glyph, custom_emoji_id=identifier), "  ", Bold(title))
    return Text(heading, "\n\n", body) if body else heading


def field(label: str, value: str | int) -> Text:
    return Text(Bold(label), " · ", str(value))


def inline_button(
    label: str, *, icon: str, style: str | None = None, **action
) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=label, icon_custom_emoji_id=PALETTE[icon][1], style=style, **action
    )


def keyboard(
    *groups: list[tuple[str, str] | InlineKeyboardButton],
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                button
                if isinstance(button, InlineKeyboardButton)
                else _callback_button(*button)
                for button in group
            ]
            for group in groups
            if group
        ]
    )


def _callback_button(label: str, payload: str) -> InlineKeyboardButton:
    action, *parts = payload.split(":")
    if label in {"Назад", "Далее", "К чату"}:
        icon, style = "refresh", None
    elif action == "list":
        icon, style = ("channel" if parts[0] == "c" else "group"), "primary"
    elif action == "feedback":
        icon, style = (
            ("incident", "danger") if parts[-1] == "attack" else ("trend", "success")
        )
    elif action == "toggle":
        icon, style = ("yes", "success") if parts[-1] == "0" else ("close", None)
    else:
        icon, style = BUTTON_DESIGN.get(action, ("message", None))
    return inline_button(label, icon=icon, style=style, callback_data=payload)


def chat_picker_button(label: str, *, channel: bool, **options) -> KeyboardButton:
    return KeyboardButton(
        text=label,
        style="primary",
        icon_custom_emoji_id=PALETTE["channel" if channel else "group"][1],
        **options,
    )


class PremiumEmojiFallback(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as issue:
            reason = issue.message.lower().replace("_", " ")
            if not isinstance(
                method, (SendMessage, EditMessageText, SendDocument)
            ) or not any(
                marker in reason
                for marker in ("emoji", "button icon", "premium", "entity text invalid")
            ):
                raise
            updates = _without_premium(method)
            if not updates:
                raise
        return await make_request(bot, method.model_copy(update=updates))


def _without_premium(method) -> dict:
    updates = {}
    entity_key = "caption_entities" if isinstance(method, SendDocument) else "entities"
    entities = getattr(method, entity_key) or []
    standard = [entity for entity in entities if entity.type != "custom_emoji"]
    if len(standard) != len(entities):
        updates[entity_key] = standard
    markup = method.reply_markup
    if isinstance(markup, (InlineKeyboardMarkup, ReplyKeyboardMarkup)):
        field_name = (
            "inline_keyboard"
            if isinstance(markup, InlineKeyboardMarkup)
            else "keyboard"
        )
        buttons = getattr(markup, field_name)
        if any(button.icon_custom_emoji_id for row in buttons for button in row):
            updates["reply_markup"] = markup.model_copy(
                update={
                    field_name: [
                        [_standard_button(button) for button in row] for row in buttons
                    ]
                }
            )
    return updates


def _standard_button(button: InlineKeyboardButton | KeyboardButton):
    identifier = button.icon_custom_emoji_id
    if identifier is None:
        return button
    glyph = ALTERNATIVE_EMOJI.get(identifier)
    return button.model_copy(
        update={
            "icon_custom_emoji_id": None,
            "text": f"{glyph} {button.text}" if glyph else button.text,
        }
    )

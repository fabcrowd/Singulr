"""Every refusal the fake can make, with where the behaviour comes from.

`doc_quote` is copied from https://core.telegram.org/bots/api. `field_knowledge` marks
behaviour that page does not state; those descriptions and codes are not verified against
live Telegram.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    rule_id: str
    error_code: int
    description: str
    doc_quote: str = ""
    field_knowledge: bool = False
    note: str = ""


class Refusal(Exception):
    """Raised by a Bot API method; rendered as {"ok": false, ...}."""

    def __init__(self, rule_id: str, detail: str = "", parameters: dict | None = None) -> None:
        self.parameters = parameters
        self.rule = RULES[rule_id]
        self.description = self.rule.description + (f": {detail}" if detail else "")
        super().__init__(self.description)


_ADMIN_RIGHTS = (
    "The bot must be an administrator in the chat for this to work and must have the "
    "appropriate administrator rights."
)
_JOIN_RIGHT = (
    "The bot must be an administrator in the chat for this to work and must have the "
    "can_invite_users administrator right."
)

_RULE_LIST = [
    Rule(
        "chat.upgraded", 400, "Bad Request: group chat was upgraded to a supergroup chat",
        doc_quote="The group has been migrated to a supergroup with the specified identifier.",
        note="ResponseParameters.migrate_to_chat_id. The wording of the description is field "
        "knowledge. Observed live: getChatMember(old id, the bot itself) is still answered.",
    ),
    Rule(
        "flood.retry_after", 429, "Too Many Requests: retry later",
        doc_quote=(
            "In case of exceeding flood control, the number of seconds left to wait before "
            "the request can be repeated"
        ),
        note="ResponseParameters.retry_after. Only sent when a test arms it; no real limit "
        "is modelled.",
    ),
    Rule(
        "auth.bad_token", 401, "Unauthorized",
        field_knowledge=True, note="A request with a token the server does not know.",
    ),
    Rule(
        "request.bad_parameter", 400, "Bad Request: invalid parameter",
        field_knowledge=True, note="A required parameter is missing or has the wrong type.",
    ),
    Rule(
        "join.not_enough_rights", 400, "Bad Request: not enough rights",
        doc_quote=_JOIN_RIGHT,
    ),
    Rule(
        "invite.not_enough_rights", 400,
        "Bad Request: not enough rights to manage chat invite link",
        doc_quote=(
            "Use this method to create an additional invite link for a chat. The bot must "
            "be an administrator in the chat for this to work and must have the "
            "appropriate administrator rights."
        ),
        note="Which right (can_invite_users) and the wording are field knowledge.",
    ),
    Rule(
        "join.no_pending_request", 400, "Bad Request: HIDE_REQUESTER_MISSING",
        field_knowledge=True, note="Approve or decline with no pending request.",
    ),
    Rule(
        "join.already_participant", 400, "Bad Request: USER_ALREADY_PARTICIPANT",
        field_knowledge=True, note="Approve for a user who is already a member.",
    ),
    Rule(
        "join.user_banned", 400, "Bad Request: user is banned from the chat",
        doc_quote=(
            "In the case of supergroups and channels, the user will not be able to return "
            "to the chat on their own using invite links, etc., unless unbanned first."
        ),
        note="Refused by the control API: Telegram never creates the join request.",
    ),
    Rule(
        "restrict.not_supergroup", 400,
        "Bad Request: method is available only for supergroups",
        doc_quote="Use this method to restrict a user in a supergroup.",
    ),
    Rule(
        "restrict.not_enough_rights", 400,
        "Bad Request: not enough rights to restrict/unrestrict chat member",
        doc_quote=(
            "The bot must be an administrator in the supergroup for this to work and must "
            "have the appropriate administrator rights."
        ),
    ),
    Rule(
        "ban.not_enough_rights", 400,
        "Bad Request: not enough rights to restrict/unrestrict chat member",
        doc_quote=_ADMIN_RIGHTS,
    ),
    Rule(
        "ban.private_chat", 400, "Bad Request: can't ban members in private chats",
        doc_quote="Use this method to ban a user in a group, a supergroup or a channel.",
    ),
    Rule(
        "member.target_is_admin", 400, "Bad Request: user is an administrator of the chat",
        field_knowledge=True, note="Restrict or ban aimed at an administrator or the owner.",
    ),
    Rule(
        "send.blocked_by_user", 403, "Forbidden: bot was blocked by the user",
        field_knowledge=True, note="Any message to a person who blocked the bot.",
    ),
    Rule(
        "send.no_private_chat", 403,
        "Forbidden: bot can't initiate conversation with a user",
        doc_quote=(
            "The bot can use this identifier for 5 minutes to send messages until the join "
            "request is processed, assuming no other administrator contacted the user."
        ),
        field_knowledge=True,
        note="The page states the window; that sending outside it fails is field knowledge.",
    ),
    Rule(
        "send.channel_without_post_right", 400,
        "Bad Request: need administrator rights in the channel chat",
        doc_quote=(
            "True, if the administrator can post messages in the channel, approve suggested "
            "posts, or access channel statistics; for channels only"
        ),
    ),
    Rule(
        "text.empty", 400, "Bad Request: message text is empty",
        doc_quote="Text of the message to be sent, 1-4096 characters after entities parsing",
    ),
    Rule(
        "text.too_long", 400, "Bad Request: message is too long",
        doc_quote="Text of the message to be sent, 1-4096 characters after entities parsing",
    ),
    Rule(
        "markup.callback_data", 400, "Bad Request: BUTTON_DATA_INVALID",
        doc_quote=(
            "Data to be sent in a callback query to the bot when the button is pressed, "
            "1-64 bytes"
        ),
    ),
    Rule(
        "parse.markdown", 400, "Bad Request: can't parse entities",
        doc_quote=(
            "To escape characters '_', '*', '`', '[' outside of an entity, prepend the "
            "character '\\' before them."
        ),
    ),
    Rule(
        "parse.markdown_v2", 400, "Bad Request: can't parse entities",
        doc_quote=(
            "In all other places characters '_', '*', '[', ']', '(', ')', '~', '`', '>', "
            "'#', '+', '-', '=', '|', '{', '}', '.', '!' must be escaped with the preceding "
            "character '\\'."
        ),
    ),
    Rule(
        "parse.html", 400, "Bad Request: can't parse entities",
        doc_quote="Only the tags mentioned above are currently supported.",
    ),
    Rule(
        "parse.unknown_mode", 400, "Bad Request: unsupported parse_mode",
        field_knowledge=True, note="parse_mode other than Markdown, MarkdownV2 or HTML.",
    ),
    Rule(
        "chat.not_found", 400, "Bad Request: chat not found",
        field_knowledge=True, note="Unknown chat, or one the bot has never seen.",
    ),
    Rule(
        "chat.user_not_found", 400, "Bad Request: PARTICIPANT_ID_INVALID",
        field_knowledge=True, note="getChatMember and member methods for an unknown user.",
    ),
    Rule(
        "chat.bot_removed", 403, "Forbidden: bot was kicked from the chat",
        field_knowledge=True, note="Any call naming a chat the bot was removed from.",
    ),
    Rule(
        "chat.bot_not_member", 403, "Forbidden: bot is not a member of the chat",
        field_knowledge=True, note="Posting to or moderating a chat the bot is not in.",
    ),
    Rule(
        "chat.private_has_no_admins", 400,
        "Bad Request: there are no administrators in the private chat",
        field_knowledge=True,
    ),
    Rule(
        "callback.unknown_query", 400,
        "Bad Request: query is too old and response timeout expired or query ID is invalid",
        field_knowledge=True, note="Unknown or already answered callback query.",
    ),
    Rule(
        "edit.message_not_found", 400, "Bad Request: message to edit not found",
        field_knowledge=True,
    ),
    Rule(
        "edit.not_modified", 400, "Bad Request: message is not modified",
        field_knowledge=True, note="New text and markup equal the current ones.",
    ),
    Rule(
        "delete.message_not_found", 400, "Bad Request: message to delete not found",
        field_knowledge=True,
    ),
]

RULES: dict[str, Rule] = {rule.rule_id: rule for rule in _RULE_LIST}

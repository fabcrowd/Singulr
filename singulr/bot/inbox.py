"""Persist join updates before the single Telegram poller advances its offset."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, update
from telegram import Update

from singulr import db
from singulr.models import JoinInbox
from singulr.services.action_log import Action, person_name, record_action
from singulr.services.waiting import NOT_REMOVED, UNDECIDED, recover_decisions

logger = logging.getLogger(__name__)

_INTERRUPTED = {
    UNDECIDED: "A decision was interrupted by a restart.",
    NOT_REMOVED: "A refusal was interrupted by a restart.",
}


class JoinQueue(asyncio.Queue):
    def __init__(self, bot):
        super().__init__()
        self.bot = bot
        prefix = bot.token.partition(":")[0]
        self.bot_id = int(prefix) if prefix.isdigit() else 0

    async def put(self, item):
        if isinstance(item, Update) and item.chat_join_request:
            request = item.chat_join_request
            # Never persist invite URLs, bios or unrelated Telegram fields.
            payload = json.dumps({
                "update_id": item.update_id,
                "chat_join_request": {
                    "chat": {"id": request.chat.id, "type": request.chat.type},
                    "date": int(request.date.timestamp()),
                    "from": {
                        key: value for key, value in request.from_user.to_dict().items()
                        if key in {"id", "is_bot", "first_name", "last_name", "username", "language_code"}
                    },
                    "user_chat_id": request.user_chat_id,
                },
            })
            delay = 1
            # A commit can succeed and still raise, so a retry may find this call's own row.
            stored_here = False
            while True:
                try:
                    async with db.SessionLocal() as session:
                        if await session.get(JoinInbox, (self.bot_id, item.update_id)):
                            if not stored_here:
                                return
                            break
                        session.add(JoinInbox(
                            bot_id=self.bot_id, update_id=item.update_id, payload=payload
                        ))
                        stored_here = True
                        await session.commit()
                    break
                except Exception as error:
                    # Raising would end polling. Log the type only: database
                    # error messages can carry the payload.
                    logger.error(
                        "Join update %s not stored (%s); retrying in %ss",
                        item.update_id, type(error).__name__, delay,
                    )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)
        await super().put(item)

    async def restore(self):
        async with db.SessionLocal() as session:
            interrupted = await recover_decisions(session)
            await session.execute(delete(JoinInbox).where(
                JoinInbox.finished < datetime.now(UTC) - timedelta(days=7)
            ))
            rows = await session.scalars(select(JoinInbox.payload).where(
                JoinInbox.bot_id == self.bot_id, JoinInbox.finished.is_(None)
            ).order_by(JoinInbox.update_id))
            pending = list(rows)
            await session.commit()
        # After the commit that put them on the admins' list.
        for person in interrupted:
            await record_action(
                Action.HELD,
                channel_id=person.channel_id,
                subject_id=person.user_id,
                subject_name=person_name(person.name, person.username),
                reason=_INTERRUPTED[person.kind],
            )
        for payload in pending:
            await super().put(Update.de_json(json.loads(payload), self.bot))

    async def finish(self, update_id):
        async with db.SessionLocal() as session:
            await session.execute(update(JoinInbox).where(
                JoinInbox.bot_id == self.bot_id, JoinInbox.update_id == update_id
            ).values(payload=None, finished=datetime.now(UTC)))
            await session.commit()

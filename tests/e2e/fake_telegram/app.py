"""HTTP layer: decode Bot API requests, dispatch, log, and mount the control API."""

from __future__ import annotations

import json
from urllib.parse import parse_qsl

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from fake_telegram.control import control_router
from fake_telegram.methods import METHODS
from fake_telegram.rules import RULES, Refusal
from fake_telegram.state import State

# Sent as plain strings; every other form value is JSON-encoded by python-telegram-bot.
_STRING_PARAMS = {"text", "parse_mode", "callback_query_id", "url"}


async def _decode(request: Request) -> dict:
    body = await request.body()
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        return json.loads(body or b"{}")
    if content_type.startswith("multipart/"):
        raw = dict(await request.form())
    else:
        raw = dict(parse_qsl(body.decode("utf-8"), keep_blank_values=True))
    raw |= dict(request.query_params)
    params = {}
    for key, value in raw.items():
        if key in _STRING_PARAMS:
            params[key] = value
            continue
        try:
            params[key] = json.loads(value)
        except (TypeError, ValueError):
            params[key] = value
    return params


def _error(code: int, description: str, parameters: dict | None = None) -> JSONResponse:
    body = {"ok": False, "error_code": code, "description": description}
    if parameters:
        body["parameters"] = parameters
    return JSONResponse(body, status_code=code)


def create_app(token: str) -> FastAPI:
    state = State(token)
    app = FastAPI()
    app.include_router(control_router(state))

    @app.api_route("/bot{given_token}/{method_name}", methods=["GET", "POST"])
    async def bot_api(given_token: str, method_name: str, request: Request) -> JSONResponse:
        params = await _decode(request)
        entry = {"method": method_name, "params": params, "ok": False}
        if method_name != "getUpdates":
            state.call_log.append(entry)

        def refuse(
            code: int, description: str, rule_id: str | None, parameters: dict | None = None
        ) -> JSONResponse:
            entry.update(error_code=code, description=description, rule_id=rule_id)
            if method_name == "getUpdates":
                state.call_log.append(entry)
            return _error(code, description, parameters)

        if given_token != state.token:
            rule = RULES["auth.bad_token"]
            return refuse(rule.error_code, rule.description, rule.rule_id)
        if method_name not in METHODS:
            state.unknown_calls.append({"method": method_name, "reason": "unknown method"})
            return refuse(404, "Not Found: method not implemented by the fake", None)
        handler, known = METHODS[method_name]
        unknown = sorted(set(params) - known)
        if unknown:
            state.unknown_calls.append({"method": method_name, "reason": f"unknown {unknown}"})
            return refuse(400, f"Bad Request: fake does not know parameters {unknown}", None)
        try:
            new_id = state.migrated.get(params.get("chat_id"))
            # Seen live: the bot can still look itself up under the old id.
            about_itself = (
                method_name == "getChatMember" and params.get("user_id") == state.bot_id
            )
            if new_id is not None and not about_itself:
                raise Refusal("chat.upgraded", parameters={"migrate_to_chat_id": new_id})
            result = await handler(state, params)
        except Refusal as refusal:
            return refuse(
                refusal.rule.error_code, refusal.description, refusal.rule.rule_id,
                refusal.parameters,
            )
        except Exception as exc:  # noqa: BLE001 - a fake bug must fail the test, visibly
            state.unknown_calls.append({"method": method_name, "reason": f"fake error {exc!r}"})
            return refuse(500, f"fake error: {exc!r}", None)
        entry["ok"] = True
        return JSONResponse({"ok": True, "result": result})

    return app

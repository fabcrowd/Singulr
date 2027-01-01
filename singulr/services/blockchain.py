"""On-chain ban registry client.

Reads (isBanned, getReputation) fail closed: when the chain is configured but
unreachable, verification pauses rather than letting unknown actors through.
Writes (registerFingerprint, recordBan, overturnBan) are best-effort: a chain
outage must never block a local ban from landing.

All web3 calls are synchronous HTTP under the hood, so they run in a worker
thread to keep the bot event loop responsive.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from singulr.config import get_settings
from singulr.domain.ban_taxonomy import BanCategory, BanSeverity
from singulr.domain.chain_mapping import (
    CATEGORY_FROM_CHAIN,
    SEVERITY_FROM_CHAIN,
    STATUS_FROM_CHAIN,
    category_to_chain,
    channel_id_to_chain,
    severity_to_chain,
)

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ARTIFACT_PATH = (
    _REPO_ROOT
    / "artifacts"
    / "contracts"
    / "BanRegistry.sol"
    / "BanRegistry.json"
)

# How many of a fingerprint's latest registry records are read.
BAN_HISTORY_LIMIT = 50


class ChainUnavailableError(Exception):
    """Raised when chain reads are required but RPC or contract init failed."""


def invalid_chain_settings(settings) -> list[tuple[str, str]]:
    """Each chain variable that cannot be read, with the type of the error; empty if chain off."""
    if not settings.chain_enabled:
        return []
    from eth_account import Account
    from web3 import Web3

    invalid = []
    for name, value, parse in (
        ("CONTRACT_ADDRESS", settings.contract_address, Web3.to_checksum_address),
        ("WALLET_PRIVATE_KEY", settings.wallet_private_key, Account.from_key),
    ):
        try:
            parse(value)
        except Exception as exc:  # noqa: BLE001
            # The message can quote the value, and one of them is a key: only the type leaves here.
            invalid.append((name, type(exc).__name__))
    return invalid


class ChainClient:
    """Thin wrapper around BanRegistry contract."""

    def __init__(self) -> None:
        settings = get_settings()
        self._configured = settings.chain_enabled
        self._chain_id = settings.chain_id
        self._w3 = None
        self._contract = None
        self._account = None
        if self._configured:
            self._init_web3(settings)

    def _init_web3(self, settings) -> None:
        """Lazy-init web3 contract and signing account when chain is configured."""
        try:
            from web3 import Web3

            self._w3 = Web3(Web3.HTTPProvider(settings.chain_rpc))
            if _ARTIFACT_PATH.exists():
                artifact = json.loads(_ARTIFACT_PATH.read_text(encoding="utf-8"))
                self._contract = self._w3.eth.contract(
                    address=Web3.to_checksum_address(settings.contract_address),
                    abi=artifact["abi"],
                )
            if settings.wallet_private_key:
                from eth_account import Account

                self._account = Account.from_key(settings.wallet_private_key)
        except Exception:
            self._w3 = None
            self._contract = None
            self._account = None

    @property
    def missing_artifact(self) -> Path | None:
        """The ABI file, when the chain is configured and the file is not there."""
        if self._configured and not _ARTIFACT_PATH.exists():
            return _ARTIFACT_PATH
        return None

    @property
    def enabled(self) -> bool:
        """True when chain integration is configured or a contract is injected."""
        return self._configured or self._contract is not None

    @property
    def reads_required(self) -> bool:
        """True when env expects on-chain ban registry reads at verify time."""
        return self._configured

    @property
    def reads_available(self) -> bool:
        """True when the contract client initialized successfully."""
        return self._contract is not None

    @property
    def writes_available(self) -> bool:
        """True when the client can sign and broadcast registry transactions."""
        return self._contract is not None and self._w3 is not None and self._account is not None

    def _fp_bytes32(self, fingerprint_hash: str) -> bytes:
        """Normalize fingerprint hash to bytes32 for contract calls."""
        value = fingerprint_hash.lower()
        if value.startswith("0x"):
            value = value[2:]
        return bytes.fromhex(value.zfill(64))

    def _require_reads(self) -> None:
        """Fail closed when chain is configured but reads are unavailable."""
        if self._configured and not self._contract:
            raise ChainUnavailableError("chain contract unavailable")

    async def is_banned(self, fingerprint_hash: str) -> bool:
        """Return True when fingerprint is on-chain banned."""
        if not self._configured:
            return False
        self._require_reads()
        assert self._contract is not None
        fn = self._contract.functions.isBanned(self._fp_bytes32(fingerprint_hash))
        try:
            return bool(await asyncio.to_thread(fn.call))
        except Exception as exc:
            raise ChainUnavailableError("chain rpc error") from exc

    async def get_reputation(self, fingerprint_hash: str) -> dict[str, int]:
        """Return aggregated on-chain score and active ban count."""
        if not self._configured:
            return {"score": 0, "active_bans": 0}
        self._require_reads()
        assert self._contract is not None
        fn = self._contract.functions.getReputation(self._fp_bytes32(fingerprint_hash))
        try:
            score, active_bans = await asyncio.to_thread(fn.call)
        except Exception as exc:
            raise ChainUnavailableError("chain rpc error") from exc
        return {"score": int(score), "active_bans": int(active_bans)}

    async def get_ban_history(
        self, fingerprint_hash: str, limit: int = BAN_HISTORY_LIMIT
    ) -> list[dict]:
        """Structured on-chain ban records for admin origin-story display.

        Card enrichment only — any failure returns [] rather than raising, so
        a chain hiccup can never break the decision gate.
        """
        if not self._configured or self._contract is None:
            return []
        fp = self._fp_bytes32(fingerprint_hash)
        try:
            length = int(
                await asyncio.to_thread(self._contract.functions.banHistoryLength(fp).call)
            )
            entries: list[dict] = []
            for index in range(max(0, length - limit), length):
                record = await asyncio.to_thread(
                    self._contract.functions.getBanRecord(fp, index).call
                )
                _, category, severity, status, channel_id, banned_at = record
                entries.append(
                    {
                        "category": CATEGORY_FROM_CHAIN[int(category)].value,
                        "severity": SEVERITY_FROM_CHAIN[int(severity)].value,
                        "status": STATUS_FROM_CHAIN.get(int(status), "active"),
                        "channel_id": int(channel_id),
                        "banned_at": int(banned_at),
                    }
                )
            return entries
        except Exception as exc:  # noqa: BLE001 — display enrichment is best-effort
            logger.warning("Chain ban history read failed: %s", exc)
            return []

    def _send_transaction_sync(self, fn) -> str:
        """Build, sign, and broadcast a contract write; returns 0x-prefixed tx hash."""
        assert self._w3 is not None and self._account is not None
        tx = fn.build_transaction(
            {
                "from": self._account.address,
                "nonce": self._w3.eth.get_transaction_count(self._account.address, "pending"),
                "chainId": self._chain_id,
            }
        )
        signed = self._account.sign_transaction(tx)
        tx_hash = self._w3.eth.send_raw_transaction(signed.raw_transaction)
        hex_hash = tx_hash.hex() if hasattr(tx_hash, "hex") else str(tx_hash)
        return hex_hash if hex_hash.startswith("0x") else f"0x{hex_hash}"

    async def _broadcast(self, fn, label: str) -> str | None:
        """Best-effort transaction send; local ban flows never fail on chain errors."""
        try:
            return await asyncio.to_thread(self._send_transaction_sync, fn)
        except Exception as exc:  # noqa: BLE001 — network writes are best-effort
            logger.warning("Chain %s transaction failed: %s", label, exc)
            return None

    async def register_fingerprint(self, fingerprint_hash: str, channel_id: int) -> str | None:
        """Register fingerprint on-chain; returns tx hash or None when disabled."""
        if not self.writes_available:
            return None
        assert self._contract is not None
        fp = self._fp_bytes32(fingerprint_hash)
        # The contract reverts on re-registration, so check first.
        try:
            registered, _, _ = await asyncio.to_thread(
                self._contract.functions.fingerprints(fp).call
            )
        except Exception as exc:  # noqa: BLE001 — best-effort write path
            logger.warning("Chain fingerprints lookup failed: %s", exc)
            return None
        if registered:
            return None
        fn = self._contract.functions.registerFingerprint(fp, channel_id_to_chain(channel_id))
        return await self._broadcast(fn, "registerFingerprint")

    async def record_ban(
        self,
        fingerprint_hash: str,
        stylometry_hash: str | None,
        channel_id: int,
        *,
        category: BanCategory = BanCategory.OTHER,
        severity: BanSeverity = BanSeverity.MEDIUM,
    ) -> tuple[str, int] | None:
        """Record structured ban on-chain.

        Returns ``(tx_hash, ban_index)`` or None when disabled/failed. The ban
        index is the append slot in the fingerprint's on-chain history array,
        captured so a later overturn targets the correct record rather than
        index 0 (which would corrupt the shared registry).
        """
        if not self.writes_available:
            return None
        assert self._contract is not None
        fp = self._fp_bytes32(fingerprint_hash)
        ban_index = await self._ban_history_length(fp)
        fn = self._contract.functions.recordBan(
            fp,
            category_to_chain(category),
            severity_to_chain(severity),
            channel_id_to_chain(channel_id),
        )
        tx = await self._broadcast(fn, "recordBan")
        if tx is None:
            return None
        return tx, ban_index

    async def _ban_history_length(self, fp: bytes) -> int:
        """Current on-chain ban count for a fingerprint = index of the next append."""
        try:
            return int(await asyncio.to_thread(self._contract.functions.banHistoryLength(fp).call))
        except Exception as exc:  # noqa: BLE001 — best-effort; fall back to append-at-0
            logger.warning("Chain banHistoryLength lookup failed: %s", exc)
            return 0

    async def _active_record_index(self, fp: bytes, channel_id: int, hint: int) -> int | None:
        """Where this community's active record sits, trying ``hint`` first.

        The stored index is read before the record is mined, so two records sent
        close together share it. None when there is no such record to be read.
        """
        try:
            return await self._find_active_record(fp, channel_id, hint)
        except Exception as exc:  # noqa: BLE001 — best-effort write path
            logger.warning("Chain ban record lookup failed: %s", exc)
        return None

    async def _find_active_record(self, fp: bytes, channel_id: int, hint: int) -> int | None:
        """As ``_active_record_index``, but raises when the registry cannot be read."""
        encoded = channel_id_to_chain(channel_id)
        # Not _ban_history_length: it answers 0 for a failed read.
        length = int(await asyncio.to_thread(self._contract.functions.banHistoryLength(fp).call))
        for index in (hint, *range(length)):
            if index >= length:
                continue
            record = await asyncio.to_thread(self._contract.functions.getBanRecord(fp, index).call)
            _, _, _, status, channel, _ = record
            if int(channel) == encoded and STATUS_FROM_CHAIN.get(int(status)) == "active":
                return index
        return None

    async def has_active_record(
        self, fingerprint_hash: str, channel_id: int, hint: int
    ) -> bool | None:
        """Whether this community's record stands; None when the registry cannot be read."""
        assert self._contract is not None
        fp = self._fp_bytes32(fingerprint_hash)
        try:
            return await self._find_active_record(fp, channel_id, hint) is not None
        except Exception as exc:  # noqa: BLE001 — the caller asks again next sweep
            logger.warning("Chain ban record lookup failed: %s", exc)
            return None

    async def overturn_ban(
        self, fingerprint_hash: str, ban_index: int, channel_id: int | None = None
    ) -> str | None:
        """Mark an on-chain ban overturned; returns tx hash or None when not sent.

        With ``channel_id`` the record is looked up by community and ``ban_index``
        is only a hint; without it (rows with no channel) the index is used as is.
        """
        if not self.writes_available:
            return None
        assert self._contract is not None
        fp = self._fp_bytes32(fingerprint_hash)
        if channel_id is not None:
            found = await self._active_record_index(fp, channel_id, ban_index)
            if found is None:
                return None
            ban_index = found
        fn = self._contract.functions.overturnBan(fp, ban_index)
        return await self._broadcast(fn, "overturnBan")

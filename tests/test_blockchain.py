"""Tests for on-chain ban registry client."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from singulr.config import Settings
from singulr.domain.ban_taxonomy import BanCategory, BanSeverity
from singulr.domain.chain_mapping import category_to_chain, severity_to_chain
from singulr.services.blockchain import ChainClient, ChainUnavailableError

_TX_HASH_BYTES = bytes.fromhex("ab" * 32)


def _signing_client(settings: Settings) -> tuple[ChainClient, MagicMock, MagicMock, MagicMock]:
    """ChainClient with mocked contract, w3, and signing account injected."""
    with patch("singulr.services.blockchain.get_settings", return_value=settings):
        client = ChainClient()
    contract = MagicMock()
    w3 = MagicMock()
    account = MagicMock()
    account.address = "0x" + "a" * 40
    w3.eth.get_transaction_count.return_value = 7
    w3.eth.send_raw_transaction.return_value = _TX_HASH_BYTES
    account.sign_transaction.return_value = MagicMock(raw_transaction=b"signed-raw")
    contract.functions.banHistoryLength.return_value.call.return_value = 0
    client._contract = contract
    client._w3 = w3
    client._account = account
    return client, contract, w3, account


@pytest.mark.asyncio
async def test_get_ban_history_returns_structured_entries() -> None:
    """get_ban_history maps on-chain BanRecord tuples to labeled dicts."""
    fingerprint = "0x" + "cd" * 32
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "3" * 64,
    )
    mock_contract = MagicMock()
    mock_contract.functions.banHistoryLength.return_value.call.return_value = 2
    mock_contract.functions.getBanRecord.return_value.call.side_effect = [
        (b"\x00" * 32, 2, 3, 0, 99, 1719999999),
        (b"\x00" * 32, 8, 2, 1, 55, 1720000000),
    ]

    with patch("singulr.services.blockchain.get_settings", return_value=settings):
        client = ChainClient()
        client._contract = mock_contract
        history = await client.get_ban_history(fingerprint)

    assert history[0] == {
        "category": "scam_fraud",
        "severity": "permanent",
        "status": "active",
        "channel_id": 99,
        "banned_at": 1719999999,
    }
    assert history[1]["category"] == "ban_evasion"
    assert history[1]["status"] == "overturned"


@pytest.mark.asyncio
async def test_get_ban_history_empty_when_chain_unconfigured() -> None:
    """No chain config: history read is a silent no-op."""
    settings = Settings(contract_address="", wallet_private_key="")

    with patch("singulr.services.blockchain.get_settings", return_value=settings):
        client = ChainClient()
        history = await client.get_ban_history("0x" + "ab" * 32)

    assert history == []


@pytest.mark.asyncio
async def test_get_ban_history_swallows_rpc_errors() -> None:
    """History enrichment never breaks the gate — RPC errors yield []."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "4" * 64,
    )
    mock_contract = MagicMock()
    mock_contract.functions.banHistoryLength.return_value.call.side_effect = RuntimeError("rpc")

    with patch("singulr.services.blockchain.get_settings", return_value=settings):
        client = ChainClient()
        client._contract = mock_contract
        history = await client.get_ban_history("0x" + "ab" * 32)

    assert history == []


def test_chain_client_disabled_without_contract_address() -> None:
    """Chain is off when contract address is not configured."""
    settings = Settings(contract_address="", wallet_private_key="")

    with patch("singulr.services.blockchain.get_settings", return_value=settings):
        client = ChainClient()

    assert client.enabled is False


@pytest.mark.asyncio
async def test_is_banned_returns_true_when_contract_says_so() -> None:
    """Injected contract isBanned True propagates to ChainClient."""
    fingerprint = "0x" + "ab" * 32
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "1" * 64,
    )

    mock_contract = MagicMock()
    mock_contract.functions.isBanned.return_value.call.return_value = True

    with patch("singulr.services.blockchain.get_settings", return_value=settings):
        client = ChainClient()
        client._contract = mock_contract
        banned = await client.is_banned(fingerprint)

    assert banned is True
    mock_contract.functions.isBanned.assert_called_once()


@pytest.mark.asyncio
async def test_get_reputation_returns_score_and_active_bans() -> None:
    """get_reputation maps contract tuple to score and active_bans."""
    fingerprint = "0x" + "ef" * 32
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "2" * 64,
    )
    mock_contract = MagicMock()
    mock_contract.functions.getReputation.return_value.call.return_value = (150, 2)

    with patch("singulr.services.blockchain.get_settings", return_value=settings):
        client = ChainClient()
        client._contract = mock_contract
        result = await client.get_reputation(fingerprint)

    assert result == {"score": 150, "active_bans": 2}
    mock_contract.functions.getReputation.assert_called_once()


@pytest.mark.asyncio
async def test_record_ban_signs_and_sends_transaction() -> None:
    """record_ban builds, signs, and broadcasts a recordBan transaction."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "3" * 64,
    )
    client, contract, w3, account = _signing_client(settings)

    result = await client.record_ban(
        "0x" + "11" * 32,
        None,
        42,
        category=BanCategory.SCAM_FRAUD,
        severity=BanSeverity.PERMANENT,
    )

    contract.functions.recordBan.assert_called_once_with(
        bytes.fromhex("11" * 32),
        category_to_chain(BanCategory.SCAM_FRAUD),
        severity_to_chain(BanSeverity.PERMANENT),
        42,
    )
    account.sign_transaction.assert_called_once()
    w3.eth.send_raw_transaction.assert_called_once_with(b"signed-raw")
    assert result == ("0x" + "ab" * 32, 0)


@pytest.mark.asyncio
async def test_record_ban_returns_appended_history_index() -> None:
    """The returned ban index is the array slot the new record will occupy."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "3" * 64,
    )
    client, contract, _, _ = _signing_client(settings)
    # Fingerprint already has 2 records on-chain; the new one lands at index 2.
    contract.functions.banHistoryLength.return_value.call.return_value = 2

    result = await client.record_ban("0x" + "11" * 32, None, 42)

    assert result is not None
    _, index = result
    assert index == 2


@pytest.mark.asyncio
async def test_record_ban_encodes_negative_telegram_channel_id() -> None:
    """Negative Telegram channel ids are mapped to uint64 before the contract call."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "3" * 64,
    )
    client, contract, _, _ = _signing_client(settings)

    await client.record_ban("0x" + "11" * 32, None, -1003753514391)

    assert contract.functions.recordBan.call_args.args[3] == 1003753514391


@pytest.mark.asyncio
async def test_record_ban_returns_none_when_broadcast_fails() -> None:
    """Chain write failures are best-effort: log and return None, never raise."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "3" * 64,
    )
    client, _, w3, _ = _signing_client(settings)
    w3.eth.send_raw_transaction.side_effect = OSError("rpc down")

    tx_hash = await client.record_ban("0x" + "11" * 32, None, 42)

    assert tx_hash is None


@pytest.mark.asyncio
async def test_register_fingerprint_sends_transaction_when_new() -> None:
    """register_fingerprint broadcasts when the fingerprint is not yet on-chain."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "3" * 64,
    )
    client, contract, w3, _ = _signing_client(settings)
    contract.functions.fingerprints.return_value.call.return_value = (False, 0, 0)

    tx_hash = await client.register_fingerprint("0x" + "22" * 32, -1003753514391)

    contract.functions.registerFingerprint.assert_called_once_with(
        bytes.fromhex("22" * 32), 1003753514391
    )
    w3.eth.send_raw_transaction.assert_called_once()
    assert tx_hash == "0x" + "ab" * 32


@pytest.mark.asyncio
async def test_register_fingerprint_skips_when_already_registered() -> None:
    """Already-registered fingerprints are not re-sent (contract would revert)."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "3" * 64,
    )
    client, contract, w3, _ = _signing_client(settings)
    contract.functions.fingerprints.return_value.call.return_value = (True, 1700000000, 42)

    tx_hash = await client.register_fingerprint("0x" + "22" * 32, 42)

    contract.functions.registerFingerprint.assert_not_called()
    w3.eth.send_raw_transaction.assert_not_called()
    assert tx_hash is None


@pytest.mark.asyncio
async def test_overturn_ban_signs_and_sends_transaction() -> None:
    """overturn_ban broadcasts an overturnBan transaction and returns its hash."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "3" * 64,
    )
    client, contract, w3, _ = _signing_client(settings)

    tx_hash = await client.overturn_ban("0x" + "33" * 32, 2)

    contract.functions.overturnBan.assert_called_once_with(bytes.fromhex("33" * 32), 2)
    w3.eth.send_raw_transaction.assert_called_once()
    assert tx_hash == "0x" + "ab" * 32


@pytest.mark.asyncio
async def test_writes_skipped_without_signing_account() -> None:
    """No wallet key means read-only mode: writes are silent no-ops."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "3" * 64,
    )
    client, contract, w3, _ = _signing_client(settings)
    client._account = None

    assert await client.record_ban("0x" + "11" * 32, None, 42) is None
    assert await client.register_fingerprint("0x" + "22" * 32, 42) is None
    assert await client.overturn_ban("0x" + "33" * 32, 0) is None
    w3.eth.send_raw_transaction.assert_not_called()


@pytest.mark.asyncio
async def test_record_ban_skipped_when_chain_disabled() -> None:
    """record_ban is a no-op when chain integration is not configured."""
    settings = Settings(contract_address="", wallet_private_key="")

    with patch("singulr.services.blockchain.get_settings", return_value=settings):
        client = ChainClient()
        tx_hash = await client.record_ban("0x" + "cd" * 32, None, 42)

    assert client.enabled is False
    assert tx_hash is None


def test_chain_client_survives_web3_init_failure() -> None:
    """RPC or artifact init errors mark chain reads unavailable."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "4" * 64,
    )

    with patch("singulr.services.blockchain.get_settings", return_value=settings):
        with patch("web3.Web3", side_effect=OSError("rpc down")):
            client = ChainClient()

    assert client.reads_required is True
    assert client.reads_available is False
    assert client._contract is None


@pytest.mark.asyncio
async def test_is_banned_raises_when_contract_unavailable_after_init_error() -> None:
    """Configured chain fails closed when the contract client did not initialize."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "5" * 64,
    )

    with patch("singulr.services.blockchain.get_settings", return_value=settings):
        with patch("web3.Web3", side_effect=OSError("rpc down")):
            client = ChainClient()
            with pytest.raises(ChainUnavailableError):
                await client.is_banned("0x" + "fe" * 32)


@pytest.mark.asyncio
async def test_is_banned_raises_on_rpc_call_error() -> None:
    """RPC errors during isBanned propagate as ChainUnavailableError."""
    settings = Settings(
        contract_address="0x1234567890123456789012345678901234567890",
        wallet_private_key="0x" + "6" * 64,
    )
    mock_contract = MagicMock()
    mock_contract.functions.isBanned.return_value.call.side_effect = OSError("rpc timeout")

    with patch("singulr.services.blockchain.get_settings", return_value=settings):
        client = ChainClient()
        client._contract = mock_contract
        with pytest.raises(ChainUnavailableError):
            await client.is_banned("0x" + "cd" * 32)

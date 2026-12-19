"""Core currency policy, local cache, and manual marketplace submissions."""

import inspect
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.cogs.marketplace.marketplace import Marketplace
from src.services.marketplace_core import BASE, DEFAULT_CURRENCIES, CoreClient, CoreError, MarketplaceSync


@pytest.mark.parametrize('currencies', [None, ['NZD', 'JPY', 'JPY']])
async def test_refresh_caches_currencies_with_communities(mock_db, currencies):
    reply = {'items': [{'slug': 'veka'}], 'default': 'veka'}
    if currencies is not None:
        reply['currencies'] = currencies
    request = AsyncMock(return_value=reply)
    sync = MarketplaceSync(MagicMock(spec=CoreClient, request=request), mock_db)
    await sync.refresh_communities()
    request.assert_awaited_once_with('GET', BASE + '/communities')
    payload = mock_db.execute.call_args.args[1]
    expected = DEFAULT_CURRENCIES if currencies is None else tuple(dict.fromkeys(currencies))
    assert json.loads(payload) == {
        'items': reply['items'],
        'default': 'veka',
        'currencies': list(expected),
        'discovery_terms': [],
    }
    mock_db.fetchval.return_value = payload
    assert await sync.currencies() == expected


async def test_missing_or_legacy_cache_uses_old_core_currencies(mock_db):
    sync = MarketplaceSync(MagicMock(spec=CoreClient), mock_db)
    mock_db.fetchval.side_effect = [None, '{"items":[],"default":""}']
    assert await sync.currencies() == await sync.currencies() == ('USD', 'AED', 'INR')


@pytest.mark.parametrize('terms', [[], ['Equipement', '売買', 'buy-sell']])
async def test_discovery_terms_cached_alongside_currencies(mock_db, terms):
    request = AsyncMock(return_value={'discovery_terms': terms, 'currencies': ['JPY']})
    sync = MarketplaceSync(MagicMock(spec=CoreClient, request=request), mock_db)
    await sync.refresh_communities()
    mock_db.fetchval.return_value = mock_db.execute.call_args.args[1]
    assert await sync.discovery_terms() == tuple(terms)
    assert await sync.currencies() == ('JPY',)


async def test_discovery_does_not_guess_when_cache_or_terms_are_missing(mock_db):
    sync = MarketplaceSync(MagicMock(spec=CoreClient), mock_db)
    mock_db.fetchval.side_effect = [None, '{"items":[],"default":""}']
    assert await sync.discovery_terms() == await sync.discovery_terms() == ()


@pytest.mark.parametrize('terms', ['buy-sell', ['swap', False]])
async def test_malformed_discovery_terms_do_not_overwrite_cache(mock_db, terms):
    sync = MarketplaceSync(
        MagicMock(spec=CoreClient, request=AsyncMock(return_value={'discovery_terms': terms})), mock_db
    )
    with pytest.raises(CoreError, match='invalid_marketplace_discovery_terms'):
        await sync.refresh_communities()
    mock_db.execute.assert_not_awaited()


@pytest.mark.parametrize('currencies', [[], None, 'AED', ['usd', False]])
async def test_invalid_core_currencies_do_not_overwrite_cache(mock_db, currencies):
    sync = MarketplaceSync(
        MagicMock(spec=CoreClient, request=AsyncMock(return_value={'currencies': currencies})), mock_db
    )
    with pytest.raises(CoreError, match='invalid_marketplace_currencies'):
        await sync.refresh_communities()
    mock_db.execute.assert_not_awaited()


async def test_autocomplete_filters_normalizes_and_limits_results(monkeypatch, mock_bot, mock_interaction):
    cog = Marketplace(mock_bot)
    codes = tuple(f'J{chr(65 + i)}P' for i in range(26))
    monkeypatch.setattr(cog.sync, 'currencies', AsyncMock(return_value=('USD', *codes)))
    mock_interaction.response.send_autocomplete = AsyncMock()
    await cog.currency_autocomplete(mock_interaction, ' j ')
    mock_interaction.response.send_autocomplete.assert_awaited_once_with(list(codes[:25]))


@pytest.mark.parametrize(('input_code', 'accepted'), [(' jpy ', True), ('USD', False)])
async def test_manual_post_validates_against_current_policy(
    monkeypatch, mock_bot, mock_interaction, input_code, accepted
):
    cog = Marketplace(mock_bot)
    monkeypatch.setattr(cog.sync, 'currencies', AsyncMock(return_value=('JPY',)))
    destination = AsyncMock(return_value=(SimpleNamespace(id=1), {'policy_version': '1'}))
    monkeypatch.setattr(cog, '_destination', destination)
    save = AsyncMock(return_value='MP100')
    monkeypatch.setattr(cog.ingestion, 'save', save)
    mock_interaction.id = 100
    mock_interaction.response.defer = AsyncMock()
    post = inspect.unwrap(Marketplace.mp_post.callback)
    await post(cog, mock_interaction, 'Item', '10', '12345678-1234-1234-1234-123456789012', input_code, True)
    if accepted:
        assert save.call_args.kwargs['currency'] == 'JPY'
    else:
        destination.assert_not_awaited()
        save.assert_not_awaited()
        assert 'supported by VEKA' in mock_interaction.response.send_message.call_args.kwargs['content']

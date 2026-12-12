"""Marketplace pick-up channel API: snapshot filtering, ordering and write validation."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from src.api import auth
from src.api.app import create_app
from src.api.discord_client import MANAGE_GUILD, DiscordUser, Identity, UserGuild
from src.api.routes import marketplace

GUILD = 77
SNAPSHOT = [
    {'id': '770000000000000001', 'name': 'alpha-market', 'type': 'text'},
    {'id': '770000000000000002', 'name': 'beta-chat', 'type': 'news'},
    {'id': '770000000000000003', 'name': 'zulu-forum', 'type': 'forum'},
    {'id': '770000000000000004', 'name': 'voice-lounge', 'type': 'voice'},
    {'id': '770000000000000005', 'name': 'category', 'type': 'category'},
]


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(auth, 'preauth_limiter', auth.RateLimiter(10000))
    monkeypatch.setattr(auth, 'client_limiter', auth.RateLimiter(10000))
    monkeypatch.setattr(auth, 'settings', auth.settings.__class__(service_token='right'))
    return create_app()


@pytest.fixture
def manager(monkeypatch):
    identity = Identity(
        DiscordUser(123, 'manager', None, None),
        {GUILD: UserGuild(GUILD, 'Guild', None, False, MANAGE_GUILD)},
    )
    monkeypatch.setattr(auth.discord_client, 'identify', AsyncMock(return_value=identity))
    monkeypatch.setattr(
        auth, 'bot_in_guild', AsyncMock(return_value={'guild_id': GUILD, 'channels': json.dumps(SNAPSHOT)})
    )
    return identity


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test', headers={'Authorization': 'Bearer manager'}
    )


@pytest.mark.usefixtures('manager')
async def test_channels_list_only_pickup_types_connected_first(app, monkeypatch):
    binding = json.dumps(
        {
            'enabled': True,
            'public_syndication_enabled': True,
            'publication_enabled': False,
            'community_id': 'community-alpha',
        }
    )
    monkeypatch.setattr(
        marketplace.db,
        'fetch',
        AsyncMock(
            side_effect=[
                [
                    {'channel_id': 770000000000000001, 'body': binding},
                    {'channel_id': 770000000000000003, 'body': json.dumps({'enabled': False})},
                ],
                [
                    {
                        'channel_id': 770000000000000002,
                        'body': json.dumps({'enabled': True}),
                        'applied_at': None,
                        'error': None,
                        'requested_at': datetime(2026, 12, 13, tzinfo=UTC),
                    }
                ],
            ]
        ),
    )
    monkeypatch.setattr(
        marketplace.db,
        'fetchval',
        AsyncMock(return_value=json.dumps({'items': [{'slug': 'community-alpha'}], 'default': 'community-alpha'})),
    )
    async with _client(app) as client:
        response = await client.get(f'/v1/guilds/{GUILD}/marketplace/channels')
    assert response.status_code == 200
    body = response.json()
    assert [item['channel_id'] for item in body['items']] == [
        '770000000000000001',
        '770000000000000003',
        '770000000000000002',
    ]
    first, second, third = body['items']
    assert first == {
        'channel_id': '770000000000000001',
        'name': 'alpha-market',
        'mode': 'text',
        'connected': True,
        'enabled': True,
        'public': True,
        'publish': False,
        'community_id': 'community-alpha',
        'pending': False,
        'error': None,
    }
    assert second['mode'] == 'forum' and second['connected'] is True and second['enabled'] is False
    assert third['mode'] == 'text' and third['connected'] is False and third['pending'] is True
    assert body['communities'] == [{'slug': 'community-alpha'}]
    assert body['default_community'] == 'community-alpha'


@pytest.mark.usefixtures('manager')
async def test_channels_list_without_a_communities_cache(app, monkeypatch):
    monkeypatch.setattr(marketplace.db, 'fetch', AsyncMock(return_value=[]))
    monkeypatch.setattr(marketplace.db, 'fetchval', AsyncMock(return_value=None))
    async with _client(app) as client:
        response = await client.get(f'/v1/guilds/{GUILD}/marketplace/channels')
    assert response.status_code == 200
    body = response.json()
    assert [item['channel_id'] for item in body['items']] == [
        '770000000000000001',
        '770000000000000002',
        '770000000000000003',
    ]
    assert body['communities'] == [] and body['default_community'] == ''


@pytest.mark.parametrize('channel_id', ['770000000000000004', '770000000000000099'])
@pytest.mark.usefixtures('manager')
async def test_put_rejects_voice_and_unknown_channels(app, monkeypatch, channel_id):
    fetch = AsyncMock()
    monkeypatch.setattr(marketplace.db, 'fetch', fetch)
    async with _client(app) as client:
        response = await client.put(f'/v1/guilds/{GUILD}/marketplace/channels/{channel_id}', json={'enabled': True})
    assert response.status_code == 422
    assert response.json()['error']['code'] == 'invalid_channel'
    fetch.assert_not_awaited()


@pytest.mark.usefixtures('manager')
async def test_put_rejects_an_empty_change(app):
    async with _client(app) as client:
        response = await client.put(f'/v1/guilds/{GUILD}/marketplace/channels/770000000000000001', json={})
    assert response.status_code == 422
    assert response.json()['error']['code'] == 'empty_change'


@pytest.mark.usefixtures('manager')
async def test_put_rejects_an_invalid_community_slug(app):
    async with _client(app) as client:
        response = await client.put(
            f'/v1/guilds/{GUILD}/marketplace/channels/770000000000000001', json={'community': 'Not A Slug'}
        )
    assert response.status_code == 422
    assert response.json()['error']['code'] == 'validation_error'


async def test_put_requires_manage_server(app, monkeypatch):
    identity = Identity(DiscordUser(123, 'manager', None, None), {GUILD: UserGuild(GUILD, 'Guild', None, False, 0)})
    monkeypatch.setattr(auth.discord_client, 'identify', AsyncMock(return_value=identity))
    monkeypatch.setattr(
        auth, 'bot_in_guild', AsyncMock(return_value={'guild_id': GUILD, 'channels': json.dumps(SNAPSHOT)})
    )
    async with _client(app) as client:
        response = await client.put(
            f'/v1/guilds/{GUILD}/marketplace/channels/770000000000000001', json={'enabled': False}
        )
    assert response.status_code == 403


def test_snapshot_types_map_to_pickup_modes():
    assert marketplace._PICKUP_TYPES == {'text': 'text', 'news': 'text', 'forum': 'forum'}


async def test_pending_requests_are_only_reported_for_snapshot_channels():
    access = SimpleNamespace(
        guild_id=GUILD,
        snapshot={'channels': json.dumps(SNAPSHOT)},
        principal=SimpleNamespace(audit_actor='123'),
    )
    db = MagicMock()
    db.fetch = AsyncMock(
        side_effect=[
            [],
            [
                {
                    'channel_id': 99,
                    'body': '{}',
                    'applied_at': None,
                    'error': None,
                    'requested_at': datetime(2026, 12, 13, tzinfo=UTC),
                }
            ],
        ]
    )
    db.fetchval = AsyncMock(return_value=None)
    original = marketplace.db
    marketplace.db = db
    try:
        body = await marketplace.pickup_channels(cast(Any, access))
    finally:
        marketplace.db = original
    assert [item['channel_id'] for item in body['items']] == [
        '770000000000000001',
        '770000000000000002',
        '770000000000000003',
    ]
    assert all(item['pending'] is False for item in body['items'])

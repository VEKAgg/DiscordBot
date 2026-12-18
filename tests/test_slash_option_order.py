"""Discord rejects the whole application command when a required option follows an optional one.

Discord answers ``400 Invalid Form Body ... In options.N.options.M: Required options must be placed
before non-required options`` and refuses to register the entire command. On staging that lost all of
``/marketplace`` because ``post`` declared required ``currency`` after optional ``description``.
nextcord derives ``required`` from the decorator signature order, so this test walks every cog's
payload offline instead of waiting for Discord to reject it.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.core.app import EXTENSIONS, build_bot

# Disabled in EXTENSIONS but kept in the codebase: still check it so its commands cannot rot.
DISABLED_EXTENSIONS = ['src.cogs.radio.radio']


def _option_names(options: list[dict[str, Any]]) -> list[str]:
    return [str(option.get('name')) for option in options]


def _order_violations(options: list[dict[str, Any]], path: tuple[str, ...]) -> list[str]:
    """Describe every required option that follows an optional sibling, anywhere in the tree."""
    violations = []
    first_optional = None
    for option in options:
        name = str(option.get('name'))
        if option.get('required'):
            if first_optional is not None:
                command_path = ' '.join(path)
                violations.append(
                    f'/{command_path}: required {name!r} after optional {first_optional!r} '
                    f'(option order: {", ".join(_option_names(options))})'
                )
        elif first_optional is None:
            first_optional = name
        if option.get('options'):
            violations.extend(_order_violations(option['options'], (*path, name)))
    return violations


@pytest.fixture(scope='module')
def application_payloads():
    """Offline bot with every cog loaded, as ``(cog class name, command, payload)`` triples."""
    bot = build_bot()
    try:
        for extension in [*EXTENSIONS, *DISABLED_EXTENSIONS]:
            bot.load_extension(extension)
        yield [
            (type(command.parent_cog).__name__ if command.parent_cog else 'unknown', command, command.get_payload(None))
            for command in sorted(bot.get_all_application_commands(), key=lambda command: command.name or '')
        ]
    finally:
        for extension in [*EXTENSIONS, *DISABLED_EXTENSIONS]:
            try:
                bot.unload_extension(extension)
            except Exception:
                pass


def test_walker_covers_commands_with_options(application_payloads):
    """Guard against an API change silently turning the ordering check into a no-op."""
    assert application_payloads, 'no application commands were loaded'
    assert sum(len(payload.get('options') or []) for _, _, payload in application_payloads) > 50


def test_walker_descends_into_subcommand_groups():
    options = [
        {
            'name': 'group',
            'options': [{'name': 'sub', 'options': [{'name': 'first'}, {'name': 'second', 'required': True}]}],
        }
    ]

    violations = _order_violations(options, ('root',))

    assert len(violations) == 1
    assert '/root group sub' in violations[0]
    assert "'second' after optional 'first'" in violations[0]
    assert 'first, second' in violations[0]


def test_required_options_precede_optional_ones(application_payloads):
    failures = []
    for cog_name, command, payload in application_payloads:
        for violation in _order_violations(payload.get('options') or [], (command.name,)):
            failures.append(f'{cog_name} cog, {violation}')

    assert not failures, 'Required slash option placed after an optional one:\n' + '\n'.join(failures)


def test_marketplace_currency_is_required_autocomplete_not_static_choices(application_payloads):
    market = next(payload for _, command, payload in application_payloads if command.name == 'marketplace')
    post = next(option for option in market['options'] if option['name'] == 'post')
    currency = next(option for option in post['options'] if option['name'] == 'currency')
    assert currency['required'] and currency['autocomplete'] and not currency.get('choices')

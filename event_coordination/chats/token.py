"""Resolve the BotFather token without writing it into Git."""

import os

DEFAULT_TOKEN_ENV = "TELEGRAM_BOT_TOKEN"


def telegram_token(config=None, *, environ=None) -> str:
    """Read the token from the named environment variable, then from config."""
    env = os.environ if environ is None else environ
    config = {} if config is None else config
    name = config.get("telegram_token_env", DEFAULT_TOKEN_ENV)
    if not isinstance(name, str) or not name.strip():
        raise ValueError("telegram_token_env must be an environment variable name")
    name = name.strip()
    from_env = env.get(name)
    if isinstance(from_env, str) and from_env:
        return from_env
    from_config = config.get("telegram_token")
    if isinstance(from_config, str) and from_config:
        return from_config
    raise ValueError(
        f"Set {name} to the BotFather token, or put telegram_token in a local config that is not committed"
    )

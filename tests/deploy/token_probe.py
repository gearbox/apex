"""Mint and check real user tokens against the Redis of `backup_restore.sh`. Runs in the API image.

mint <user id>...   one access token and one content cookie per user, as JSON on stdout
check               reads that JSON from stdin, prints how many tokens the guards would still accept
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import timedelta
from uuid import UUID

import redis.asyncio as aioredis

from src.api.security.jwt import JWTConfig, JWTService
from src.api.services.token_revocation import TokenRevocationService

_JWT = JWTService(JWTConfig(secret_key="backup-restore-test-secret-32-bytes"))


def mint(user_ids: list[str]) -> str:
    """Both kinds of JWT that the guards accept."""
    users = [UUID(user_id) for user_id in user_ids]
    day = timedelta(days=1)
    return json.dumps(
        {
            "access": [_JWT.create_access_token(user, product_id="synthara")[0] for user in users],
            "content": [
                _JWT.create_content_token(user, product_id="synthara", ttl=day)[0] for user in users
            ],
        }
    )


async def accepted(tokens: dict[str, list[str]]) -> int:
    """Count the tokens that are valid and not revoked."""
    payloads = [_JWT.decode_access_token(token) for token in tokens["access"]]
    payloads += [_JWT.decode_content_token(token) for token in tokens["content"]]
    client = aioredis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    await client.ping()  # The service fails open: without Redis, every token would look accepted.
    service = TokenRevocationService(client, max_token_ttl_seconds=0)
    try:
        return sum([p is not None and not await service.is_revoked(p) for p in payloads])
    finally:
        await client.aclose()


if __name__ == "__main__":
    if sys.argv[1] == "mint":
        output = mint(sys.argv[2:])
    else:
        output = str(asyncio.run(accepted(json.load(sys.stdin))))
    sys.stdout.write(output + "\n")

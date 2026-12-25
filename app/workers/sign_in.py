"""Signs in to XO with the one-time token a start link carries (``XO_AUTH_SESSION_ID`` and ``XO_POLL_TOKEN``).

The start waits for it only briefly, so Space also comes up without a network;
then it goes on in the background until XO answers.
"""

from __future__ import annotations

import asyncio
import os
from typing import Optional

from fastapi import HTTPException

from app.core.identity.sign_in import XO_API_KEY
from app.routers.auth import XOUnreachable, consume_auth_flow

#: How long the start waits: a Space that is signed in from the first request is worth this much.
START_WAITS_S = 5.0
#: Pauses between tries while XO can't be reached; the last one repeats.
RETRY_DELAYS_S = (5, 15, 30, 60)


async def sign_in_from_start_link() -> Optional[asyncio.Task]:
    """The task that still tries, when the start may not wait any longer for it."""
    session = os.getenv("XO_AUTH_SESSION_ID", "").strip()
    token = os.getenv("XO_POLL_TOKEN", "").strip()
    if XO_API_KEY:
        print("   XO auth: using XO_API_KEY (no consume)")
    elif session and token:
        print("   XO startup consume: attempting token consume")
        task = asyncio.create_task(_consume(session, token))
        done, _ = await asyncio.wait({task}, timeout=START_WAITS_S)
        if not done:
            print("   XO startup consume: XO hasn't answered yet; Space starts, and this goes on in the background")
            return task
    elif session or token:
        print("⚠️ XO startup consume skipped: set both XO_AUTH_SESSION_ID and XO_POLL_TOKEN.")
    return None


async def _consume(session: str, token: str) -> None:
    """Until XO answers: its answer is final, as the token works once. Never raises."""
    tries = 0
    while True:
        try:
            await consume_auth_flow(auth_session_id=session, poll_token=token)
            print("✅ XO startup consume succeeded")
            return
        except XOUnreachable as e:
            if tries == 0:
                print(f"⚠️ XO startup consume: XO can't be reached, trying again until it can: {e.detail}")
        except HTTPException as e:
            print(f"⚠️ XO startup consume failed: status={e.status_code}, detail={e.detail}")
            return
        except Exception as e:  # noqa: BLE001 - the server runs without a sign-in
            print(f"⚠️ XO startup consume failed unexpectedly: {str(e)}")
            return
        await asyncio.sleep(RETRY_DELAYS_S[min(tries, len(RETRY_DELAYS_S) - 1)])
        tries += 1

"""Signs in to XO with the one-time token a start link carries (``XO_AUTH_SESSION_ID`` and ``XO_POLL_TOKEN``)."""

from __future__ import annotations

import os

from fastapi import HTTPException

from routers.auth.auth import XO_API_KEY, consume_auth_flow


async def sign_in_from_start_link() -> None:
    session = os.getenv("XO_AUTH_SESSION_ID", "").strip()
    token = os.getenv("XO_POLL_TOKEN", "").strip()
    if XO_API_KEY:
        print("   XO auth: using XO_API_KEY (no consume)")
    elif session and token:
        print("   XO startup consume: attempting token consume")
        try:
            await consume_auth_flow(auth_session_id=session, poll_token=token)
            print("✅ XO startup consume succeeded")
        except HTTPException as e:
            print(f"⚠️ XO startup consume failed: status={e.status_code}, detail={e.detail}")
        except Exception as e:
            print(f"⚠️ XO startup consume failed unexpectedly: {str(e)}")
    elif session or token:
        print("⚠️ XO startup consume skipped: set both XO_AUTH_SESSION_ID and XO_POLL_TOKEN.")

"""
Google OAuth helper.

Credentials file: ~/.ai-agents/google_credentials.json  (OAuth client secret)
Token cache:      ~/.ai-agents/google_token.json         (access + refresh tokens)

Scopes: Gmail (modify) + Calendar

Usage:
    from utils.google_auth import get_google_credentials
    creds = get_google_credentials()
    # pass creds to googleapiclient.discovery.build(...)
"""
import logging
import os

from config import GOOGLE_CREDENTIALS_PATH, GOOGLE_TOKEN_PATH

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
]


def get_google_credentials():
    """
    Return valid Google OAuth2 credentials.
    - Loads token from GOOGLE_TOKEN_PATH if it exists.
    - Refreshes automatically if expired.
    - Raises FileNotFoundError if credentials file is missing.
    - Raises RuntimeError if re-auth is required (token revoked).
    """
    try:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
    except ImportError:
        raise ImportError(
            "google-auth is not installed. Run: pip install google-auth google-auth-oauthlib google-api-python-client"
        )

    creds = None

    if os.path.exists(GOOGLE_TOKEN_PATH):
        try:
            creds = Credentials.from_authorized_user_file(GOOGLE_TOKEN_PATH, SCOPES)
        except Exception as e:
            logger.warning(f"Failed to load token from {GOOGLE_TOKEN_PATH}: {e}")

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save_token(creds)
            logger.info("Google token refreshed successfully")
        except Exception as e:
            logger.warning(f"Token refresh failed: {e}")
            creds = None

    if not creds or not creds.valid:
        if not os.path.exists(GOOGLE_CREDENTIALS_PATH):
            raise FileNotFoundError(
                f"Google credentials file not found at {GOOGLE_CREDENTIALS_PATH}. "
                "Run scripts/setup_google_auth.py to authenticate."
            )
        raise RuntimeError(
            "Google credentials are invalid or expired. "
            "Run scripts/setup_google_auth.py to re-authenticate."
        )

    return creds


def _save_token(creds):
    os.makedirs(os.path.dirname(GOOGLE_TOKEN_PATH), exist_ok=True)
    with open(GOOGLE_TOKEN_PATH, "w") as f:
        f.write(creds.to_json())

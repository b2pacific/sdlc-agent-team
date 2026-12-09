"""
One-time Google OAuth setup script.
Opens a browser for consent and saves the token to ~/.ai-agents/google_token.json.

Usage:
    python scripts/setup_google_auth.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import GOOGLE_CREDENTIALS_PATH, GOOGLE_TOKEN_PATH
from utils.google_auth import SCOPES, _save_token


def main():
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        print("ERROR: google-auth-oauthlib not installed. Run: pip install google-auth-oauthlib")
        sys.exit(1)

    if not os.path.exists(GOOGLE_CREDENTIALS_PATH):
        print(f"ERROR: Credentials file not found at {GOOGLE_CREDENTIALS_PATH}")
        print("Download it from Google Cloud Console → OAuth 2.0 Clients → Download JSON")
        sys.exit(1)

    print(f"Starting OAuth flow using {GOOGLE_CREDENTIALS_PATH}")
    flow = InstalledAppFlow.from_client_secrets_file(GOOGLE_CREDENTIALS_PATH, SCOPES)
    creds = flow.run_local_server(port=0)

    _save_token(creds)
    print(f"Token saved to {GOOGLE_TOKEN_PATH}")
    print("Google authentication complete.")


if __name__ == "__main__":
    main()

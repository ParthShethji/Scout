"""One-time local setup for a real Zepto cart in the workspace demo (no secrets are printed).

  PYTHONPATH=.:agentic_commerce python scripts/dev/zepto_demo_setup.py [--port 8000]

Adds to the ignored .env only what is missing:
  BASKET_CONNECTION_KEY   Fernet key that encrypts the Zepto OAuth tokens at rest
  ZEPTO_REDIRECT_URI      the dev server's Zepto OAuth callback
  BASKET_TOKEN_OWNERS     {sha256(access code): "scout-demo-owner"}
The basket access code itself is written to .data/basket-token.txt (mode 0600, ignored) so you can paste it
into the basket view; it is never printed or committed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENV = ROOT / '.env'
TOKEN_FILE = ROOT / '.data' / 'basket-token.txt'
DEMO_OWNER = 'scout-demo-owner'


def _present(text: str, name: str) -> bool:
    return any(line.split('=', 1)[0].strip() == name for line in text.splitlines()
               if line.strip() and not line.lstrip().startswith('#'))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    from cryptography.fernet import Fernet

    text = ENV.read_text() if ENV.exists() else ''
    added = []
    lines = []
    if not _present(text, 'BASKET_CONNECTION_KEY'):
        lines.append(f'BASKET_CONNECTION_KEY={Fernet.generate_key().decode()}')
        added.append('BASKET_CONNECTION_KEY')
    if not _present(text, 'ZEPTO_REDIRECT_URI'):
        lines.append(f'ZEPTO_REDIRECT_URI=http://localhost:{args.port}/api/basket/providers/zepto/callback')
        added.append('ZEPTO_REDIRECT_URI')
    if not _present(text, 'BASKET_TOKEN_OWNERS'):
        token = secrets.token_urlsafe(32)
        TOKEN_FILE.parent.mkdir(mode=0o700, exist_ok=True)
        TOKEN_FILE.write_text(token + '\n')
        os.chmod(TOKEN_FILE, 0o600)
        digest = hashlib.sha256(token.encode()).hexdigest()
        lines.append("BASKET_TOKEN_OWNERS='" + json.dumps({digest: DEMO_OWNER}) + "'")
        added.append('BASKET_TOKEN_OWNERS')
    if lines:
        with ENV.open('a') as f:
            f.write(('\n' if text and not text.endswith('\n') else '') +
                    '# Real Zepto cart for the workspace demo (scripts/dev/zepto_demo_setup.py)\n' + '\n'.join(lines) + '\n')
    print('added to .env:', ', '.join(added) or 'nothing (already set)')
    print('basket access code file:', TOKEN_FILE.relative_to(ROOT) if TOKEN_FILE.exists() else 'not created')


if __name__ == '__main__':
    main()

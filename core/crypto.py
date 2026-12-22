"""Authenticated encryption for OAuth tokens (Fernet = AES-CBC + HMAC-SHA256).

Key: TOKEN_ENCRYPTION_KEY env (urlsafe-base64 32-byte Fernet key). In dev only,
falls back to a key derived from SECRET_KEY so the app runs out of the box.
Generate a production key:
  python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""
import base64, hashlib
from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

def _fernet():
    key = getattr(settings, "TOKEN_ENCRYPTION_KEY", "")
    if key:
        return Fernet(key.encode() if isinstance(key, str) else key)
    if not settings.DEBUG and not getattr(settings,'TESTING',False):
        raise RuntimeError("TOKEN_ENCRYPTION_KEY must be set in production")
    derived = base64.urlsafe_b64encode(hashlib.sha256(settings.SECRET_KEY.encode()).digest())
    return Fernet(derived)

def encrypt_token(plaintext: str) -> str:
    if not plaintext:
        return ""
    return _fernet().encrypt(plaintext.encode()).decode()

def decrypt_token(ciphertext: str) -> str:
    if not ciphertext:
        return ""
    try:
        return _fernet().decrypt(ciphertext.encode()).decode()
    except InvalidToken:
        return ""

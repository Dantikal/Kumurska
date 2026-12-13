from cryptography.fernet import Fernet

from app.core.config import settings


def encrypt_api_secret(secret: str) -> str:
    """Зашифровать POS API secret перед сохранением в БД."""
    fernet = Fernet(settings.pos_secret_encryption_key.encode())
    return fernet.encrypt(secret.encode()).decode()


def decrypt_api_secret(encrypted_secret: str) -> str:
    """Расшифровать POS API secret для проверки HMAC-подписи."""
    fernet = Fernet(settings.pos_secret_encryption_key.encode())
    return fernet.decrypt(encrypted_secret.encode()).decode()

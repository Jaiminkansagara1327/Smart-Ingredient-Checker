"""Account models for email verification tokens and OTP codes."""
import secrets
import string
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import models
from django.utils import timezone


def generate_otp() -> str:
    """Generate a cryptographically random 6-digit numeric OTP."""
    return ''.join(secrets.choice(string.digits) for _ in range(6))


User = get_user_model()


class EmailVerificationToken(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    code = models.CharField(max_length=6, default=generate_otp)
    verified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def is_expired(self) -> bool:
        return timezone.now() > self.created_at + timedelta(hours=24)

    def __str__(self) -> str:
        return f"VerificationToken({self.user.email}, verified={self.verified})"

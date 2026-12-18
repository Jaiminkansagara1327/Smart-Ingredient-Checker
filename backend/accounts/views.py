"""
accounts/views.py — JWT Authentication, Google OAuth, User Profile, and Additives Encyclopedia.

Interview cheat-sheet (how auth works in Ingrexa):
- Access token (15 min)  : Returned in JSON body and stored ONLY in React memory (protects against XSS).
- Refresh token (7 days) : Stored in an HttpOnly cookie (JavaScript cannot read it; auto-rotated on refresh).
- Google login           : Verifies Google ID token or OAuth access_token with Google's servers, then issues JWTs.
"""
import logging
import os
import secrets

import requests as http_requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers as drf_serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.serializers import (
    TokenObtainPairSerializer,
    TokenRefreshSerializer,
)
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView

from analyzer.models import UserProfile
from analyzer.utils import send_email_with_fallback
from foodview_api.additives_data import ADDITIVES_DATA

from .models import EmailVerificationToken, generate_otp
from .serializers import RegisterSerializer
from .throttles import (
    GoogleLoginRateThrottle,
    LoginRateThrottle,
    RegisterRateThrottle,
)

logger = logging.getLogger("accounts")
User = get_user_model()

DEFAULT_GOOGLE_CLIENT_ID = (
    "637812395299-742oti3v5imh087jrpd147nbhfmi0tt1.apps.googleusercontent.com"
)


def _set_refresh_cookie(response, refresh_token_str: str) -> None:
    """Attach the JWT refresh token as an HttpOnly cookie."""
    response.set_cookie(
        key=settings.JWT_AUTH_COOKIE,
        value=refresh_token_str,
        max_age=settings.JWT_AUTH_COOKIE_MAX_AGE,
        httponly=settings.JWT_AUTH_COOKIE_HTTPONLY,
        secure=settings.JWT_AUTH_COOKIE_SECURE,
        samesite=settings.JWT_AUTH_COOKIE_SAMESITE,
        path="/",
    )


def _clear_refresh_cookie(response) -> None:
    """Delete the JWT refresh cookie on logout or invalid refresh."""
    response.delete_cookie(
        key=settings.JWT_AUTH_COOKIE,
        path="/",
        samesite=settings.JWT_AUTH_COOKIE_SAMESITE,
    )


def _error_response(
    msg: str = "A server error occurred.",
    http_status: int = status.HTTP_500_INTERNAL_SERVER_ERROR,
) -> Response:
    return Response({"success": False, "message": msg}, status=http_status)


def _issue_auth_response(user, extra_user: bool = False, http_status: int = status.HTTP_200_OK) -> Response:
    """Generate a JWT access/refresh pair and store the refresh token in an HttpOnly cookie."""
    refresh = RefreshToken.for_user(user)
    payload = {"success": True, "access": str(refresh.access_token)}
    if extra_user:
        payload["user"] = {
            "id": user.id,
            "email": user.email,
            "username": user.username,
            "first_name": user.first_name,
        }
    response = Response(payload, status=http_status)
    _set_refresh_cookie(response, str(refresh))
    return response


class EmailTokenObtainPairSerializer(TokenObtainPairSerializer):
    """Allow logging in with either `email` or `username`."""

    email = drf_serializers.EmailField(required=False, write_only=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "username" in self.fields:
            self.fields["username"].required = False
            self.fields["username"].allow_blank = True

    def validate(self, attrs):
        if attrs.get("email") and not attrs.get("username"):
            attrs["username"] = attrs["email"].strip().lower()
        data = super().validate(attrs)
        try:
            if not self.user.emailverificationtoken.verified:
                raise drf_serializers.ValidationError(
                    "Please verify your email before logging in."
                )
        except EmailVerificationToken.DoesNotExist:
            pass
        return data


@extend_schema(tags=["Auth"], summary="JWT login")
class EmailTokenObtainPairView(TokenObtainPairView):
    serializer_class = EmailTokenObtainPairSerializer
    throttle_classes = [LoginRateThrottle]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except (TokenError, InvalidToken) as exc:
            logger.warning("Login failed for email=%s reason=%s", request.data.get("email"), exc)
            return Response(
                {"success": False, "detail": "Invalid credentials."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        data = serializer.validated_data
        response = Response(
            {"success": True, "access": data.get("access", "")},
            status=status.HTTP_200_OK,
        )
        _set_refresh_cookie(response, data.get("refresh", ""))
        return response


@extend_schema(tags=["Auth"], summary="Register a new user")
class RegisterAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [RegisterRateThrottle]

    def post(self, request):
        serializer = RegisterSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"success": False, "errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                user = serializer.save()
                # Auto-verify immediately so registration does not block on email delivery
                token_obj, _ = EmailVerificationToken.objects.get_or_create(user=user)
                token_obj.verified = True
                token_obj.save()
        except Exception as exc:
            logger.error("Registration error: %s", exc, exc_info=True)
            return _error_response("Registration failed. Please try again.")

        return _issue_auth_response(user, extra_user=True, http_status=status.HTTP_201_CREATED)


@extend_schema(tags=["Auth"], summary="Refresh access token")
class CookieTokenRefreshView(APIView):
    """Read the refresh token from the HttpOnly cookie, rotate it, and issue a new access token."""

    permission_classes = [AllowAny]

    def post(self, request):
        refresh_str = request.COOKIES.get(settings.JWT_AUTH_COOKIE)
        if not refresh_str:
            return Response(
                {"success": False, "detail": "Refresh token missing."},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # Use TokenRefreshSerializer so ROTATE_REFRESH_TOKENS and BLACKLIST_AFTER_ROTATION run properly
        serializer = TokenRefreshSerializer(data={"refresh": refresh_str})
        try:
            serializer.is_valid(raise_exception=True)
        except (TokenError, InvalidToken) as exc:
            logger.info("Refresh token invalid/expired: %s", exc)
            response = Response(
                {"success": False, "detail": "Session expired. Please log in again."},
                status=status.HTTP_401_UNAUTHORIZED,
            )
            _clear_refresh_cookie(response)
            return response

        validated = serializer.validated_data
        new_refresh = validated.get("refresh", refresh_str)
        response = Response(
            {"success": True, "access": validated["access"]},
            status=status.HTTP_200_OK,
        )
        _set_refresh_cookie(response, new_refresh)
        return response


@extend_schema(tags=["Auth"], summary="Logout — clear refresh cookie")
class LogoutAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        """Blacklist the current refresh token (if valid) and delete the cookie."""
        refresh_str = request.COOKIES.get(settings.JWT_AUTH_COOKIE)
        if refresh_str:
            try:
                RefreshToken(refresh_str).blacklist()
            except Exception:
                pass  # Already expired or blacklisted

        response = Response({"success": True, "message": "Logged out."}, status=status.HTTP_200_OK)
        _clear_refresh_cookie(response)
        return response


@extend_schema(tags=["Auth"], summary="Get or update current user profile")
class MeAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            user = request.user
            profile, _ = UserProfile.objects.get_or_create(user=user)
            return Response(
                {
                    "success": True,
                    "user": {
                        "id": user.id,
                        "email": user.email,
                        "username": user.username,
                        "first_name": user.first_name,
                        "last_name": user.last_name,
                        "health_goal": profile.health_goal or "General Health",
                    },
                },
                status=status.HTTP_200_OK,
            )
        except Exception:
            logger.error("Profile fetch error", exc_info=True)
            return _error_response("Unable to retrieve profile.")

    def patch(self, request):
        try:
            profile, _ = UserProfile.objects.get_or_create(user=request.user)
            if "health_goal" in request.data:
                goal = request.data["health_goal"]
                if not isinstance(goal, str) or len(goal.strip()) > 50:
                    return _error_response(
                        "Invalid health_goal value (max 50 characters).",
                        http_status=status.HTTP_400_BAD_REQUEST,
                    )
                profile.health_goal = goal.strip()
                profile.save()
            return Response({"success": True, "health_goal": profile.health_goal})
        except Exception:
            logger.error("Profile update error", exc_info=True)
            return _error_response("Unable to update profile.")


@extend_schema(tags=["Auth"], summary="Login with Google")
class GoogleLoginAPIView(APIView):
    """Handle Google OAuth login via ID token (`credential`) or OAuth `access_token`."""

    permission_classes = [AllowAny]
    throttle_classes = [GoogleLoginRateThrottle]

    def post(self, request):
        credential = request.data.get("credential")
        access_token = request.data.get("access_token")

        if not credential and not access_token:
            return _error_response("Token is required.", http_status=status.HTTP_400_BAD_REQUEST)

        try:
            if credential:
                from google.auth.transport import requests as google_requests
                from google.oauth2 import id_token

                client_id = os.environ.get("GOOGLE_CLIENT_ID") or DEFAULT_GOOGLE_CLIENT_ID
                idinfo = id_token.verify_oauth2_token(
                    credential, google_requests.Request(), client_id
                )
                email = idinfo["email"]
                first_name = idinfo.get("given_name", "")
                last_name = idinfo.get("family_name", "")
            else:
                userinfo_res = http_requests.get(
                    "https://www.googleapis.com/oauth2/v3/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"},
                    timeout=10,
                )
                if not userinfo_res.ok:
                    raise ValueError("Failed to verify access token with Google.")
                user_data = userinfo_res.json()
                email = user_data["email"]
                first_name = user_data.get("given_name", "")
                last_name = user_data.get("family_name", "")

            normalized_email = email.strip().lower()

            with transaction.atomic():
                user, created = User.objects.get_or_create(
                    username=normalized_email,
                    defaults={
                        "email": normalized_email,
                        "first_name": first_name,
                        "last_name": last_name,
                    },
                )
                if created:
                    user.set_unusable_password()
                    user.save()

                UserProfile.objects.get_or_create(user=user)
                token_obj, _ = EmailVerificationToken.objects.get_or_create(user=user)
                if not token_obj.verified:
                    token_obj.verified = True
                    token_obj.save()

            return _issue_auth_response(user, extra_user=True, http_status=status.HTTP_200_OK)

        except Exception as exc:
            logger.error("Google login error: %s", exc, exc_info=True)
            msg = f"Authentication failed: {exc}" if settings.DEBUG else "Google authentication failed."
            return _error_response(msg, http_status=status.HTTP_401_UNAUTHORIZED)


@extend_schema(tags=["Auth"], summary="Verify email address via OTP code")
class VerifyEmailAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        raw_email = request.data.get("email")
        raw_code = request.data.get("code")

        if not isinstance(raw_email, str) or not raw_email.strip() or not raw_code:
            return _error_response(
                "Email and code are required.",
                http_status=status.HTTP_400_BAD_REQUEST,
            )

        email = raw_email.strip().lower()
        code = str(raw_code).strip()

        user = User.objects.filter(email__iexact=email).first()
        token_obj = EmailVerificationToken.objects.filter(user=user).first() if user else None
        if not token_obj:
            return _error_response(
                "Invalid email or verification code.",
                http_status=status.HTTP_400_BAD_REQUEST,
            )

        if token_obj.verified:
            return Response(
                {"success": True, "message": "Email already verified."},
                status=status.HTTP_200_OK,
            )

        if token_obj.is_expired():
            return _error_response(
                "Verification code has expired.",
                http_status=status.HTTP_400_BAD_REQUEST,
            )

        if not secrets.compare_digest(str(token_obj.code), code):
            return _error_response(
                "Invalid verification code.",
                http_status=status.HTTP_400_BAD_REQUEST,
            )

        token_obj.verified = True
        token_obj.save()

        refresh = RefreshToken.for_user(user)
        response = Response(
            {
                "success": True,
                "message": "Email verified successfully.",
                "access": str(refresh.access_token),
            },
            status=status.HTTP_200_OK,
        )
        _set_refresh_cookie(response, str(refresh))
        return response


class AdditiveListAPIView(APIView):
    """Return the food additives encyclopedia dataset."""

    permission_classes = [AllowAny]

    def get(self, request):
        return Response(ADDITIVES_DATA, status=status.HTTP_200_OK)


@extend_schema(tags=["Auth"], summary="Resend verification OTP code")
class ResendOTPAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        raw_email = request.data.get("email")
        if not isinstance(raw_email, str) or not raw_email.strip():
            return _error_response("Email is required.", http_status=status.HTTP_400_BAD_REQUEST)

        email = raw_email.strip().lower()
        user = User.objects.filter(email__iexact=email).first()
        token_obj = EmailVerificationToken.objects.filter(user=user).first() if user else None

        if not token_obj:
            return Response(
                {"success": True, "message": "If the email exists, a new code has been sent."},
                status=status.HTTP_200_OK,
            )

        if token_obj.verified:
            return _error_response("Email already verified.", http_status=status.HTTP_400_BAD_REQUEST)

        token_obj.code = generate_otp()
        token_obj.created_at = timezone.now()
        token_obj.save()

        send_email_with_fallback(
            subject="Your new Ingrexa verification code",
            body=f"Your new 6-digit verification code is: {token_obj.code}",
            to_email=user.email,
            from_label="Ingrexa Verification",
        )

        return Response(
            {"success": True, "message": "OTP resent successfully."},
            status=status.HTTP_200_OK,
        )


__all__ = [
    "RegisterAPIView",
    "MeAPIView",
    "EmailTokenObtainPairView",
    "VerifyEmailAPIView",
    "CookieTokenRefreshView",
    "LogoutAPIView",
    "GoogleLoginAPIView",
    "AdditiveListAPIView",
    "ResendOTPAPIView",
]

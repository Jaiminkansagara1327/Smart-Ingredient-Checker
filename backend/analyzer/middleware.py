"""Custom security middleware for headers, request pattern validation, and IP rate limiting."""
import logging
import time

from django.conf import settings
from django.http import JsonResponse

from .utils import get_client_ip

logger = logging.getLogger('django.security')


class SecurityHeadersMiddleware:
    """Attach standard security headers (CSP, COOP, CORP, Permissions-Policy, etc.) to responses."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)

        response['X-Content-Type-Options'] = 'nosniff'
        response['X-Frame-Options'] = 'DENY'
        response['X-XSS-Protection'] = '1; mode=block'
        response['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        response['Permissions-Policy'] = (
            'camera=(), microphone=(), geolocation=(), payment=(self)'
        )
        # allow-popups lets the Google OAuth popup postMessage back to our window
        response['Cross-Origin-Opener-Policy'] = (
            'unsafe-none' if settings.DEBUG else 'same-origin-allow-popups'
        )
        response['Cross-Origin-Resource-Policy'] = 'same-site'

        csp_directives = [
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
            "font-src 'self' https://fonts.gstatic.com",
            "img-src 'self' data: https:",
            "connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com",
            "frame-src https://api.razorpay.com",
            "object-src 'none'",
            "base-uri 'self'",
            "frame-ancestors 'none'",
            "form-action 'self'",
            "upgrade-insecure-requests",
        ]
        response['Content-Security-Policy'] = '; '.join(csp_directives)

        for header in ('Server', 'X-Powered-By'):
            if header in response:
                try:
                    del response[header]
                except (KeyError, TypeError):
                    pass

        return response


class RequestValidationMiddleware:
    """Reject requests carrying obvious code-injection or path-traversal payloads."""

    BLOCKED_PATTERNS = (
        'eval(', 'exec(', '__import__',
        'base64_decode', 'system(',
        'file_get_contents',
        '../', '..\\',
        'etc/passwd', 'etc/shadow',
        'win.ini', 'boot.ini',
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path_lower = request.get_full_path().lower()
        for pattern in self.BLOCKED_PATTERNS:
            if pattern in path_lower:
                logger.warning("Blocked suspicious request path %s from %s", path_lower, get_client_ip(request))
                return JsonResponse(
                    {'error': 'Invalid request', 'message': 'Your request has been blocked for security reasons.'},
                    status=403,
                )

        if request.method == 'POST':
            try:
                body_lower = request.body.decode('utf-8').lower()
                for pattern in self.BLOCKED_PATTERNS:
                    if pattern in body_lower:
                        logger.warning("Blocked suspicious POST payload from %s", get_client_ip(request))
                        return JsonResponse(
                            {'error': 'Invalid input', 'message': 'Your input has been blocked for security reasons.'},
                            status=403,
                        )
            except (UnicodeDecodeError, AttributeError):
                pass

        return self.get_response(request)


class IPRateLimitMiddleware:
    """In-memory per-IP rate limiter with stricter buckets for authentication endpoints."""

    _requests = {}

    _AUTH_PATHS = (
        '/api/auth/token/',
        '/api/auth/register/',
        '/api/auth/google-login/',
        '/api/auth/token/refresh/',
        '/api/v1/auth/token/',
        '/api/v1/auth/register/',
        '/api/v1/auth/google-login/',
        '/api/v1/auth/token/refresh/',
    )
    AUTH_MAX_REQUESTS = 100
    AUTH_WINDOW_SECONDS = 900

    GLOBAL_MAX_REQUESTS = 5000
    GLOBAL_WINDOW_SECONDS = 3600

    _BYPASS_IPS = frozenset()

    def __init__(self, get_response):
        self.get_response = get_response

    @classmethod
    def reset(cls):
        """Reset all rate-limit counters (used between test cases)."""
        cls._requests.clear()

    def __call__(self, request):
        if request.path in ('/api/health/', '/api/v1/health/'):
            return self.get_response(request)

        ip = get_client_ip(request)
        if ip in self._BYPASS_IPS:
            return self.get_response(request)

        now = time.time()
        is_auth = any(request.path.startswith(prefix) for prefix in self._AUTH_PATHS)
        max_req = self.AUTH_MAX_REQUESTS if is_auth else self.GLOBAL_MAX_REQUESTS
        window = self.AUTH_WINDOW_SECONDS if is_auth else self.GLOBAL_WINDOW_SECONDS
        cache_key = f"{ip}:{'auth' if is_auth else 'global'}"

        self._cleanup_old_entries(now)

        bucket = self._requests.get(cache_key)
        if not bucket or (now - bucket['start_time']) > window:
            bucket = {'count': 1, 'start_time': now}
            self._requests[cache_key] = bucket
        else:
            bucket['count'] += 1

        elapsed = now - bucket['start_time']
        remaining = max(0, max_req - bucket['count'])

        if bucket['count'] > max_req:
            retry_after = max(1, int(window - elapsed))
            logger.warning("Rate limit exceeded for IP %s on %s", ip, request.path)
            response = JsonResponse(
                {
                    'error': 'Too many requests',
                    'message': 'Rate limit exceeded. Please try again later.',
                    'retry_after': retry_after,
                },
                status=429,
            )
            response['X-RateLimit-Limit'] = str(max_req)
            response['X-RateLimit-Remaining'] = '0'
            response['Retry-After'] = str(retry_after)
            return response

        response = self.get_response(request)
        response['X-RateLimit-Limit'] = str(max_req)
        response['X-RateLimit-Remaining'] = str(remaining)
        return response

    def _cleanup_old_entries(self, now: float) -> None:
        max_window = max(self.AUTH_WINDOW_SECONDS, self.GLOBAL_WINDOW_SECONDS)
        expired_keys = [
            key for key, data in list(self._requests.items())
            if now - data['start_time'] > max_window
        ]
        for key in expired_keys:
            self._requests.pop(key, None)

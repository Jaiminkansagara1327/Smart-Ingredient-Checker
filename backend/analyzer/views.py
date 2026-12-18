"""
analyzer/views.py — All product search, ingredient analysis, history, and payment endpoints.

Interview cheat-sheet:
- search_product   : Searches our local PostgreSQL Product table (no external API calls).
- analyze_text     : Validates manual text -> runs AI + IngredientScorer -> saves history if logged in.
- analyze_product  : Looks up barcode in DB -> gets ingredients & nutrition -> runs AI + IngredientScorer.
- get_alternatives : Suggests products in the same category with a better Nutri-Score.
- favorites/history: Authenticated endpoints for user's saved scans & favorites.
- razorpay_*       : Creates order, verifies HMAC signature, and handles webhooks for donations.
"""
import html
import json
import logging
import os
import re
from typing import Any, Dict, Optional, Tuple

import razorpay
from django.conf import settings
from django.views.decorators.csrf import csrf_exempt
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle

from .ai_service import analyze_product_from_text
from .models import AnalysisRecord, Product, ProductFavorite, SearchEvent
from .openfoodfacts_service import (
    find_healthier_alternatives as off_find_alternatives,
    get_product_details as off_get_product,
    search_products as off_search,
)
from .serializers import (
    AnalysisRecordSerializer,
    ContactMessageSerializer,
    ProductFavoriteSerializer,
)
from .utils import (
    enrich_analysis_with_product_info,
    get_client_ip,
    get_user_agent,
    save_analysis_record,
    send_email_with_fallback,
)

logger = logging.getLogger("analyzer")

try:
    from celery.result import AsyncResult
    from .tasks import analyze_ingredients_task, send_contact_email_task
    CELERY_AVAILABLE = True
except Exception:
    CELERY_AVAILABLE = False
    AsyncResult = None


def is_celery_enabled() -> bool:
    return CELERY_AVAILABLE and getattr(settings, 'CELERY_ENABLED', False)


class AuthenticatedOnlyUserRateThrottle(UserRateThrottle):
    """Apply user-tier rate limits only to authenticated users."""

    def get_cache_key(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return None
        return super().get_cache_key(request, view)


class AnalysisAnonRateThrottle(AnonRateThrottle):
    rate = '500/hour'


class AnalysisUserRateThrottle(AuthenticatedOnlyUserRateThrottle):
    rate = '5000/hour'


class ContactAnonRateThrottle(AnonRateThrottle):
    rate = '5/hour'


class ContactUserRateThrottle(AuthenticatedOnlyUserRateThrottle):
    rate = '20/hour'


class SearchAnonRateThrottle(AnonRateThrottle):
    rate = '120/minute'


class SearchUserRateThrottle(AuthenticatedOnlyUserRateThrottle):
    rate = '300/minute'


_SQL_INJECTION_PATTERNS = (
    r"(\bUNION\b.*\bSELECT\b)",
    r"(\bDROP\b.*\bTABLE\b)",
    r"(\bINSERT\b.*\bINTO\b)",
    r"(\bDELETE\b.*\bFROM\b)",
    r"(\bUPDATE\b.*\bSET\b)",
    r"(--|\#|\/\*|\*\/)",
    r"(\bEXEC\b|\bEXECUTE\b)",
    r"(\bxp_cmdshell\b)",
)

_XSS_PATTERNS = (
    r'<script[^>]*>.*?</script>',
    r'javascript:',
    r'on\w+\s*=',
    r'<iframe',
    r'<embed',
    r'<object',
)


def _validate_ingredient_text(raw_text) -> Tuple[Optional[str], Optional[Response]]:
    """Validate and sanitize manual ingredient input against length and injection rules."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None, Response(
            {'success': False, 'error': 'NO_TEXT', 'message': 'No ingredient text provided'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    max_len = 5000
    if len(raw_text) > max_len:
        return None, Response(
            {
                'success': False,
                'error': 'INPUT_TOO_LONG',
                'message': f'Input text too long. Maximum {max_len} characters allowed.',
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    if len(raw_text.strip()) < 3:
        return None, Response(
            {'success': False, 'error': 'INPUT_TOO_SHORT', 'message': 'Please enter at least a few characters.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    upper = raw_text.upper()
    for pattern in _SQL_INJECTION_PATTERNS:
        if re.search(pattern, upper, re.IGNORECASE):
            return None, Response(
                {'success': False, 'error': 'INVALID_INPUT', 'message': 'Invalid input detected. Please enter only food ingredients.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    for pattern in _XSS_PATTERNS:
        if re.search(pattern, raw_text, re.IGNORECASE):
            return None, Response(
                {'success': False, 'error': 'INVALID_INPUT', 'message': 'Invalid characters detected. Please enter plain text ingredients only.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    if len(re.findall(r'[<>{}[\]\\|`~]', raw_text)) > 10:
        return None, Response(
            {'success': False, 'error': 'INVALID_INPUT', 'message': 'Too many special characters. Please enter plain ingredient text.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    sanitized = html.unescape(raw_text)
    max_lines = 100
    if len(sanitized.split('\n')) > max_lines:
        return None, Response(
            {'success': False, 'error': 'TOO_MANY_LINES', 'message': f'Too many lines. Maximum {max_lines} lines allowed.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return sanitized.strip(), None


def _dispatch_or_run_analysis(
    request,
    text: str,
    macros: dict,
    food_type: str,
    user_goal: str,
    ai_provider,
    input_method: str,
    barcode: str = "",
    product_info: Optional[Dict[str, Any]] = None,
) -> Response:
    """
    Run analysis in background via Celery if Redis is configured;
    otherwise run synchronously right here and return the JSON result.
    """
    user = request.user if request.user and request.user.is_authenticated else None

    # Path 1: Async background worker (only when Redis/Celery is enabled)
    if is_celery_enabled():
        task = analyze_ingredients_task.apply_async(
            kwargs=dict(
                text=text,
                macros=macros,
                food_type=food_type,
                user_goal=user_goal,
                user_id=user.pk if user else None,
                input_method=input_method,
                barcode=barcode,
                product_info=product_info,
                ai_provider=ai_provider,
            ),
            queue="analysis",
        )
        if task.ready():
            return Response(task.result, status=status.HTTP_200_OK)
        return Response(
            {
                "success": True,
                "async": True,
                "task_id": task.id,
                "message": "Analysis started. Poll /api/task/<task_id>/ for results.",
            },
            status=status.HTTP_202_ACCEPTED,
        )

    # Path 2: Sync fallback (runs directly in Django when Redis/Celery is not used)
    analysis_result = analyze_product_from_text(
        text=text,
        macros=macros,
        food_type=food_type,
        user_goal=user_goal,
        ai_provider=ai_provider,
    )
    if not analysis_result.get('success', True):
        return Response(analysis_result, status=status.HTTP_200_OK)

    analysis_result['input_method'] = input_method
    analysis_result['raw_ingredients_text'] = text
    enrich_analysis_with_product_info(analysis_result, product_info, barcode=barcode)

    if user:
        save_analysis_record(
            user=user,
            analysis_result=analysis_result,
            ingredients_text=text,
            user_goal=user_goal,
            food_type=food_type,
            barcode=barcode,
        )

    return Response(analysis_result, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([AnalysisAnonRateThrottle, AnalysisUserRateThrottle])
def analyze_text(request):
    """Analyze manually entered ingredient text."""
    sanitized_text, err_response = _validate_ingredient_text(request.data.get('text', ''))
    if err_response is not None:
        return err_response

    user_goal = request.data.get('user_goal') or 'Regular'
    ai_provider = request.data.get('ai_provider')
    food_type = request.data.get('food_type') or 'Solid'

    try:
        return _dispatch_or_run_analysis(
            request=request,
            text=sanitized_text,
            macros={},
            food_type=food_type,
            user_goal=user_goal,
            ai_provider=ai_provider,
            input_method='manual',
        )
    except Exception as exc:
        logger.exception("analyze_text failed: %s", exc)
        return Response(
            {'success': False, 'error': 'ANALYSIS_FAILED', 'message': 'An error occurred during analysis. Please try again.'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([ContactAnonRateThrottle, ContactUserRateThrottle])
def contact_submit(request):
    """Validate, store, and forward a contact-form submission."""
    for field in ('name', 'email', 'message'):
        val = request.data.get(field)
        if not isinstance(val, str) or not val.strip():
            return Response(
                {'success': False, 'errors': {field: [f'{field.capitalize()} is required.']}},
                status=status.HTTP_400_BAD_REQUEST,
            )

    raw_name = request.data['name'].strip()
    raw_email = request.data['email'].strip().lower()
    raw_message = request.data['message'].strip()

    if len(raw_name) > 100:
        return Response(
            {'success': False, 'errors': {'name': ['Name too long (max 100 characters).']}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if len(raw_message) > 2000:
        return Response(
            {'success': False, 'errors': {'message': ['Message too long (max 2000 characters).']}},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not re.match(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$', raw_email):
        return Response(
            {'success': False, 'errors': {'email': ['Invalid email format.']}},
            status=status.HTTP_400_BAD_REQUEST,
        )

    sanitized_data = {
        'name': html.escape(raw_name),
        'email': raw_email,
        'message': html.escape(raw_message),
    }
    serializer = ContactMessageSerializer(data=sanitized_data)
    if not serializer.is_valid():
        return Response(
            {'success': False, 'errors': serializer.errors},
            status=status.HTTP_400_BAD_REQUEST,
        )

    serializer.save()

    if is_celery_enabled():
        send_contact_email_task.apply_async(
            kwargs=sanitized_data,
            queue="email",
        )
    else:
        from_email = os.environ.get('EMAIL_HOST_USER', '')
        to_email = os.environ.get('CONTACT_EMAIL_RECIPIENT', from_email)
        body = (
            f"New contact message from Ingrexa:\n\n"
            f"From: {sanitized_data['name']}\n"
            f"Email: {sanitized_data['email']}\n\n"
            f"Message:\n{sanitized_data['message']}\n\n"
            f"---\nSent from Ingrexa Contact Form"
        )
        send_email_with_fallback(
            subject=f"New Contact Message from {sanitized_data['name']}",
            body=body,
            to_email=to_email,
            from_label="Ingrexa Contact",
        )

    return Response(
        {'success': True, 'message': 'Message sent successfully!'},
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET'])
@permission_classes([AllowAny])
@throttle_classes([SearchAnonRateThrottle, SearchUserRateThrottle])
def search_product(request):
    """Search the local product catalog by product name or brand."""
    query = request.query_params.get('q', '').strip()
    page = request.query_params.get('page', '1')
    local_only = request.query_params.get('local_only', 'false').lower() == 'true'

    if not query:
        return Response(
            {'success': False, 'error': 'NO_QUERY', 'message': 'Please enter a search term.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if len(query) > 200:
        return Response(
            {'success': False, 'error': 'QUERY_TOO_LONG', 'message': 'Search query too long.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        page_num = max(1, int(page))
    except ValueError:
        page_num = 1

    result = off_search(query, page=page_num, page_size=10, local_only=local_only)

    if result.get("success"):
        try:
            SearchEvent.objects.create(
                user=request.user if request.user and request.user.is_authenticated else None,
                query=query[:200],
                local_only=local_only,
                ip_address=get_client_ip(request)[:64],
                user_agent=get_user_agent(request)[:512],
            )
        except Exception as exc:
            logger.warning("Could not save SearchEvent: %s", type(exc).__name__)

    return Response(result, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([AnalysisAnonRateThrottle, AnalysisUserRateThrottle])
def analyze_product(request):
    """Look up a product by barcode (or accept supplied ingredients) and analyze it."""
    raw_barcode = request.data.get('barcode', '')
    raw_ingredients = request.data.get('ingredients_text', '')
    barcode = str(raw_barcode).strip() if raw_barcode is not None else ''
    supplied_ingredients = str(raw_ingredients).strip() if raw_ingredients is not None else ''

    user_goal = request.data.get('user_goal') or 'Regular'
    ai_provider = request.data.get('ai_provider')
    frontend_meta = request.data.get('product_meta')
    food_type = request.data.get('food_type') or 'Solid'

    if not barcode and not supplied_ingredients:
        return Response(
            {'success': False, 'error': 'NO_BARCODE', 'message': 'Please provide a product barcode.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        product_info = frontend_meta if isinstance(frontend_meta, dict) else None
        ingredients_text = supplied_ingredients

        if barcode and not product_info:
            product_result = off_get_product(barcode)
            if not product_result.get('success'):
                return Response(product_result, status=status.HTTP_200_OK)

            if not ingredients_text:
                ingredients_text = product_result.get('ingredients_text', '')
            product_info = product_result.get('product', {})

            if food_type == 'Solid' and product_info.get('categories_tags'):
                cat_tags = [c.lower() for c in product_info['categories_tags']]
                if any(k in c for c in cat_tags for k in ('beverage', 'drink', 'juice', 'liquid')):
                    food_type = 'Liquid'
                elif any(k in c for c in cat_tags for k in ('cheese', 'spread', 'sauce', 'paste', 'yogurt')):
                    food_type = 'Semi-solid'

        if not ingredients_text:
            return Response(
                {
                    'success': False,
                    'error': 'NO_INGREDIENTS',
                    'message': 'No ingredient list found for this product. Try typing them manually.',
                },
                status=status.HTTP_200_OK,
            )

        macros = product_info.get('nutriments', {}) if product_info else {}
        return _dispatch_or_run_analysis(
            request=request,
            text=ingredients_text,
            macros=macros,
            food_type=food_type,
            user_goal=user_goal,
            ai_provider=ai_provider,
            input_method='barcode' if barcode else 'openfoodfacts',
            barcode=barcode,
            product_info=product_info,
        )
    except Exception as exc:
        logger.exception("analyze_product failed: %s", exc)
        return Response(
            {'success': False, 'error': 'ANALYSIS_FAILED', 'message': 'An error occurred during analysis. Please try again.'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@api_view(['GET'])
@permission_classes([AllowAny])
@extend_schema(tags=["Analysis"], summary="Poll an async analysis task by task_id")
def task_status(request, task_id: str):
    """Return status and result for a Celery analysis task."""
    if not is_celery_enabled() or AsyncResult is None:
        return Response(
            {'error': 'Async tasks are not available (Celery/Redis not configured).'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    if not re.fullmatch(r'[a-f0-9\-]{36}', task_id):
        return Response(
            {'error': 'INVALID_TASK_ID', 'message': 'Invalid task ID format.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    result = AsyncResult(task_id)
    state = result.state

    if state == 'SUCCESS':
        return Response({'state': state, 'status': 'done', 'result': result.result}, status=status.HTTP_200_OK)
    if state == 'FAILURE':
        return Response(
            {'state': state, 'status': 'error', 'error': 'Analysis failed. Please try again.'},
            status=status.HTTP_200_OK,
        )
    if state in ('STARTED', 'RETRY'):
        return Response({'state': state, 'status': 'processing'}, status=status.HTTP_200_OK)
    return Response({'state': state, 'status': 'queued'}, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([AllowAny])
def ai_providers(request):
    """Return available AI providers and the default selection."""
    providers = []
    if os.getenv('GEMINI_API_KEY'):
        providers.append({'id': 'gemini', 'name': 'Google Gemini', 'available': True})
    if os.getenv('OPENAI_API_KEY'):
        providers.append({'id': 'openai', 'name': 'OpenAI GPT', 'available': True})
    providers.append({'id': 'auto', 'name': 'Auto (recommended)', 'available': True})

    return Response({
        'providers': providers,
        'default': os.getenv('AI_PROVIDER', 'auto').lower(),
    })


@api_view(['GET', 'HEAD'])
@permission_classes([AllowAny])
def health_check(request):
    """Lightweight liveness check endpoint."""
    return Response({
        'status': 'healthy',
        'services': {'text_analyzer': True, 'product_search': True},
    })


@api_view(['GET'])
@permission_classes([AllowAny])
@throttle_classes([SearchAnonRateThrottle, SearchUserRateThrottle])
def get_alternatives(request):
    """Return healthier product alternatives within the same category."""
    category = request.query_params.get('category', '').strip()
    nutriscore = request.query_params.get('nutriscore', '').strip()
    product_name = request.query_params.get('name', '').strip()

    if not category:
        return Response(
            {'success': False, 'error': 'NO_CATEGORY', 'message': 'Category is required.', 'alternatives': []},
            status=status.HTTP_400_BAD_REQUEST,
        )

    result = off_find_alternatives(category, nutriscore, product_name)
    return Response(result, status=status.HTTP_200_OK)


@api_view(['GET'])
@permission_classes([AllowAny])
@extend_schema(tags=["Support"], summary="Support/donation links (free access)")
def support(request):
    """Return public support/donation links."""
    message = os.getenv(
        "DONATION_MESSAGE",
        "If you find Ingrexa helpful, consider supporting the creator.",
    )
    links = {}
    buy_me_a_coffee_url = os.getenv("DONATION_BUY_ME_A_COFFEE_URL", "").strip()
    upi_url = os.getenv("DONATION_UPI_URL", "").strip()
    if buy_me_a_coffee_url:
        links["buy_me_a_coffee_url"] = buy_me_a_coffee_url
    if upi_url:
        links["upi_url"] = upi_url

    return Response(
        {"success": True, "message": message, "links": links},
        status=status.HTTP_200_OK,
    )


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
@extend_schema(tags=["User Data"], summary="Favorites (GET list, POST toggle/add)")
def favorites(request):
    """List or toggle a user's favorite products."""
    if request.method == "GET":
        qs = ProductFavorite.objects.filter(user=request.user).select_related("product").order_by("-created_at")
        return Response(
            {"success": True, "items": ProductFavoriteSerializer(qs, many=True).data},
            status=status.HTTP_200_OK,
        )

    raw_barcode = request.data.get("product_barcode") or request.data.get("barcode") or ""
    barcode = str(raw_barcode).strip()
    if not barcode:
        return Response(
            {"success": False, "error": "NO_PRODUCT_BARCODE", "message": "Provide product_barcode."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    product = Product.objects.filter(barcode=barcode).first()
    if not product:
        return Response(
            {"success": False, "error": "PRODUCT_NOT_FOUND", "message": "Product not found in local DB."},
            status=status.HTTP_404_NOT_FOUND,
        )

    existing = ProductFavorite.objects.filter(user=request.user, product=product).first()
    if existing:
        existing.delete()
        return Response(
            {"success": True, "status": "removed", "product_barcode": barcode},
            status=status.HTTP_200_OK,
        )

    ProductFavorite.objects.create(user=request.user, product=product)
    return Response(
        {"success": True, "status": "added", "product_barcode": barcode},
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@extend_schema(tags=["User Data"], summary="Analysis history for the authenticated user")
def analysis_history(request):
    """Return recent saved analyses for the authenticated user (up to 50)."""
    try:
        limit = int(request.query_params.get("limit", "20"))
    except ValueError:
        limit = 20
    limit = max(1, min(limit, 50))

    base_qs = AnalysisRecord.objects.filter(user=request.user).order_by("-created_at")
    items = base_qs[:limit]
    return Response(
        {"success": True, "count": base_qs.count(), "items": AnalysisRecordSerializer(items, many=True).data},
        status=status.HTTP_200_OK,
    )


def _get_razorpay_client() -> Optional[razorpay.Client]:
    key_id = os.getenv("RAZORPAY_KEY_ID")
    key_secret = os.getenv("RAZORPAY_KEY_SECRET")
    if not key_id or not key_secret:
        return None
    return razorpay.Client(auth=(key_id, key_secret))


@api_view(['POST'])
@permission_classes([AllowAny])
@extend_schema(tags=["Finances"], summary="Create a new Razorpay Order")
def create_razorpay_order(request):
    """Create a Razorpay order in INR (converted to paisa)."""
    try:
        amount_in_rupees = int(request.data.get('amount', 49))
    except (TypeError, ValueError):
        return Response(
            {'success': False, 'message': 'Amount must be a valid integer.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if amount_in_rupees < 1 or amount_in_rupees > 100000:
        return Response(
            {'success': False, 'message': 'Amount must be between 1 and 100000 INR.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    client = _get_razorpay_client()
    if client is None:
        return Response(
            {'success': False, 'message': 'Payment gateway is not configured.'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    try:
        order = client.order.create(data={
            'amount': amount_in_rupees * 100,
            'currency': 'INR',
            'payment_capture': 1,
        })
        return Response(
            {
                'success': True,
                'order_id': order['id'],
                'amount': order['amount'],
                'currency': order['currency'],
                'key_id': os.getenv("RAZORPAY_KEY_ID"),
            },
            status=status.HTTP_200_OK,
        )
    except Exception as exc:
        logger.error("Razorpay order creation failed: %s", exc)
        return Response(
            {'success': False, 'message': 'Failed to create payment order.'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@api_view(['POST'])
@permission_classes([AllowAny])
@extend_schema(tags=["Finances"], summary="Verify a Razorpay Payment")
def verify_razorpay_payment(request):
    """Verify the Razorpay payment signature returned by the checkout modal."""
    order_id = request.data.get('razorpay_order_id')
    payment_id = request.data.get('razorpay_payment_id')
    signature = request.data.get('razorpay_signature')

    if not order_id or not payment_id or not signature:
        return Response(
            {'success': False, 'message': 'Missing payment verification parameters.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    client = _get_razorpay_client()
    if client is None:
        return Response(
            {'success': False, 'message': 'Payment gateway is not configured.'},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )

    try:
        client.utility.verify_payment_signature({
            'razorpay_order_id': order_id,
            'razorpay_payment_id': payment_id,
            'razorpay_signature': signature,
        })
        return Response(
            {'success': True, 'message': 'Payment verified successfully.'},
            status=status.HTTP_200_OK,
        )
    except razorpay.errors.SignatureVerificationError:
        logger.warning("Razorpay signature verification failed for order %s", order_id)
        return Response(
            {'success': False, 'message': 'Invalid payment signature.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    except Exception as exc:
        logger.error("Razorpay verification error: %s", exc)
        return Response(
            {'success': False, 'message': 'Internal server error during verification.'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


@csrf_exempt
@api_view(['POST'])
@permission_classes([AllowAny])
@extend_schema(tags=["Finances"], summary="Handle Razorpay Webhooks (Success/Failed events)")
def razorpay_webhook(request):
    """Handle asynchronous Razorpay webhook events after verifying the HMAC signature."""
    webhook_signature = request.headers.get('X-Razorpay-Signature')
    webhook_secret = os.getenv("RAZORPAY_WEBHOOK_SECRET")
    client = _get_razorpay_client()

    if client is None or not webhook_secret:
        return Response({'status': 'webhook not configured'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    if not webhook_signature:
        return Response({'status': 'missing signature'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        webhook_body = request.body.decode('utf-8')
        client.utility.verify_webhook_signature(webhook_body, webhook_signature, webhook_secret)
        event_data = json.loads(webhook_body)
        event_type = event_data.get('event')
        logger.info("Razorpay webhook event received: %s", event_type)
        return Response({'status': 'ok'}, status=status.HTTP_200_OK)
    except razorpay.errors.SignatureVerificationError:
        logger.warning("Invalid Razorpay webhook signature")
        return Response({'status': 'invalid signature'}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as exc:
        logger.error("Razorpay webhook error: %s", exc)
        return Response({'status': 'error'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

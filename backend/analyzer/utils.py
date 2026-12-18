"""Shared utilities for request metadata, email delivery, and analysis persistence."""
import logging
import os
from typing import Any, Dict, Optional

import requests as http_requests
from django.conf import settings
from django.core.mail import send_mail

logger = logging.getLogger("analyzer")


def get_client_ip(request) -> str:
    """Return the client IP address, honoring the leftmost X-Forwarded-For hop."""
    x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")


def get_user_agent(request) -> str:
    """Return the User-Agent header string if present."""
    return request.META.get("HTTP_USER_AGENT", "")


def send_email_with_fallback(
    subject: str,
    body: str,
    to_email: str,
    from_label: str = "Ingrexa",
) -> bool:
    """
    Send a plain-text email via Django SMTP and fall back to Resend HTTP API.

    Returns True if either transport succeeds, False otherwise.
    """
    if not to_email:
        logger.warning("Email skipped: no recipient address configured.")
        return False

    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "") or os.getenv("EMAIL_HOST_USER", "")
    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=from_email,
            recipient_list=[to_email],
            fail_silently=False,
        )
        logger.info("Email sent via SMTP to %s", to_email)
        return True
    except Exception as smtp_err:
        logger.warning("SMTP send failed (%s); attempting Resend fallback.", smtp_err)

    resend_api_key = os.getenv("RESEND_API_KEY", "")
    if not resend_api_key:
        logger.warning("Resend API key is not configured; email not sent.")
        return False

    sender = os.getenv("RESEND_FROM_EMAIL", f"{from_label} <onboarding@resend.dev>")
    try:
        resp = http_requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {resend_api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": sender,
                "to": [to_email],
                "subject": subject,
                "text": body,
            },
            timeout=15,
        )
        resp.raise_for_status()
        logger.info("Email sent via Resend API to %s (status=%s)", to_email, resp.status_code)
        return True
    except Exception as resend_err:
        logger.error("Resend API fallback failed: %s", resend_err)
        return False


def enrich_analysis_with_product_info(
    analysis_result: Dict[str, Any],
    product_info: Optional[Dict[str, Any]],
    barcode: str = "",
) -> Dict[str, Any]:
    """Attach product metadata from the database to an analysis result payload."""
    if not product_info:
        return analysis_result

    analysis_result["product_info"] = product_info
    product_block = analysis_result.setdefault("product", {})
    product_block["name"] = product_info.get("name", product_block.get("name", "Unknown"))
    product_block["brand"] = product_info.get("brand", "Unknown")
    product_block["image_url"] = product_info.get("image_url", "")
    product_block["nutriscore_grade"] = product_info.get("nutriscore_grade", "")

    analysis_result["_product_meta"] = {
        "name": product_info.get("name", ""),
        "brand": product_info.get("brand", ""),
        "image_url": product_info.get("image_url", ""),
        "categories": product_info.get("categories", ""),
        "nutriscore_grade": product_info.get("nutriscore_grade", ""),
        "barcode": barcode,
        "nutriments": product_info.get("nutriments"),
    }
    return analysis_result


def save_analysis_record(
    user,
    analysis_result: Dict[str, Any],
    ingredients_text: str,
    user_goal: str,
    food_type: str,
    barcode: str = "",
) -> None:
    """Persist an AnalysisRecord without failing the parent request on DB errors."""
    if not user:
        return

    from .models import AnalysisRecord

    try:
        product_data = analysis_result.get("product", {}) or {}
        analysis_for_storage = {
            k: v for k, v in analysis_result.items() if k != "raw_ingredients_text"
        }
        AnalysisRecord.objects.create(
            user=user,
            input_method=AnalysisRecord.INPUT_BARCODE if barcode else AnalysisRecord.INPUT_TEXT,
            input_text_preview=ingredients_text.strip()[:400],
            product_name=product_data.get("name", ""),
            product_brand=product_data.get("brand", ""),
            user_goal=user_goal,
            food_type=food_type,
            confidence=analysis_result.get("confidence"),
            score=analysis_result.get("score"),
            nova_group=analysis_result.get("nova_group"),
            nutriscore_grade=product_data.get("nutriscore_grade", "") or "",
            analysis_json=analysis_for_storage,
        )
    except Exception as exc:
        logger.warning("Could not save AnalysisRecord: %s", type(exc).__name__)

"""Celery background tasks for AI ingredient analysis and contact-form email delivery."""
from __future__ import annotations

import logging
import os

from celery import shared_task

logger = logging.getLogger("analyzer")


@shared_task(
    bind=True,
    name="analyzer.tasks.analyze_ingredients_task",
    max_retries=3,
    default_retry_delay=10,
    acks_late=True,
    reject_on_worker_lost=True,
)
def analyze_ingredients_task(
    self,
    text: str,
    macros: dict,
    food_type: str,
    user_goal: str,
    user_id: int | None = None,
    input_method: str = "manual",
    barcode: str = "",
    product_info: dict | None = None,
    ai_provider: str | None = None,
):
    """Run ingredient analysis asynchronously and persist history for authenticated users."""
    from django.contrib.auth import get_user_model

    from .ai_service import analyze_product_from_text
    from .utils import enrich_analysis_with_product_info, save_analysis_record

    try:
        analysis_result = analyze_product_from_text(
            text=text,
            macros=macros or {},
            food_type=food_type,
            user_goal=user_goal,
            ai_provider=ai_provider,
        )
        enrich_analysis_with_product_info(analysis_result, product_info, barcode=barcode)
        analysis_result["input_method"] = input_method
        analysis_result["raw_ingredients_text"] = text

        if user_id and analysis_result.get("success", True):
            user = get_user_model().objects.filter(pk=user_id).first()
            save_analysis_record(
                user=user,
                analysis_result=analysis_result,
                ingredients_text=text,
                user_goal=user_goal,
                food_type=food_type,
                barcode=barcode,
            )

        return analysis_result
    except Exception as exc:
        logger.exception("analyze_ingredients_task failed: %s", exc)
        raise self.retry(exc=exc, countdown=10 * (2 ** self.request.retries))


@shared_task(
    bind=True,
    name="analyzer.tasks.send_contact_email_task",
    max_retries=3,
    default_retry_delay=30,
    acks_late=True,
)
def send_contact_email_task(self, name: str, email: str, message: str):
    """Send a contact-form email via SMTP with Resend fallback."""
    from .utils import send_email_with_fallback

    from_email = os.environ.get("EMAIL_HOST_USER", "")
    to_email = os.environ.get("CONTACT_EMAIL_RECIPIENT", from_email)
    subject = f"New Contact Message from {name}"
    body = (
        f"New contact message from Ingrexa:\n\n"
        f"From: {name}\n"
        f"Email: {email}\n\n"
        f"Message:\n{message}\n\n"
        f"---\nSent from Ingrexa Contact Form"
    )

    sent = send_email_with_fallback(subject, body, to_email, from_label="Ingrexa Contact")
    if not sent and os.environ.get("RESEND_API_KEY"):
        raise self.retry(
            exc=RuntimeError("Email delivery failed across SMTP and Resend"),
            countdown=30 * (2 ** self.request.retries),
        )
    return {"sent": sent, "to": to_email}

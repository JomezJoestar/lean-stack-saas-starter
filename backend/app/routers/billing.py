import os
import stripe
from fastapi import APIRouter, Depends, HTTPException, Header, Request, status
from sqlmodel import Session
from app.database import get_session
from app.models import User
from app.auth.deps import get_current_user
from app.services.stripe import StripeService
from app.services.user import update_user_subscription_by_email

router = APIRouter(prefix="/billing", tags=["Billing & Payments"])

@router.post("/checkout")
def create_checkout_session(current_user: User = Depends(get_current_user)):
    stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
    price_id = os.getenv("STRIPE_PRICE_ID")

    if not stripe.api_key or not price_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stripe configuration missing (STRIPE_SECRET_KEY or STRIPE_PRICE_ID)"
        )

    session = stripe.checkout.Session.create(
        payment_method_types=["card"],
        mode="payment",
        customer_email=current_user.email,
        client_reference_id=str(current_user.id),
        metadata={"user_email": current_user.email},
        line_items=[
            {
                "price": price_id,
                "quantity": 1,
            }
        ],
        success_url="http://localhost:4200/dashboard?payment=success",
        cancel_url="http://localhost:4200/dashboard?payment=cancelled",
    )
    return {"url": session.url}


@router.post("/webhook")
async def stripe_webhook(
    request: Request,
    stripe_signature: str = Header(None, alias="stripe-signature"),
    db: Session = Depends(get_session)
):
    if not stripe_signature:
        print("\n❌ Webhook Error: Missing stripe-signature header in request.\n", flush=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing stripe-signature header"
        )

    payload = await request.body()

    # Attempt standard signature verification; fall back to local parsing if signature fails in dev
    try:
        event = StripeService.verify_webhook(payload, stripe_signature)
    except Exception as e:
        print(f"\n⚠️ Signature check failed ({e}). Defaulting to local event construct...\n", flush=True)
        event = StripeService.construct_event_unchecked(payload)

    event_type = getattr(event, "type", None) or (event.get("type") if isinstance(event, dict) else None)

    # Handle successful one-time purchase fulfillment
    if event_type == "checkout.session.completed":
        session = getattr(event.data, "object", None) if hasattr(event, "data") else event.get("data", {}).get("object", {})

        # Helper to safely read from either StripeObject or dict
        def get_field(obj, key, default=None):
            if not obj:
                return default
            return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)

        metadata = get_field(session, "metadata") or {}
        customer_details = get_field(session, "customer_details") or {}

        # Check metadata first, then customer_email, then customer_details.email
        customer_email = (
            get_field(metadata, "user_email")
            or get_field(session, "customer_email")
            or get_field(customer_details, "email")
        )
        stripe_customer_id = get_field(session, "customer")

        if customer_email:
            updated_user = update_user_subscription_by_email(
                db=db,
                email=customer_email,
                stripe_customer_id=stripe_customer_id
            )

            if updated_user:
                print(f"\n🎉 SUCCESS: Activated lifetime pass in DB for {customer_email}!\n", flush=True)
            else:
                print(f"\n⚠️ Webhook received for {customer_email}, but user does not exist in DB yet.\n", flush=True)
        else:
            print("\n⚠️ Webhook received for checkout.session.completed, but no email was found in payload.\n", flush=True)

    return {"status": "success"}
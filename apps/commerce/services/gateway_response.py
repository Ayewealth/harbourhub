"""Helpers for ``Payment.gateway_response``, the JSON blob kept per payment.

Gateway payloads replace this blob wholesale (a retry stores the new
initialisation response, a finalize stores the charge payload). Evidence that
must outlive those writes, namely charges that arrived on a superseded
reference, lives under ``UNMATCHED_KEY`` and is carried forward by
``replace_gateway_response``.
"""
from decimal import Decimal

UNMATCHED_KEY = "unmatched_charge_references"
UNMATCHED_LIMIT = 20


def replace_gateway_response(payment, new_payload):
    """Set ``payment.gateway_response`` to ``new_payload``, keeping the
    unmatched-charge record of the value it replaces. Does not save."""
    merged = dict(new_payload) if isinstance(new_payload, dict) else {}
    old = payment.gateway_response
    kept = old.get(UNMATCHED_KEY) if isinstance(old, dict) else None
    if kept:
        merged[UNMATCHED_KEY] = kept
    payment.gateway_response = merged


def entry_reference(entry):
    """Reference of one recorded entry (a legacy plain string or a dict)."""
    if isinstance(entry, dict):
        return entry.get("reference")
    return entry


def unmatched_references(gateway_response):
    """References recorded as unmatched charges, oldest first."""
    if not isinstance(gateway_response, dict):
        return []
    entries = gateway_response.get(UNMATCHED_KEY) or []
    return [
        ref for ref in (entry_reference(entry) for entry in entries) if ref
    ]


def build_unmatched_entry(reference, data):
    """The durable record of one unmatched charge, from the webhook data."""
    amount = None
    try:
        kobo = data.get("amount")
        if kobo is not None and not isinstance(kobo, bool):
            amount = str(
                (Decimal(str(kobo)) / Decimal(100)).quantize(Decimal("0.01"))
            )
    except (ArithmeticError, ValueError, TypeError):
        amount = None
    customer = data.get("customer")
    email = customer.get("email") if isinstance(customer, dict) else None
    return {
        "reference": reference,
        "amount": amount,
        "currency": data.get("currency") or None,
        "customer_email": email or None,
    }


def append_unmatched_entry(gateway_response, entry):
    """Return a copy of ``gateway_response`` with ``entry`` appended, keeping
    only the most recent ``UNMATCHED_LIMIT`` entries."""
    response = dict(gateway_response or {})
    recorded = list(response.get(UNMATCHED_KEY) or [])
    recorded.append(entry)
    response[UNMATCHED_KEY] = recorded[-UNMATCHED_LIMIT:]
    return response

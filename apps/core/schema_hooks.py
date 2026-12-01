"""drf-spectacular postprocessing hooks."""

# Legacy account email flags. They are read-only, derived from
# NotificationPreference, and kept only so older clients keep working.
DEPRECATED_FIELDS = {
    "UserPreference": (
        "email_newsletter",
        "email_promotions",
        "email_order_updates",
        "email_unsubscribe_all",
    ),
    "PatchedUserPreference": (
        "email_newsletter",
        "email_promotions",
        "email_order_updates",
        "email_unsubscribe_all",
    ),
}


def mark_deprecated_fields(result, generator, request, public):
    """OpenAPI 3.0 has a ``deprecated`` flag on schema objects; set it."""
    schemas = result.get("components", {}).get("schemas", {})
    for component, fields in DEPRECATED_FIELDS.items():
        properties = schemas.get(component, {}).get("properties", {})
        for name in fields:
            if name in properties:
                properties[name]["deprecated"] = True
    return result

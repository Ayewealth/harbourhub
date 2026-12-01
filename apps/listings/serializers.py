# listings/serializers.py
from rest_framework import serializers
from django.db import transaction
from drf_spectacular.utils import extend_schema_field

from .models import Listing, ListingImage, ListingDocument
from .public import (
    APPROVAL_REQUIRED_ERROR,
    can_publish,
    get_platform_config,
    is_admin,
    validate_listing_type_enabled,
)
from apps.core.currency import CurrencyConverterMixin


CURRENCY_SYMBOLS = {
    "NGN": "₦",
    "USD": "$",
    "EUR": "€",
    # add others as needed
}


def _unset_other_featured_for_user(user, exclude_pk=None):
    """
    Utility to unset other featured listings for a user.
    Uses a single DB UPDATE for performance and atomicity (should be called inside a transaction).
    """
    qs = Listing.objects.filter(user=user, featured=True)
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    qs.update(featured=False)


class ListingImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ListingImage
        fields = ("id", "image", "caption", "is_primary", "sort_order")

    def validate_image(self, value):
        if value.size > 10 * 1024 * 1024:
            raise serializers.ValidationError("Image file too large (> 10MB)")
        allowed_types = ["image/jpeg", "image/png", "image/webp"]
        content_type = getattr(value, "content_type", None)
        if content_type and content_type not in allowed_types:
            raise serializers.ValidationError(
                "Unsupported image type. Only JPEG, PNG, and WebP are allowed."
            )
        return value


class ListingDocumentSerializer(serializers.ModelSerializer):
    class Meta:
        model = ListingDocument
        fields = ("id", "document", "name", "description",
                  "file_size", "created_at")
        read_only_fields = ("file_size", "created_at")

    def validate_document(self, value):
        if value.size > 50 * 1024 * 1024:
            raise serializers.ValidationError(
                "Document file too large (> 50MB)")
        allowed_types = [
            "application/pdf",
            "application/msword",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.ms-excel",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "text/plain",
            "image/jpeg",
            "image/png",
        ]
        content_type = getattr(value, "content_type", None)
        if content_type and content_type not in allowed_types:
            raise serializers.ValidationError(
                "Unsupported file type. Only PDF, DOC, DOCX, XLS, XLSX, TXT, and images are allowed."
            )
        return value


class ListingListSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ["price"]

    category_name = serializers.CharField(
        source="category.name", read_only=True)
    category_full_name = serializers.CharField(
        source="category.get_full_name", read_only=True)
    store_name = serializers.CharField(
        source="store.name", read_only=True)
    store_slug = serializers.CharField(
        source="store.slug", read_only=True)
    store_logo = serializers.SerializerMethodField()
    owner_name = serializers.CharField(
        source="user.get_full_name", read_only=True)
    owner_company = serializers.CharField(
        source="user.company", read_only=True)
    primary_image = serializers.SerializerMethodField()
    location_display = serializers.SerializerMethodField()
    currency_symbol = serializers.SerializerMethodField()
    average_rating = serializers.SerializerMethodField()
    review_count = serializers.SerializerMethodField()

    class Meta:
        model = Listing
        fields = (
            "id", "title", "description", "category", "store", "store_name", "store_slug", "category_name", "category_full_name",
            "listing_type", "price", "currency", "currency_symbol", "price_unit", "negotiable",
            "min_order_quantity", "available_quantity",
            "location", "location_display", "country", "city",
            "contact_name", "contact_email", "contact_phone",
            "manufacturer", "model", "year", "condition",
            "status", "featured", "views_count", "inquiries_count",
            "average_rating", "review_count",
            "owner_name", "owner_company", "primary_image",
            "store_logo",
            "created_at", "updated_at", "published_at",
        )
        read_only_fields = ("views_count", "inquiries_count",
                            "created_at", "updated_at", "published_at")

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_primary_image(self, obj):
        primary_image = obj.images.filter(is_primary=True).first()
        if primary_image:
            try:
                request = self.context.get("request")
                return request.build_absolute_uri(primary_image.image.url) if request else primary_image.image.url
            except Exception:
                return None
        return None

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_store_logo(self, obj):
        if obj.store and obj.store.logo:
            try:
                request = self.context.get("request")
                return request.build_absolute_uri(obj.store.logo.url) if request else obj.store.logo.url
            except Exception:
                return None
        return None

    @extend_schema_field(serializers.CharField())
    def get_location_display(self, obj):
        parts = [p for p in [obj.city, obj.state_province, obj.country] if p]
        return ", ".join(parts) if parts else obj.location

    @extend_schema_field(serializers.CharField())
    def get_currency_symbol(self, obj):
        return CURRENCY_SYMBOLS.get(obj.currency, obj.currency)

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_average_rating(self, obj):
        return obj.average_rating

    @extend_schema_field(serializers.IntegerField())
    def get_review_count(self, obj):
        v = getattr(obj, "review_count", None)
        return int(v) if v is not None else 0


class ListingDetailSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ["price"]

    category_name = serializers.CharField(
        source="category.name", read_only=True)
    store_name = serializers.CharField(
        source="store.name", read_only=True)
    store_slug = serializers.CharField(
        source="store.slug", read_only=True)
    store_logo = serializers.SerializerMethodField()
    category_full_name = serializers.CharField(
        source="category.get_full_name", read_only=True)
    owner = serializers.SerializerMethodField()
    images = ListingImageSerializer(many=True, read_only=True)
    documents = ListingDocumentSerializer(many=True, read_only=True)
    location_display = serializers.SerializerMethodField()
    currency_symbol = serializers.SerializerMethodField()
    average_rating = serializers.SerializerMethodField()

    class Meta:
        model = Listing
        fields = (
            "id", "title", "description", "category", "store", "store_name", "store_slug", "store_logo", "category_name", "category_full_name",
            "listing_type", "price", "currency", "currency_symbol", "price_unit", "negotiable",
            "min_order_quantity", "available_quantity",
            "location", "location_display", "country", "state_province", "city",
            "contact_name", "contact_email", "contact_phone",
            "manufacturer", "model", "year", "condition", "service_area",
            "status", "featured", "views_count", "inquiries_count",
            "owner", "images", "documents", "average_rating",
            "created_at", "updated_at", "published_at", "expires_at"
        )
        read_only_fields = ("views_count", "inquiries_count",
                            "created_at", "updated_at", "published_at")

    @extend_schema_field(serializers.DictField())
    def get_owner(self, obj):
        return {
            "id": obj.user.id,
            "name": obj.user.get_full_name(),
            "company": obj.user.company,
            "role": obj.user.role,
            "is_verified": obj.user.is_verified,
            "date_joined": obj.user.date_joined,
        }

    @extend_schema_field(serializers.FloatField(allow_null=True))
    def get_average_rating(self, obj):
        return obj.average_rating

    @extend_schema_field(serializers.CharField())
    def get_location_display(self, obj):
        parts = [p for p in [obj.city, obj.state_province, obj.country] if p]
        return ", ".join(parts) if parts else obj.location

    @extend_schema_field(serializers.CharField())
    def get_currency_symbol(self, obj):
        return CURRENCY_SYMBOLS.get(obj.currency, obj.currency)

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_store_logo(self, obj):
        if obj.store and obj.store.logo:
            try:
                request = self.context.get("request")
                return request.build_absolute_uri(obj.store.logo.url) if request else obj.store.logo.url
            except Exception:
                return None
        return None


class ListingCreateUpdateSerializer(serializers.ModelSerializer):
    """
    Creator/updater serializer.
    Owners can set featured=True; when featured=True we unset any other featured listings
    for that owner automatically.
    """
    images_data = serializers.ListField(child=serializers.ImageField(
    ), write_only=True, required=False, allow_empty=True)
    documents_data = serializers.ListField(
        child=serializers.FileField(), write_only=True, required=False, allow_empty=True)
    images = ListingImageSerializer(many=True, read_only=True)
    documents = ListingDocumentSerializer(many=True, read_only=True)
    currency = serializers.CharField(required=False, max_length=3)
    store = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = Listing
        fields = (
            "id", "title", "description", "category", "store", "listing_type",
            "price", "currency", "price_unit", "negotiable",
            "min_order_quantity", "available_quantity",
            "location", "country", "state_province", "city",
            "contact_name", "contact_email", "contact_phone",
            "manufacturer", "model", "year", "condition", "service_area",
            "status", "featured", "expires_at", "images_data", "documents_data", "images", "documents"
        )

    def validate_category(self, value):
        if not value.is_active:
            raise serializers.ValidationError(
                "Selected category is not active.")
        return value

    def validate_listing_type(self, value):
        user = self.context["request"].user
        if value == Listing.Type.SERVICE and not user.is_service_provider:
            raise serializers.ValidationError(
                "Only service providers can create service listings.")
        if value in [Listing.Type.SELL, Listing.Type.RENT, Listing.Type.LEASE] and not user.is_seller:
            raise serializers.ValidationError(
                "Only sellers can create equipment listings.")
        return value

    def validate_price(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Price cannot be negative.")
        return value

    def validate(self, attrs):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        config = get_platform_config()

        # Pull repeated file fields from request.FILES manually
        if request and hasattr(request, 'FILES'):
            images = request.FILES.getlist('images_data')
            if images:
                attrs['images_data'] = images

            documents = request.FILES.getlist('documents_data')
            if documents:
                attrs['documents_data'] = documents

        images_data = attrs.get('images_data', [])
        existing_count = self.instance.images.count() if self.instance else 0
        max_images = 5
        if existing_count + len(images_data) > max_images:
            raise serializers.ValidationError(
                f'A listing can have a maximum of {max_images} images. '
                f'You currently have {existing_count}, trying to add {len(images_data)}.'
            )

        if self.instance and "featured" in attrs and user != self.instance.user:
            raise serializers.ValidationError(
                "You can only change featured flag for your own listings.")

        incoming_type = attrs.get("listing_type")
        current_type = getattr(self.instance, "listing_type", None)
        type_changed = self.instance is None or (
            incoming_type is not None and incoming_type != current_type
        )
        if type_changed and incoming_type:
            error = validate_listing_type_enabled(incoming_type, config)
            if error:
                raise serializers.ValidationError({"listing_type": [error]})

        incoming_status = attrs.get("status")
        if (
            incoming_status in (Listing.Status.FLAGGED, Listing.Status.SUSPENDED)
            and not is_admin(user)
        ):
            raise serializers.ValidationError(
                {"status": ["This status can only be set by an administrator."]}
            )

        if self.instance is None:
            if is_admin(user):
                attrs["status"] = incoming_status or Listing.Status.DRAFT
            elif config.listing_approval_required:
                # Every seller-created listing waits for approval.
                attrs["status"] = Listing.Status.DRAFT
            else:
                attrs["status"] = incoming_status or Listing.Status.PUBLISHED
        elif (
            incoming_status == Listing.Status.PUBLISHED
            and not can_publish(self.instance, user, config)
        ):
            raise serializers.ValidationError(
                {"status": [APPROVAL_REQUIRED_ERROR]}
            )

        # Cross-field stock rule, merged with the stored values so a PATCH of
        # one field cannot strand a listing nobody can buy. On an update it
        # runs only when the request touches a stock field: a sale can leave a
        # listing at 0 < available < MoQ, and that must not block an unrelated
        # edit such as a new title.
        min_qty = attrs.get(
            "min_order_quantity",
            getattr(self.instance, "min_order_quantity", 1),
        )
        available = (
            attrs["available_quantity"]
            if "available_quantity" in attrs
            else getattr(self.instance, "available_quantity", None)
        )
        touches_stock = self.instance is None or (
            "min_order_quantity" in attrs or "available_quantity" in attrs
        )
        if (
            touches_stock
            and available is not None
            and min_qty is not None
            and 0 < available < min_qty
        ):
            raise serializers.ValidationError({
                "available_quantity": [
                    "Available quantity must be at least the minimum "
                    f"order quantity ({min_qty})."
                ]
            })

        if attrs.get("listing_type") == Listing.Type.SERVICE and not attrs.get(
            "service_area"
        ):
            attrs["service_area"] = attrs.get("location", "")
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        images_data = validated_data.pop("images_data", [])
        documents_data = validated_data.pop("documents_data", [])
        request = self.context.get("request")
        owner = getattr(request, "user", None)
        if owner is None or not owner.is_authenticated:
            raise serializers.ValidationError(
                {"detail": "Authentication is required to create a listing."}
            )

        store = getattr(owner, "store", None)
        if store is None:
            raise serializers.ValidationError(
                {"store": "Complete seller onboarding before creating a listing."}
            )

        validated_data.pop("store", None)
        validated_data["user"] = owner
        validated_data["store"] = store
        featured_flag = validated_data.pop("featured", False)

        listing = Listing.objects.create(**validated_data)
        self._create_images(listing, images_data)
        self._create_documents(listing, documents_data)

        if featured_flag:
            listing.featured = True
            listing.save(update_fields=["featured"])
            _unset_other_featured_for_user(owner, exclude_pk=listing.pk)

        return listing

    @transaction.atomic
    def update(self, instance, validated_data):
        images_data = validated_data.pop("images_data", [])
        documents_data = validated_data.pop("documents_data", [])
        validated_data.pop("store", None)

        featured_flag = validated_data.get("featured", None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if featured_flag:
            _unset_other_featured_for_user(
                instance.user, exclude_pk=instance.pk)

        if images_data:
            self._append_images(instance, images_data)

        if documents_data:
            self._append_documents(instance, documents_data)

        return instance

    def _create_images(self, listing, images_data):
        for i, image_data in enumerate(images_data):
            ListingImage.objects.create(
                listing=listing, image=image_data, is_primary=(i == 0), sort_order=i
            )

    def _create_documents(self, listing, documents_data):
        for doc_data in documents_data:
            ListingDocument.objects.create(
                listing=listing, document=doc_data, name=getattr(
                    doc_data, "name", "")
            )

    def _append_images(self, listing, images_data):
        start_order = listing.images.count()
        has_primary = listing.images.filter(is_primary=True).exists()

        for i, image_data in enumerate(images_data):
            ListingImage.objects.create(
                listing=listing,
                image=image_data,
                is_primary=(not has_primary and i == 0),
                sort_order=start_order + i,
            )

    def _append_documents(self, listing, documents_data):
        for doc_data in documents_data:
            ListingDocument.objects.create(
                listing=listing,
                document=doc_data,
                name=getattr(doc_data, "name", "")
            )


class MyListingSerializer(CurrencyConverterMixin, serializers.ModelSerializer):
    monetary_fields = ["price"]

    category_name = serializers.CharField(
        source="category.name", read_only=True)
    primary_image = serializers.SerializerMethodField()
    images_count = serializers.SerializerMethodField()
    documents_count = serializers.SerializerMethodField()
    currency_symbol = serializers.SerializerMethodField()
    in_stock = serializers.SerializerMethodField()

    class Meta:
        model = Listing
        fields = (
            "id", "title", "category_name", "listing_type", "price", "currency", "currency_symbol",
            "min_order_quantity", "available_quantity", "in_stock",
            "location", "status", "featured", "views_count", "inquiries_count",
            "primary_image", "images_count", "documents_count",
            "created_at", "updated_at", "published_at", "expires_at"
        )

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_primary_image(self, obj):
        primary_image = obj.images.filter(is_primary=True).first()
        if primary_image:
            try:
                request = self.context.get("request")
                return request.build_absolute_uri(primary_image.image.url) if request else primary_image.image.url
            except Exception:
                return None
        return None

    @extend_schema_field(serializers.IntegerField())
    def get_images_count(self, obj):
        return obj.images.count()

    @extend_schema_field(serializers.IntegerField())
    def get_documents_count(self, obj):
        return obj.documents.count()

    @extend_schema_field(serializers.CharField())
    def get_currency_symbol(self, obj):
        return CURRENCY_SYMBOLS.get(obj.currency, obj.currency)

    @extend_schema_field(serializers.BooleanField())
    def get_in_stock(self, obj):
        # NULL means unlimited stock.
        return obj.available_quantity is None or obj.available_quantity > 0

class PublicRecentSaleSerializer(serializers.Serializer):
    """Minimal order info for public hero page."""
    id = serializers.IntegerField(source="order.id", read_only=True)
    listing_id = serializers.IntegerField(source="listing.id", read_only=True)
    listing_title = serializers.CharField(source="listing.title", read_only=True)
    store_name = serializers.CharField(source="order.store.name", read_only=True)
    store_slug = serializers.CharField(source="order.store.slug", read_only=True)
    order_type = serializers.CharField(source="purchase_type", read_only=True)
    total_amount = serializers.DecimalField(source="order.total_amount", max_digits=14, decimal_places=2, read_only=True)
    currency = serializers.CharField(source="order.currency", read_only=True)
    placed_at = serializers.DateTimeField(source="order.placed_at", read_only=True)
    primary_image = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_primary_image(self, obj):
        if not obj.listing:
            return None
        primary = obj.listing.images.filter(is_primary=True).first()
        if primary:
            try:
                request = self.context.get("request")
                return request.build_absolute_uri(primary.image.url) if request else primary.image.url
            except Exception:
                return None
        return None

from tests.stock_helpers import set_product_stock
# pyright: reportMissingImports=false
# pyright: reportMissingModuleSource=false
# pyright: reportCallIssue=false
# pyright: reportAbstractUsage=false
import pytest
import tempfile
import base64
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple


from app.core.exceptions import (
    DomainException,
    EntityNotFoundError,
    EntityAlreadyExistsError,
    DomainValidationError,
    PermissionDeniedError,
    BusinessRuleViolationError,
)
from app.services.storage import (
    BaseStorageService,
    LocalStorageService,
    _DATA_IMAGE_REGEX,
)
from app.core.payment import (
    PaymentGateway,
    PaymentResult,
    PaymentGatewayRegistry,
)
from app.services.layout_html import (
    layout_logo_url,
    compact_layout_brand_logo,
    inject_custom_widget_id,
    replace_custom_widget_in_html,
)


# ==========================================
# 1. Domain Exceptions (Decoupling Transport)
# ==========================================



# ==========================================
# 2. Storage Service (OCP & Base64 Abstraction)
# ==========================================





# ==========================================
# 3. Payment Gateway Abstraction (OCP & ISP)
# ==========================================

class DummyTestGateway(PaymentGateway):
    @property
    def gateway_id(self) -> str:
        return "dummy_test"

    @property
    def display_name(self) -> str:
        return "Dummy Test Gateway"

    def create_checkout_session(
        self,
        order_id: str,
        amount: float,
        currency: str = "EUR",
        customer_email: Optional[str] = None,
        success_url: Optional[str] = None,
        cancel_url: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> PaymentResult:
        if amount > 0:
            return PaymentResult(success=True, transaction_id=f"tx_{order_id}")
        return PaymentResult(success=False, error_message="Invalid amount")

    def verify_webhook(self, payload: bytes, signature: str) -> Dict[str, Any]:
        return {"event": "payment_succeeded", "sig": signature}




# ==========================================
# 4. Layout Builder Service Utilities (SRP)
# ==========================================



# ==========================================
# 5. Observability & Correlation ID Tracing
# ==========================================





# ==========================================
# 6. Repository Pattern & Unit of Work (UoW)
# ==========================================





# ==========================================
# 7. Caching Service (Cache-Aside Pattern)
# ==========================================








# ==========================================
# 8. Event Bus (Observer Pattern)
# ==========================================



# ==========================================
# 9. Rate Limiter (Abuse Prevention)
# ==========================================



# ==========================================
# 10. SRP: Centralized Text Utilities
# ==========================================



# ==========================================
# 11. OCP: Menu Item URL Resolver Strategy
# ==========================================



# ==========================================
# 12. ISP: Segregated Payment Gateway Interfaces
# ==========================================



# ==========================================
# 13. DIP: ProductController with Unit of Work
# ==========================================



# ==========================================
# 14. SRP: ThemeService & CustomWidgetService
# ==========================================



# ==========================================
# 15. ISP: ReadOnlyRepository & WritableRepository
# ==========================================



# ==========================================
# 16. DIP: BrandController with Unit of Work & BrandRepository
# ==========================================



# ==========================================
# 17. DIP: CategoryController with Unit of Work & CategoryRepository
# ==========================================



# ==========================================
# 18. DIP: UserController with Unit of Work & UserRepository
# ==========================================



# ==========================================
# 19. SRP: Password Policy Validator in app.core.security
# ==========================================



# ==========================================
# 20. LSP: InMemoryUnitOfWork Substitution
# ==========================================



# ==========================================
# 21. SRP: CategoryTreeService Pure Hierarchy Service
# ==========================================



# ==========================================
# 22. DIP: Route Controller Factories with Unit of Work
# ==========================================



# ==========================================
# 23. OCP: Domain Events Published on EventBus
# ==========================================


# ==========================================
# 24. SRP: TwoFactorAuthService
# ==========================================



# ==========================================
# 25. SRP & DIP: Address and Page Repositories with UoW
# ==========================================



# ==========================================
# 26. LSP & ISP: MockPaymentGateway
# ==========================================



# ==========================================
# 27. DIP: Route Controller Factories with Unit of Work (Auth, Address, Page)
# ==========================================



# ==========================================
# 28. SRP: UserMapperService
# ==========================================



# ==========================================
# 29. SRP & DIP: Menu and Settings Repositories with UoW
# ==========================================



# ==========================================
# 30. DIP: Menu & Settings Route Controller Factories with Unit of Work
# ==========================================



# ==========================================
# 31. DIP: User Route Controller Factory with Unit of Work
# ==========================================



# ==========================================
# 32. SRP: PluginInstallerService Archive Validation & Security
# ==========================================



# ==========================================
# 33. SRP: AddressMapperService PII Encryption & DTO Conversion
# ==========================================



# ==========================================
# 34. SRP & OCP: StorefrontTemplateService Layout Resolution
# ==========================================



# ==========================================
# 35. DRY & SRP: Category route reuses Product Controller factory
# ==========================================



# ==========================================
# 36. OCP: BrandController Domain Events Published on EventBus
# ==========================================



# ==========================================
# 37. OCP: PageController Domain Events Published on EventBus
# ==========================================



# ==========================================
# 38. DIP & SRP: ProductController Decoupled from CategoryController
# ==========================================



# ==========================================
# 39. OCP: Strategy Pattern on MenuItemUrlResolver
# ==========================================



# ==========================================
# 40. LSP & ISP: SoftDeletableRepository & BaseRepository Protocols
# ==========================================



# ==========================================
# 41. SRP: Decomposed Plugin Subsystem Architecture
# ==========================================



# ==========================================
# 42. DIP: Controller Injection of PluginManager and EventBus
# ==========================================



# ==========================================
# 43. OCP: StorageServiceRegistry Pluggable Backends
# ==========================================



# ==========================================
# 44. SRP: ZipArchiveSafeExtractor Security & Extraction
# ==========================================



# ==========================================
# 45. ISP: Segregated Unit of Work Contracts
# ==========================================



# ==========================================
# 46. OCP: Class-Based DomainEventHandler on EventBus
# ==========================================



# ==========================================
# 47. DIP & SRP: BrandController Repository Injection
# ==========================================



# ==========================================
# 48. DIP & SRP: CategoryController Repository Injection
# ==========================================



# ==========================================
# 49. DIP & SRP: SettingsController Repository & Service Injection
# ==========================================



# ==========================================
# 50. OCP & DIP: AuthController Hasher and Token Swappability
# ==========================================



# ==========================================
# 51. SOLID Principles: SMTP & Email Service Architecture
# ==========================================
















def test_order_payment_rules_are_declared_not_hardcoded_ocp():
    """OCP: order placement asks a payment policy instead of matching vendor names."""
    import inspect
    from app.controllers.order import OrderController
    from app.core.payment_methods import (
        BUILTIN_PAYMENT_METHOD_RULES,
        PaymentMethodPolicy,
        PaymentMethodRule,
        plugin_payment_method_rules,
    )
    from app.plugins.paypal.plugin import PayPalPlugin

    source = inspect.getsource(OrderController.create_order).lower()
    for vendor_label in ("paypal\" in", "contrassegno", "cash on delivery\""):
        assert vendor_label not in source

    class GiftCardPlugin:
        def get_payment_method_rules(self):
            return [PaymentMethodRule(aliases=("gift card",), requires_verified_capture=True)]

    class NoPaymentsPlugin:
        pass

    rules = plugin_payment_method_rules([PayPalPlugin(), GiftCardPlugin(), NoPaymentsPlugin()])
    policy = PaymentMethodPolicy(lambda: [*BUILTIN_PAYMENT_METHOD_RULES, *rules])

    assert policy.requires_verified_capture("PayPal (3 rate)")
    assert policy.requires_verified_capture("Gift Card")
    assert not policy.requires_verified_capture("Bank Transfer")
    assert policy.commits_on_placement("Contrassegno")
    assert policy.commits_on_placement(" COD ")
    assert not policy.commits_on_placement("Bank Transfer")
    assert not policy.commits_on_placement(None)










def test_order_placement_collaborators_srp():
    """SRP: payment terms, cart pricing and order building are separate, testable units."""
    from types import SimpleNamespace
    from app.core.exceptions import DomainValidationError
    from app.core.payment_methods import BUILTIN_PAYMENT_METHOD_RULES, PaymentMethodPolicy, PaymentMethodRule
    from app.schemas.order import CreateOrderPayload
    from app.services.checkout.payment_terms import OrderPaymentTerms
    from app.services.checkout.pricing import price_cart
    from app.services.order_builder import OrderAmounts, OrderBuilder, ShippingRecipient
    from app.services.stock import StockLine

    policy = PaymentMethodPolicy(lambda: [
        *BUILTIN_PAYMENT_METHOD_RULES,
        PaymentMethodRule(aliases=("paypal",), match_substring=True, requires_verified_capture=True),
    ])
    terms = OrderPaymentTerms(policy)
    item = {"product_id": 1, "quantity": 2}

    client_payload = terms.admit(
        CreateOrderPayload(items=[item], payment_method="Bank Transfer", payment_reference="FAKE"), False
    )
    assert client_payload.payment_reference is None
    assert terms.deducts_stock_on_placement(client_payload) is False
    assert terms.deducts_stock_on_placement(CreateOrderPayload(items=[item], payment_method="COD")) is True
    with pytest.raises(DomainValidationError):
        terms.admit(CreateOrderPayload(items=[item], payment_method="PayPal"), False)
    trusted = CreateOrderPayload(items=[item], payment_method="PayPal", payment_reference="CAP-1")
    assert terms.deducts_stock_on_placement(terms.admit(trusted, True)) is True

    product = SimpleNamespace(id=7, name="Mug", price=10.0, weight=0.5, volume=1.0)
    cart = price_cart([(StockLine(product, None, None), 3)])
    assert (cart.subtotal, cart.total_weight, cart.total_volume) == (30.0, 1.5, 3.0)
    assert cart.shipping_request(40.0).subtotal == 0.0

    user = SimpleNamespace(id=5, first_name="Ada", last_name="", email="ada@example.com")
    recipient = ShippingRecipient.resolve(
        CreateOrderPayload(items=[item], shipping_city="Milano", shipping_postal_code="20100"), user
    )
    assert (recipient.address, recipient.name, recipient.email) == ("Milano 20100", "Ada", "ada@example.com")

    builder = OrderBuilder(order_number=lambda: "ORD-TEST", clock=lambda: None, encrypt=lambda v: v)
    order = builder.order(
        CreateOrderPayload(items=[item]), user, cart,
        OrderAmounts(discount_amount=5.0, discount_code="SAVE5", shipping_fee=4.99), inventory_deducted=False,
    )
    assert (order.order_number, order.total_amount, order.shipping_address) == ("ORD-TEST", 29.99, "Default customer address")
    assert [i.total_price for i in builder.items(cart)] == [30.0]




















def _controller_sources():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent / "app" / "controllers"
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(root.glob("*.py"))}













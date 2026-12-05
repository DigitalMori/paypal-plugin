# ZenShop PayPal plugin

PayPal checkout (sandbox and production, single payment and Pay in 3) for [ZenShop](https://github.com/DigitalMori/ZenShop).

## How it plugs into ZenShop
ZenShop's core never names PayPal. The plugin uses these core hooks:
- `get_checkout_gateway()` (`CheckoutGatewayProvider`): the button of the storefront checkout.
- `templates/checkout_gateway.jinja2`: registers the client flow with `ZenShopCheckoutQueue`.
- `get_schema_patches()` (`PluginSchemaPatchesProvider`): columns added to `paypal_transactions`.
- `get_payment_method_rules()`, `get_api_router()`, `get_models()`, `get_extra_settings_schema()`, storefront scripts.

- `user_deletion_blockers()` (`UserDeletionGuard`) and `on_user_delete()`: a customer whose payment was captured without an order cannot be deleted; a deleted customer's sessions are removed.
- `get_wallet_processor()` (`PluginWalletProcessorProvider`): Google Pay through the PayPal JS SDK.

`PAYPAL_WEBHOOK_ID` (optional fallback Webhook ID) is read from the environment or `.env` by `env.py`.

## Webhook
Subscribe the endpoint `/api/v1/plugins/paypal/webhook` to `PAYMENT.CAPTURE.COMPLETED`, `CHECKOUT.ORDER.COMPLETED`,
`PAYMENT.CAPTURE.REFUNDED`, `PAYMENT.CAPTURE.REVERSED` and `CUSTOMER.DISPUTE.CREATED`. Events are only notifications:
the order or capture is read again from the PayPal API before an order is created or stopped. A refund or reversal
cancels an order not yet shipped; a dispute puts it back to `pending`.

## Environments and simulation
`paypal_environment` is `sandbox` or `production` (any other value disables PayPal). A store with
`ENVIRONMENT=production` never accepts sandbox payments. Simulated payments (PayPal not configured) need the core
flag `ALLOW_PAYMENT_SIMULATION=true` in a development/test environment; `DEBUG` alone does not enable them.

## Install
Install it from the ZenShop Workshop, or copy this repository to `app/plugins/paypal` of a ZenShop checkout.

## Release
`.github/workflows/release.yml` publishes a release when `version` in `plugin.py` has no `vX.Y.Z` tag yet: it creates
the tag and the GitHub release (no tests run in CI and no secrets are needed: run the tests locally first, see below). Bump `version` and push to `main` to release; then
import the tag from the ZenShop Workshop dashboard.

## Tests
The tests in `tests/` use ZenShop's fixtures: copy this repository to `app/plugins/paypal` of a ZenShop checkout (a copy, not a symlink: the core refuses plugin folders outside `app/plugins`), then run from the ZenShop folder `python -m pytest -p tests.conftest <path to this repository>/tests`.

## License

GNU Affero General Public License v3.0 (see [LICENSE](LICENSE)), the same as ZenShop.

## Refunds
Recording a return as refunded in ZenShop refunds the customer on the original PayPal payment (converted to the currency charged; one idempotency key per return, so a retry never refunds twice). "Already refunded by hand" only records it.

## Capture on shipment (optional)
Turn on **Capture the payment when the order ships** and the order is created with intent `AUTHORIZE`: PayPal only holds the money, **shipping the order captures it**, and cancelling it voids the authorization (the customer is never charged). Capturing happens in the core when the order moves to *shipped* or *completed*; if PayPal refuses it (an expired authorization, or a capture it keeps `PENDING`) the order is **not** shipped and staff see why.

- PayPal guarantees a held payment for 3 days and can still capture it for up to 29 days, if the buyer's funds are available.
- *Pay in 3* and wallet payments are always taken at once.
- While a payment is held, the session keeps the **authorization id** in its capture column; it becomes the capture id once the money is taken (refunds use it).
- The plugin cannot be disabled or uninstalled while held payments wait for their shipment.

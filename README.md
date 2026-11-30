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

## Tests
The tests in `tests/` use ZenShop's fixtures (`tests/conftest.py`): copy this repository to `app/plugins/paypal`, copy the files of `tests/` into ZenShop's `tests/` folder (they are all prefixed `test_paypal_`), then run `pytest tests/test_paypal_*.py`.

## License

GNU Affero General Public License v3.0 (see [LICENSE](LICENSE)), the same as ZenShop.

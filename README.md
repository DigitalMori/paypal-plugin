# ZenShop PayPal plugin

PayPal checkout (sandbox and production, single payment and Pay in 3) for [ZenShop](https://github.com/DigitalMori/ZenShop).

## How it plugs into ZenShop
ZenShop's core never names PayPal. The plugin uses these core hooks:
- `get_checkout_gateway()` (`CheckoutGatewayProvider`): the button of the storefront checkout.
- `templates/checkout_gateway.jinja2`: registers the client flow with `ZenShopCheckoutQueue`.
- `get_schema_patches()` (`PluginSchemaPatchesProvider`): columns added to `paypal_transactions`.
- `get_payment_method_rules()`, `get_api_router()`, `get_models()`, `get_extra_settings_schema()`, storefront scripts.

`PAYPAL_WEBHOOK_ID` (optional fallback Webhook ID) is read from the environment or `.env` by `env.py`.

## Install
Install it from the ZenShop Workshop, or copy this repository to `app/plugins/paypal` of a ZenShop checkout.

## Tests
The tests in `tests/` use ZenShop's fixtures (`tests/conftest.py`): copy this repository to `app/plugins/paypal`, copy the files of `tests/` into ZenShop's `tests/` folder (they are all prefixed `test_paypal_`), then run `pytest tests/test_paypal_*.py`.

## License

GNU Affero General Public License v3.0 (see [LICENSE](LICENSE)), the same as ZenShop.

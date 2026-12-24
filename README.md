# POS Revolut for Odoo 19

POS Revolut supports **Odoo 19 Community** and **Odoo 19 Enterprise on Odoo.sh**.
For Odoo.sh, use POS Revolut `19.0.1.18.29` or later with a **Database**
credential. [Odoo.sh setup](docs/installation.md#install-on-odoosh)

Connect Odoo Point of Sale to a Revolut terminal: send the amount, let the customer pay, and complete the sale after Odoo verifies payment. Credentials and authenticated Revolut calls stay on the server.

Supports retail and Restaurant registers, split payments, terminal-selected tips, full and partial refunds, interrupted-payment recovery, and refunds issued outside Odoo.

The Community test runtime uses **Odoo 19.0.20260908** and **PostgreSQL 16.14**.
See [Release validation](docs/validation.md) for Community and hosted test coverage.
Retail needs only standard `point_of_sale`. Use the matching
`pos_revolut_restaurant_integration` addon for Restaurant registers.

## Repository structure

- `pos_revolut/`: installable Odoo addon, including migrations and addon tests.
- `pos_revolut_restaurant_integration/` provides the optional Restaurant integration and its tests.
- `docs/`: installation, user, upgrade and architecture guides.
- `tests/`: tests for the development and release runners.
- `scripts/` and `docker/`: disposable test runners and their guarded runtime.

For a full clone, include the repository root in Odoo's `addons_path`. Docker Compose is a disposable test environment; see [Contributing](CONTRIBUTING.md) for commands.

## Documentation

| Task | Guide |
| --- | --- |
| Install, configure credentials and grant access | [Installation](docs/installation.md) |
| Take payments, refund, recover and print | [User guide](docs/user-guide.md) |
| Preserve financial history during an update | [Upgrading](docs/upgrading.md) |
| Review tested behavior and limitations | [Release validation](docs/validation.md) |
| Run tests and contribute | [Contributing](CONTRIBUTING.md) |
| Understand the lifecycle, code and vocabulary | [Architecture](docs/architecture.md) |
| Report a vulnerability privately | [Security](SECURITY.md) |

## Before using it

The server and terminal need internet access. The terminal must use **Pay at Counter**; Merchant credentials need terminal and payment-report access.

Use terminal-selected tips; Odoo-entered tips and Restaurant **Add tips after payment** are unsupported. Timed Takeout requires a pickup slot before payment. Retail currently uses the **Eat In** fulfilment mapping.

A timeout does not prove failure. Keep the original order and tender until reconciliation resolves uncertainty. Checkout requires verified payment details, the full balance, and native Odoo validation. See the [user guide](docs/user-guide.md) for recovery steps.

## Maintained by Davai

Built with Revolut and maintained by [Davai](https://davai.co), a Paris software studio. Need Odoo adapted to your point of sale or operations? See [ERP sur mesure et intégration Odoo](https://davai.co/fr/services/erp-sur-mesure).

## License

[LGPL-3](LICENSE), with the referenced [GPL-3 terms](COPYING).

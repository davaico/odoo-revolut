# Architecture

Odoo owns cart authorization, register access, credentials, financial requests and verification. The POS browser is untrusted. The terminal collects card payments and optional tips; Merchant secrets stay on the server.

## Credentials and hosting

An administrator-owned Merchant authority binds a credential to one company,
Revolut environment and unique reference. **Database** authorities store the key
in an administrator-only field and require no worker environment variable;
**Environment variable** authorities resolve the named variable on the server.
The configured source is exclusive. POS managers configure permitted references,
while POS browser data contains neither keys nor the authority inventory.

Company, environment, source, reference and database key are immutable after
creation. Rotation creates a new authority; existing attempts and refunds retain
their original authority. Missing or revoked historical credentials fail safely
instead of redirecting recovery to a new Merchant account. Database keys are
included in backups; field masking is not encryption.

Odoo.sh Production access is blocked whenever `ODOO_STAGE` is present with a
value other than `production`. Production access is also blocked on any
neutralized database. The same policy covers connection checks, financial
requests, reports and scheduled recovery. Sandbox configuration remains available
for test environments; changing current settings cannot redirect a historical
Production attempt into Sandbox.

The database neutralization hook clears Production database keys, revokes live
authorities, archives live payment methods and disables the reconciliation jobs.
It preserves financial history and uncertain attempts. Re-entering a key or
reactivating a job cannot bypass the runtime guard. Self-hosted deployments
without `ODOO_STAGE` continue to use their configured Revolut environment, subject
to the neutralization guard and normal permissions.

## Payment lifecycle

1. Save the draft, check required pickup scheduling, and derive prices, taxes and tender amounts on the server.
2. Authorize the cart and reserve the selected base allocation.
3. Persist dispatch ownership, create a Revolut order and send a terminal payment intent.
4. Verify the underlying successful payment and authenticated report: gross, base and tip, including explicit zero-tip evidence. Intent completion alone is insufficient.
5. Apply the verified tender and tip to the original order. Complete native POS checkout when fully paid and validation requirements are satisfied.

Persisted attempts, references, dispatch claims and immutable financial snapshots distinguish undispatched requests from lost responses. Uncertain outcomes retain reservations; mutating requests are not automatically replayed. Concurrent status readers share the recorded observation.

Recovery retains the original company, register, Merchant authority, currency, amount, order and tender. Current configuration cannot redirect historical reconciliation. Backend-user register grants authorize interactive actions; employee selection only supplies attribution.

Pickup time remains editable outside financial identity. On Odoo 18, the addon supplies preset and pickup scheduling controls; native Odoo owns checkout validation; correcting scheduling after capture preserves the original payment and its recovery actions.

## Refund lifecycle

Reserve original quantities and tender capacity before requesting a refund. Completed, pending and uncertain allocations count against limits; base and tip remain separate. Only verified success settles the native negative tender.

For a new refund, the server checks the saved draft under the reservation locks. If a POS extension provides `pos.order._de_check_money_integrity`, the server recomputes totals and calls that validator with `{"state": "paid"}` as the requesting user before creating the refund operation or contacting Revolut. A refusal or exception stops dispatch. Existing operations use their recorded status without a new check.

New returns without the validator keep both native line subtotals. If the validator disappears after reservation, checkout still verifies the saved lines against the frozen allocation. A replay may resend the original native gross, but cannot change the reserved amount or quantity. With the validator, returns of sales containing a negative adjustment expose the allocated gross on each refund line so the check can compare it to the payout. The tax-exclusive subtotal stays native for POS analysis. Session discounts exclude the separate adjustment by using the native gross for the percentage discount calculation.

This optional validator must be safe to run on a draft and to repeat at checkout. Its database changes roll back to a savepoint. It must not commit, schedule callbacks or perform external actions. The preflight does not mark the order paid or simulate a successful payment. Final checkout still runs its own checks and can fail if data changes or a rule depends on the completed payment. Reconcile any submitted refund before retrying.

External discovery records refunds against known payments but cannot infer returned goods. Managers complete or associate native returns, or record financial-only accounting corrections. These actions send no new refund.

## Source map

Paths below are relative to `pos_revolut`, the addon directory.

| Area | Files |
| --- | --- |
| Credentials and access | `models/merchant_credential.py`, `models/pos_config.py` |
| Cart and pricing | `models/cart_authorization.py`, `models/cart_pricing.py`, `models/financial_snapshot.py` |
| Configuration and dispatch | `models/pos_payment_method.py`, `models/revolut_payment_operation.py` |
| Payment observation and tips | `models/payment_observation.py`, `models/terminal_tip.py` |
| Refunds | `models/return_allocation.py`, `models/revolut_refund.py` |
| External refunds | `models/external_refund_discovery.py`, `models/external_refund_completion.py` |
| Native settlement | `models/pos_order.py` |
| POS interface | `static/src/app/payment_revolut.js`, `static/src/app/revolut_payment_state.js`, `static/src/app/restaurant_revolut.js` |
| Permissions and reconciliation | `security/`, `data/revolut_reconciliation_cron.xml` |
| Odoo and browser tests | `tests/`, `static/tests/` |

Root `tests/` covers test tooling; `scripts/` contains the runners. See [Contributing](../CONTRIBUTING.md) for commands.

## Vocabulary

| Term | Meaning |
| --- | --- |
| Authorized cart | Sale contents and permitted pricing approved by the server. |
| Base payment allocation | Cart balance assigned to one tender, excluding its terminal-selected tip. |
| Payment attempt | Recorded collection of one allocation through a specific terminal and Merchant account, retaining its identity through recovery. |
| Payment intent | Revolut terminal interaction; completion does not establish successful payment. |
| Uncertain outcome | Payment or refund awaiting a confirmed provider outcome; its allocation remains reserved. |
| Terminal-selected tip | Extra amount chosen by the customer on the terminal before payment. |
| Cashier-entered tip | Tip entered in Odoo before terminal payment. |
| External refund | Refund initiated outside the addon; recording its Odoo return or accounting correction is separate work. |
| Revolut payment receipt | Card-payment receipt issued by Revolut. |
| POS sales receipt | Odoo record of the sale and tenders, possibly including Revolut references. |
| Accounting invoice | Accounting document for an invoiced sale; payment alone does not create it. |
| Reprint | Another copy of an existing receipt, with no new financial transaction. |

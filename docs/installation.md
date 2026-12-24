# Install POS Revolut

For an existing database, use [Upgrading](upgrading.md). The Community test
runtime is Odoo `19.0.20260908` with PostgreSQL `16.14`. Fresh installation
and credential checks also passed on an Odoo.sh 19 Enterprise Development
build with mocked Merchant API requests.

## Choose the addons

- **Retail**. Install `pos_revolut`. Odoo installs standard Point of Sale as needed.
- **Restaurant**. Also deploy `pos_revolut_restaurant_integration` from the same
  Odoo version and source release, and install it with standard Restaurant.
- **Existing database with Restaurant installed**. Deploy both Revolut addon
  directories, even if the registers use retail mode. Follow [Upgrading](upgrading.md)
  and verify that POS Revolut Restaurant is installed at the matching version.

## Requirements

- An administered Odoo server with outbound HTTPS, standard Point of Sale and working journal, currency and accounting configuration.
- A Revolut Merchant account, secret, location ID and terminal belonging to that location.
- An online terminal in **Pay at Counter** mode.
- Access to terminal operations and Merchant `payments_report` creation, polling and download. **Check Connection** does not verify all these permissions.

The addon uses fixed Sandbox/Production Merchant hosts and API version `2026-08-17`. Their credentials and devices are separate; sandbox simulation does not prove production readiness.

## Install on Odoo.sh

Odoo 19 Enterprise on Odoo.sh uses the **Database** credential source,
available in POS Revolut `19.0.1.18.29` and later. This setup requires no
custom environment variable. If POS Revolut is already installed, follow
the [Odoo.sh upgrade steps](upgrading.md#database-credentials-on-odoosh--19011829).

1. Add the addon directories for your setup to the root of your Odoo.sh
   project repository and deploy to a test branch first.
2. Open **Apps** in the test database, update the Apps list if needed, and
   install **POS Revolut**. Confirm the installed version is at least
   `19.0.1.18.29`.
3. [Create a Database authority](#authorize-credentials) and
   [configure a Sandbox payment method](#configure-a-register). Use Sandbox
   for development, staging and neutralized copies. The addon blocks
   Production Revolut access in those environments.
4. Configure the operational database separately after promoting the addon
   code. Create its Merchant authority, payment method and register access
   there.

## Install on a self-hosted server

1. Place the reviewed `pos_revolut` directory on the server. Add its parent to `addons_path`, preserving existing entries. The module lives directly at the repository root; when using a full clone, add the repository directory to `addons_path`.
2. Back up the database and filestore, stop Odoo, then install using the service's configuration and environment. Replace the placeholders:

   ```bash
   odoo --config /path/to/odoo.conf --database DATABASE_NAME \
     --init pos_revolut --stop-after-init --no-http --workers=0
   ```

3. Restart Odoo and confirm **POS Revolut** is installed. Odoo installs standard
   Point of Sale as needed. For a retail shop, leave **Is a Bar/Restaurant**
   unchecked in the register's settings.

### Restaurant registers

Make both `pos_revolut` and the matching `pos_revolut_restaurant_integration`
directory available on `addons_path`. Use the same source release for both.
If the POS Revolut Store download contains only the base addon, obtain the
free companion from the corresponding source release. Install Odoo Restaurant
and the companion before using Revolut in Restaurant mode. For a new setup,
Odoo can auto-install the companion when both dependencies are present and
one is newly installed. You can also install it explicitly:

```bash
odoo --config /path/to/odoo.conf --database DATABASE_NAME \
  --init pos_revolut_restaurant_integration --stop-after-init --no-http --workers=0
```

In Apps, remove the default **Apps** filter to check the companion's state.
Confirm that it is installed, then enable Restaurant mode on the register
and reopen POS. For an existing POS Revolut database, follow the coordinated
procedure in [Upgrading](upgrading.md).

Invoice PDFs require a working Odoo-compatible server PDF renderer, installed separately.

## Authorize credentials

As system administrator, go to **Point of Sale → Orders → Revolut Merchant
Authorities**, create an authority, and select the company that owns the
Merchant account and its **Revolut Environment**. Choose a **Credential
Source** and a unique **Secret Reference** beginning with
`ODOO_REVOLUT_SECRET_`, followed by uppercase letters, digits or underscores.
For example, use `ODOO_REVOLUT_SECRET_REGISTER_1`.

- **Database** is the setup for Odoo.sh. Enter the key in the **Merchant API
  Key** field. The reference links the payment method to the stored key
  without a server environment variable. The saved form hides the key.
  Protect the database and its backups, which contain the key in plaintext.
- **Environment variable** is for deployments that can supply a persistent
  secret to every Odoo worker. Use the exact variable name as the reference
  and set its value using the deployment's secret store. Keep the value out
  of Git, `odoo.conf`, command arguments and logs. Store any environment file
  outside the repository with restricted ownership and mode `0600`.

Give POS managers the reference so they can link the payment method.
Odoo.sh shell exports only affect that shell and processes it starts.

## Configure a register

1. Under **Point of Sale → Configuration → Payment Methods**, create a bank method for the company. Set **Integration → Terminal** and **Integrate with → Revolut**.
2. Set **Revolut Environment**, **Location ID**, **Terminal ID** and **Revolut Secret Reference**. Copy the reference from the authority for the same company and Revolut environment. Use one terminal per method.
3. Set **Revolut Fulfilment**. Retail currently uses **Eat In**. Restaurant derives **Eat In/Take Away** from its table and Dine In/Takeout preset; delivery and unknown no-table presets are guarded.
4. Save and select **Check Connection** to discover the terminal and verify it is online. This sends no payment.
5. Add the method to the register; enable **Automatically validate terminal payments**.
6. Configure **Tip Product**, even with tips disabled. Its taxes and Product Price precision must represent currency minor units exactly; the standard untaxed product is supported. Configure the terminal's tip prompt as needed.
7. Disable Restaurant **Add tips after payment**. Remove Odoo-entered tips before collection; Revolut supports terminal-selected tips.
8. As system administrator, open the register under **Configuration → Point of Sale**. In **Revolut register access → Revolut backend users**, add each till user and supervisor, including managers/administrators who operate it.
9. Enable scheduled actions **Reconcile Revolut POS payments** and **Reconcile Revolut POS refunds**. Reopen POS to load assets.

Register grants start empty; employee PINs do not grant access. Removing a user blocks their next interactive request without cancelling existing payments or scheduled reconciliation.

For timed Takeout, configure the pickup calendar and select an available date/time before payment. Choose another day if no slots remain. See [Restaurant orders](user-guide.md#restaurant-orders) for recovery after capture.

## Verify and maintain

Check ordinary POS operation, terminal discovery, account/location/currency agreement, register permissions and payment-report access. Financial acceptance needs the account owner's approved amounts and a reconciliation plan. Mocked tests and connection checks cannot replace device checks.

Verify the native sale, provider payment, tip, receipt and refund as applicable; retain evidence privately. Follow the [user guide](user-guide.md) if results are uncertain.

To rotate an **Environment variable** key for the same Merchant account,
replace its value, restart every worker, check connectivity, then revoke the
old key with Revolut. To rotate a **Database** key or change credential
sources, create an authority with a new reference, update the payment method
and check connectivity. Keep historical authorities and their keys available
for pending payments and refunds. Reconcile Production operations in the
operational database.

import logging
import time
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from odoo import _, fields, models
from odoo.exceptions import UserError
from psycopg2 import errors
from markupsafe import Markup
from odoo.http import request

_logger = logging.getLogger(__name__)
SHOPIFY_CONNECTOR_CALLBACK_PATH = "/shopify_connector/oauth/callback"


class ShopifyInstance(models.Model):
    _name = 'shopify.instance'
    _description = 'Shopify Instance'
    _inherit = ['mail.thread']

    name = fields.Char(required=True, tracking=True)
    state = fields.Selection([
        ('off', 'Stopped'),
        ('on', 'Running'),
    ], default='off', tracking=True)

    shop_domain = fields.Char(string="Shop Domain", help="e.g. your-store.myshopify.com")
    api_base_url = fields.Char(string="API Base URL", help="Optional full API base URL")
    api_version = fields.Char(string="API Version", default="")
    access_token = fields.Text(string="Access Token", groups="base.group_system")
    shopify_connected = fields.Boolean(compute="_compute_shopify_connected")
    shopify_connection_state = fields.Selection(
        [
            ("disconnected", "Disconnected"),
            ("connected", "Connected"),
        ],
        compute="_compute_shopify_connection_state",
        readonly=True,
    )
    oauth_state_nonce = fields.Char(string="OAuth State Nonce", groups="base.group_system")
    oauth_client_id = fields.Char(string="OAuth Client ID", groups="base.group_system")
    oauth_client_secret = fields.Char(string="OAuth Client Secret", groups="base.group_system")
    oauth_scopes = fields.Char(
        string="OAuth Scopes",
        groups="base.group_system",
        help="Comma-separated scopes, for example: read_orders,write_orders,read_products.",
    )
    oauth_callback_url = fields.Char(
        string="OAuth Callback URL",
        compute="_compute_oauth_callback_url",
        readonly=True,
        groups="base.group_system",
        help="This is the Odoo callback URL Shopify redirects to after the OAuth consent screen.",
    )
    location_id = fields.Char(string="Location ID")
    default_salesperson_id = fields.Many2one(
        'res.users',
        string='Default Salesperson',
        help="Salesperson assigned to Shopify sales orders created by the sync. "
             "If not set, Odoo will default to the user executing the sync (cron user).",
        domain=[('share', '=', False)],
    )

    sync_orders = fields.Boolean('Sync Orders', default=True)
    sync_odoo_products = fields.Boolean('Sync Products From Odoo', default=True)
    sync_stock = fields.Boolean('Sync Stock', default=True)

    page_orders_num = fields.Integer(string="Orders Per Page", default=100)

    last_odoo_sync_date = fields.Datetime(
        string='Last Odoo Sync Time',
        help="The last time products were synced from Odoo to Shopify.",
        default=fields.Datetime.now,
    )
    last_shopify_order_sync_date = fields.Datetime(
        string='Last Shopify Order Sync',
        help="The last time orders were pulled from Shopify.",
        default=fields.Datetime.now,
    )

    product_ids = fields.One2many('product.template', 'shopify_instance_id', 'Products')
    order_ids = fields.One2many('sale.order', 'shopify_instance_id', 'Sale Orders')
    partner_ids = fields.One2many('res.partner', 'shopify_instance_id', 'Customers')
    webhook_ids = fields.One2many('shopify.instance.webhook', 'shopify_instance_id', 'Webhooks')

    def action_start(self):
        for rec in self:
            rec.state = 'on'

    def action_stop(self):
        for rec in self:
            rec.state = 'off'

    def _shopify_sanitize_shop_domain(self, shop_domain):
        shop_domain = (shop_domain or "").strip()
        shop_domain = shop_domain.replace("https://", "").replace("http://", "")
        return shop_domain.strip("/").lower()

    def _shopify_get_oauth_credentials(self):
        self.ensure_one()
        client_id = (self.oauth_client_id or "").strip()
        client_secret = (self.oauth_client_secret or "").strip()
        scopes = (self.oauth_scopes or "").strip()
        return client_id, client_secret, scopes

    def _shopify_get_oauth_redirect_uri(self):
        base_url = (self.env["ir.config_parameter"].sudo().get_param("web.base.url") or "").strip().rstrip("/")
        if not base_url:
            return False
        return f"{base_url}{SHOPIFY_CONNECTOR_CALLBACK_PATH}"

    def _compute_oauth_callback_url(self):
        for instance in self:
            instance.oauth_callback_url = instance._shopify_get_oauth_redirect_uri() or False

    def _compute_shopify_connected(self):
        for instance in self:
            instance.shopify_connected = bool(instance.access_token)

    def _compute_shopify_connection_state(self):
        for instance in self:
            instance.shopify_connection_state = "connected" if instance.access_token else "disconnected"

    def action_shopify_connect(self):
        self.ensure_one()
        client_id, _client_secret, scopes = self._shopify_get_oauth_credentials()
        redirect_uri = self._shopify_get_oauth_redirect_uri()
        shop_domain = self._shopify_sanitize_shop_domain(self.shop_domain)

        if not shop_domain:
            raise UserError(_("Please set the Shop Domain first."))
        if not client_id or not scopes:
            raise UserError(_(
                "Missing Shopify OAuth config. Set shopify_connector.client_id and shopify_connector.scopes in System Parameters."
            ))
        if not redirect_uri:
            raise UserError(_("Could not build the OAuth redirect URL because web.base.url is not configured."))

        nonce = secrets.token_urlsafe(24)
        self.write({'oauth_state_nonce': nonce})

        state = f"{self.id}:{nonce}"
        query = urlencode({
            "client_id": client_id,
            "scope": scopes,
            "redirect_uri": redirect_uri,
            "state": state,
        })
        authorize_url = f"https://{shop_domain}/admin/oauth/authorize?{query}"
        return {
            "type": "ir.actions.act_url",
            "url": authorize_url,
            "target": "self",
        }

    def _notify(self, message, is_error=False):
        try:
            self.message_post(body=Markup(message))
        except Exception as e:
            _logger.error("Shopify notify failed: %s", e)

    def cron_sync_orders(self):
        for instance in self.search([('state', '=', 'on'), ('sync_orders', '=', True)]):
            retries = 3
            for attempt in range(1, retries + 1):
                try:
                    instance.action_getorders()
                    break
                except errors.SerializationFailure:
                    if attempt == retries:
                        raise
                    time.sleep(0.5 * attempt)

    def cron_sync_odoo_products(self):
        for instance in self.search([('state', '=', 'on'), ('sync_odoo_products', '=', True)]):
            retries = 3
            for attempt in range(1, retries + 1):
                try:
                    instance.action_sync_odoo_products()
                    break
                except errors.SerializationFailure:
                    if attempt == retries:
                        raise
                    time.sleep(0.5 * attempt)

    def action_sync_odoo_products(self):
        for instance in self:
            if not instance.sudo().access_token:
                instance.message_post(body=_('Shopify Sync Failed: Access token is missing.'))
                continue

            buffer_seconds = 300
            sync_time = datetime.now() - timedelta(seconds=buffer_seconds)
            last_sync = instance.last_odoo_sync_date or (sync_time - timedelta(days=365))

            products_to_sync = self.env['product.template'].search([
                ('shopify_instance_id', '=', instance.id),
                ('write_date', '>', last_sync),
            ])

            if not products_to_sync:
                instance.last_odoo_sync_date = sync_time
                continue

            def _sku_of_template(prod):
                if prod.default_code:
                    return prod.default_code
                variant = prod.product_variant_ids[:1]
                if variant and variant.default_code:
                    return variant.default_code
                return ""

            success = []
            failed = []
            skipped = []
            for product in products_to_sync:
                try:
                    status, report = product._sync_product_to_shopify()
                    changed_skus = []
                    if report:
                        for sku, name, _vid in report.get("changed") or []:
                            changed_skus.append(sku or name)
                    entry = ( _sku_of_template(product), product.display_name, changed_skus )
                    if status == 'success':
                        success.append(entry)
                    elif status == 'skipped':
                        skipped.append((entry[0], entry[1]))
                    else:
                        failed.append((entry[0], entry[1]))
                except Exception as e:
                    failed.append(( _sku_of_template(product), product.display_name ))
                    _logger.error("Failed to sync product '%s' (ID %s) to Shopify: %s", product.name, product.id, e)

            instance.last_odoo_sync_date = sync_time
            summary = f"Odoo -> Shopify product sync finished for {instance.name}. "                       f"Success: {len(success)}. Failed: {len(failed)}. Skipped: {len(skipped)}."

            def _format(title, items, limit=15):
                if not items:
                    return ""
                lines = [f"{title}:"]
                for item in items[:limit]:
                    sku, name = item[0], item[1]
                    changed_skus = item[2] if len(item) > 2 else []
                    if changed_skus:
                        name = f"{name} [{', '.join(changed_skus)}]"
                    lines.append(f"- {sku} | {name}" if sku else f"- {name}")
                if len(items) > limit:
                    lines.append(f"- ... and {len(items) - limit} more")
                return "\n".join(lines)

            parts = [summary]
            for section in (_format("Synced", success), _format("Failed", failed), _format("Skipped", skipped)):
                if section:
                    parts.append(section)
            html = '<br/><br/>'.join([p.replace('\n', '<br/>') for p in parts])
            body = Markup(html)
            if success or failed:
                instance.message_post(body=body)

    def _get_shopify_orders_since(self, since_dt):
        def _to_shopify_rfc3339(dt):
            if not dt:
                return False
            if isinstance(dt, str):
                dt = fields.Datetime.to_datetime(dt)
            if not isinstance(dt, datetime):
                return False
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        params = {
            "status": "any",
            "limit": min(self.page_orders_num or 100, 250),
        }
        if since_dt:
            params["updated_at_min"] = _to_shopify_rfc3339(since_dt) or fields.Datetime.to_string(since_dt)
        return self._shopify_fetch_orders(params=params)

    def action_getorders(self):
        for instance in self:
            if not instance.sudo().access_token:
                instance.message_post(body=_('Shopify Sync Failed: Access token is missing.'))
                continue

            buffer_minutes = 10
            last_sync = instance.last_shopify_order_sync_date or (datetime.now() - timedelta(days=7))
            sync_from = last_sync - timedelta(minutes=buffer_minutes)

            orders_payload = instance._get_shopify_orders_since(sync_from)
            orders = orders_payload.get('orders', [])

            created = 0
            updated = 0
            skipped = 0
            partial = 0

            for order in orders:
                shopify_order_id = order.get('id')
                if not shopify_order_id:
                    continue

                existing = self.env['sale.order'].search([
                    ('shopify_order_id', '=', str(shopify_order_id)),
                    ('shopify_instance_id', '=', instance.id),
                ], limit=1)
                if existing:
                    vals = {
                        'shopify_payment_status': order.get('financial_status') or '',
                        'shopify_fulfillment_status': order.get('fulfillment_status') or '',
                    }
                    if any(existing[f] != vals[f] for f in vals):
                        existing.with_context(tracking_disable=True).write(vals)
                        updated += 1
                    if existing.state in ('draft', 'sent'):
                        if instance._shopify_update_existing_order(existing, order):
                            updated += 1
                    else:
                        instance._shopify_log_locked_order(existing, order)
                    try:
                        instance._shopify_get_or_create_partner(order, update_only=True)
                    except Exception:
                        pass
                    continue

                line_items = order.get('line_items', []) or []
                missing_skus = []
                order_lines = []

                for item in line_items:
                    sku = (item.get('sku') or '').strip()
                    if not sku:
                        missing_skus.append('[missing SKU]')
                        continue

                    product = self.env['product.product'].search([
                        ('default_code', '=', sku),
                    ], limit=1)
                    if not product:
                        missing_skus.append(sku)
                        continue

                    order_lines.append((0, 0, instance._shopify_prepare_order_line_values(order, item, product)))

                if not order_lines:
                    skipped += 1
                    instance._notify(
                        f"<b>Shopify order not imported</b> (ID: {shopify_order_id}). "
                        f"None of its products could be found in Odoo. Missing SKUs: {', '.join(missing_skus) or 'n/a'}",
                        is_error=True,
                    )
                    continue
                if missing_skus:
                    partial += 1

                partner, invoice_partner, shipping_partner = instance._shopify_get_or_create_partner(order)
                if not partner:
                    skipped += 1
                    instance._notify(
                        f"<b>Shopify order skipped</b> (ID: {shopify_order_id}). Customer could not be resolved.",
                        is_error=True,
                    )
                    continue

                date_order = instance._shopify_parse_datetime(order.get('processed_at') or order.get('created_at')) or fields.Datetime.now()

                order_vals = {
                    'partner_id': partner.id,
                    'partner_invoice_id': invoice_partner.id if invoice_partner else partner.id,
                    'partner_shipping_id': shipping_partner.id if shipping_partner else partner.id,
                    'client_order_ref': order.get('name') or str(shopify_order_id),
                    'origin': order.get('name') or str(shopify_order_id),
                    'date_order': date_order,
                    'order_line': order_lines,
                    'shopify_order_id': str(shopify_order_id),
                    'shopify_payment_status': order.get('financial_status') or '',
                    'shopify_fulfillment_status': order.get('fulfillment_status') or '',
                    'shopify_instance_id': instance.id,
                }
                if instance.default_salesperson_id:
                    order_vals['user_id'] = instance.default_salesperson_id.id

                created_order = self.env['sale.order'].create(order_vals)
                instance._shopify_apply_delivery(created_order, order)
                instance._shopify_post_discount_notice(created_order, order)
                if missing_skus:
                    created_order.message_post(
                        body=Markup(
                            "<b>Shopify import notice:</b> Some line items were skipped due to missing SKUs in Odoo: "
                            + ", ".join(missing_skus)
                        )
                    )

                cancelled_at = order.get('cancelled_at')
                # Keep imported Shopify orders as quotations so salespeople can
                # review/edit the warehouse before confirming the sales order.
                if cancelled_at:
                    try:
                        created_order._action_cancel()
                    except Exception:
                        pass
                created += 1

            instance.last_shopify_order_sync_date = fields.Datetime.now()
            if created or updated or partial:
                instance.message_post(
                    body=(
                        f"Shopify order sync finished for {instance.name}. "
                        f"Created: {created}. Updated: {updated}. Partial: {partial}. Skipped: {skipped}."
                    )
                )

    def _shopify_money(self, value):
        if isinstance(value, dict):
            if 'amount' in value:
                value = value.get('amount')
            elif value.get('shop_money'):
                value = (value.get('shop_money') or {}).get('amount')
            elif value.get('presentment_money'):
                value = (value.get('presentment_money') or {}).get('amount')
        try:
            return float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _shopify_money_set_amount(self, money_set):
        if not money_set:
            return 0.0
        return self._shopify_money((money_set.get('shop_money') or {}).get('amount'))

    def _shopify_discount_allocation_amount(self, allocations):
        total = 0.0
        for allocation in allocations or []:
            total += self._shopify_money_set_amount(allocation.get('amount_set')) or self._shopify_money(allocation.get('amount'))
        return total

    def _shopify_line_discount_percent(self, item, price, quantity):
        gross = price * quantity
        if not gross:
            return 0.0
        discount_amount = self._shopify_discount_allocation_amount(item.get('discount_allocations'))
        if not discount_amount:
            discount_amount = self._shopify_money(item.get('total_discount'))
        discount = (discount_amount / gross) * 100.0
        return max(0.0, min(discount, 100.0))

    def _shopify_tax_ids_from_lines(self, tax_lines, taxes_included):
        if tax_lines is None:
            return False

        AccountTax = self.env['account.tax']
        company = self.env.company
        tax_ids = []
        for tax_line in tax_lines or []:
            rate = self._shopify_money(tax_line.get('rate'))
            amount = rate * 100.0 if abs(rate) <= 1 else rate
            if not amount:
                continue

            name = (tax_line.get('title') or _('Shopify Tax %.2f%%') % amount).strip()
            domain = [
                ('type_tax_use', '=', 'sale'),
                ('amount_type', '=', 'percent'),
                ('amount', '=', amount),
                ('price_include_override', '=', 'tax_included' if taxes_included else 'tax_excluded'),
                ('company_id', 'in', [False, company.id]),
            ]
            if name:
                domain.append(('name', '=', name))
            tax = AccountTax.search(domain, limit=1)
            if not tax:
                create_vals = {
                    'name': name,
                    'amount': amount,
                    'price_include_override': 'tax_included' if taxes_included else 'tax_excluded',
                    'amount_type': 'percent',
                    'type_tax_use': 'sale',
                    'company_id': company.id,
                }
                if company.account_fiscal_country_id:
                    create_vals['country_id'] = company.account_fiscal_country_id.id
                tax = AccountTax.create(create_vals)
            tax_ids.append(tax.id)
        return tax_ids

    def _shopify_prepare_order_line_values(self, order, item, product):
        quantity = self._shopify_money(item.get('current_quantity') if item.get('current_quantity') is not None else item.get('quantity'))
        price = self._shopify_money(item.get('price'))
        vals = {
            'product_id': product.id,
            'product_uom_qty': quantity,
            'price_unit': price,
            'discount': self._shopify_line_discount_percent(item, price, quantity),
            'name': item.get('name') or item.get('title') or product.display_name,
            'shopify_line_item_id': str(item.get('id') or ''),
        }
        tax_ids = self._shopify_tax_ids_from_lines(item.get('tax_lines'), order.get('taxes_included'))
        if tax_ids is not False:
            vals['tax_ids'] = [(6, 0, tax_ids)]
        return vals

    def _shopify_shipping_line_price(self, shipping_line):
        if shipping_line.get('discounted_price') not in (None, ''):
            return self._shopify_money(shipping_line.get('discounted_price'))
        price = self._shopify_money(shipping_line.get('price'))
        discount = self._shopify_discount_allocation_amount(shipping_line.get('discount_allocations'))
        return max(price - discount, 0.0)

    def _shopify_shipping_lines(self, order):
        lines = [
            line for line in order.get('shipping_lines', []) or []
            if not line.get('is_removed')
        ]
        if lines:
            return lines

        total_shipping = self._shopify_money_set_amount(order.get('total_shipping_price_set'))
        if total_shipping:
            return [{
                'title': _('Shopify Shipping'),
                'code': 'SHOPIFY_SHIPPING',
                'price': total_shipping,
                'discounted_price': total_shipping,
                'tax_lines': [],
            }]
        return []

    def _shopify_delivery_type_from_line(self, shipping_line):
        text = ' '.join([
            str(shipping_line.get('title') or ''),
            str(shipping_line.get('code') or ''),
            str(shipping_line.get('source') or ''),
            str(shipping_line.get('carrier_identifier') or ''),
        ]).lower()
        preferred = 'fixed'
        if 'pay_on_delivery' in text or 'pay on delivery' in text:
            preferred = 'fixed'
        elif 'little' in text or 'little_cab' in text:
            preferred = 'little_cab'
        elif 'uber' in text:
            preferred = 'uber_direct'
        elif 'fargo' in text or 'jani_weight' in text:
            preferred = 'jani_weight'

        selections = self.env['delivery.carrier'].fields_get(['delivery_type'])['delivery_type']['selection']
        available = {key for key, _label in selections}
        return preferred if preferred in available else 'fixed'

    def _shopify_shipping_title(self, shipping_line):
        return (
            shipping_line.get('title')
            or shipping_line.get('code')
            or shipping_line.get('source')
            or _('Shopify Shipping')
        )

    def _shopify_find_or_create_delivery_carrier(self, shipping_line):
        Carrier = self.env['delivery.carrier']
        ProductTemplate = self.env['product.template']
        ProductProduct = self.env['product.product']

        name = self._shopify_shipping_title(shipping_line)
        delivery_type = self._shopify_delivery_type_from_line(shipping_line)
        carrier = Carrier.search([('name', '=', name), ('delivery_type', '=', delivery_type)], limit=1)
        if not carrier and delivery_type != 'fixed':
            carrier = Carrier.search([('delivery_type', '=', delivery_type)], limit=1)
        if carrier:
            return carrier

        template = ProductTemplate.create({
            'name': name,
            'type': 'service',
            'invoice_policy': 'order',
            'sale_ok': True,
            'purchase_ok': False,
        })
        product = ProductProduct.search([('product_tmpl_id', '=', template.id)], limit=1)
        return Carrier.create({
            'name': name,
            'delivery_type': delivery_type,
            'product_id': product.id,
        })

    def _shopify_apply_delivery(self, sale_order, shopify_order):
        shipping_lines = self._shopify_shipping_lines(shopify_order)
        if not shipping_lines:
            return False

        total_shipping = sum(self._shopify_shipping_line_price(line) for line in shipping_lines)
        carrier = self._shopify_find_or_create_delivery_carrier(shipping_lines[0])
        names = [self._shopify_shipping_title(line) for line in shipping_lines]
        delivery_name = ' + '.join(names)
        tax_lines = []
        tax_lines_present = False
        for line in shipping_lines:
            if 'tax_lines' in line:
                tax_lines_present = True
                tax_lines += line.get('tax_lines') or []
        expected_tax_ids = False
        if tax_lines_present:
            expected_tax_ids = self._shopify_tax_ids_from_lines(tax_lines, shopify_order.get('taxes_included')) or []

        delivery_lines = sale_order.order_line.filtered('is_delivery')
        current_line = delivery_lines[-1:]
        if (
            len(delivery_lines) == 1
            and sale_order.carrier_id == carrier
            and current_line.name == delivery_name
            and abs((current_line.price_unit or 0.0) - total_shipping) <= 0.00001
            and (expected_tax_ids is False or set(current_line.tax_id.ids) == set(expected_tax_ids))
            and not sale_order.recompute_delivery_price
        ):
            return False

        sale_order.set_delivery_line(carrier, total_shipping)

        delivery_line = sale_order.order_line.filtered('is_delivery')[-1:]
        if delivery_line:
            vals = {
                'name': delivery_name,
                'price_unit': total_shipping,
            }
            if tax_lines_present:
                vals['tax_ids'] = [(6, 0, expected_tax_ids)]
            delivery_line.write(vals)

        sale_order.write({
            'recompute_delivery_price': False,
            'delivery_message': delivery_name,
        })
        return True

    def _shopify_update_existing_order(self, sale_order, shopify_order):
        changed = False
        missing_skus = []
        used_line_ids = set()

        for item in shopify_order.get('line_items', []) or []:
            sku = (item.get('sku') or '').strip()
            if not sku:
                missing_skus.append('[missing SKU]')
                continue
            product = self.env['product.product'].search([('default_code', '=', sku)], limit=1)
            if not product:
                missing_skus.append(sku)
                continue

            vals = self._shopify_prepare_order_line_values(shopify_order, item, product)
            candidate = sale_order.order_line.filtered(
                lambda line: not line.display_type
                and not line.is_delivery
                and line.product_id == product
                and line.id not in used_line_ids
            )[:1]
            if candidate:
                used_line_ids.add(candidate.id)
                write_vals = {}
                for key in ('name', 'product_uom_qty', 'price_unit', 'discount', 'shopify_line_item_id'):
                    new_val = vals.get(key)
                    old_val = candidate[key]
                    if isinstance(new_val, float):
                        if abs((old_val or 0.0) - new_val) > 0.00001:
                            write_vals[key] = new_val
                    elif new_val and old_val != new_val:
                        write_vals[key] = new_val
                if 'tax_ids' in vals:
                    new_tax_ids = vals['tax_ids'][0][2]
                    if set(candidate.tax_ids.ids) != set(new_tax_ids):
                        write_vals['tax_ids'] = vals['tax_ids']
                if write_vals:
                    candidate.write(write_vals)
                    changed = True
            else:
                sale_order.write({'order_line': [(0, 0, vals)]})
                changed = True

        if self._shopify_apply_delivery(sale_order, shopify_order):
            changed = True
        if self._shopify_post_discount_notice(sale_order, shopify_order):
            changed = True
        if missing_skus:
            sale_order.message_post(
                body=Markup(
                    "<b>Shopify import notice:</b> Some line items were skipped during order repair due to missing SKUs in Odoo: "
                    + ", ".join(missing_skus)
                )
            )
        return changed

    def _shopify_discount_summary(self, shopify_order):
        codes = []
        for code in shopify_order.get('discount_codes', []) or []:
            label = code.get('code') or code.get('title')
            amount = self._shopify_money(code.get('amount'))
            if label:
                codes.append('%s (%s)' % (label, amount))
        for application in shopify_order.get('discount_applications', []) or []:
            code = application.get('code') or application.get('title')
            if code and not any(entry.startswith(str(code)) for entry in codes):
                codes.append(str(code))
        return ', '.join(codes)

    def _shopify_post_discount_notice(self, sale_order, shopify_order):
        summary = self._shopify_discount_summary(shopify_order)
        if not summary:
            return False
        body = Markup("<b>Shopify discounts applied:</b> %s" % summary)
        if sale_order.message_ids.filtered(lambda message: message.body == str(body)):
            return False
        sale_order.message_post(body=body)
        return True

    def _shopify_log_locked_order(self, sale_order, shopify_order):
        shipping_total = sum(self._shopify_shipping_line_price(line) for line in self._shopify_shipping_lines(shopify_order))
        discount_total = self._shopify_money(shopify_order.get('current_total_discounts') or shopify_order.get('total_discounts'))
        if not shipping_total and not discount_total:
            return False
        body = Markup(
            "<b>Shopify import notice:</b> This order is no longer a quotation, so the sync updated statuses only. "
            "Shipping/discount repair was skipped to avoid changing a confirmed or invoiced order."
        )
        if sale_order.message_ids.filtered(lambda message: message.body == str(body)):
            return False
        sale_order.message_post(body=body)
        return True

    def _shopify_parse_datetime(self, value):
        if not value:
            return False
        if isinstance(value, datetime):
            dt = value
        else:
            try:
                dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            except Exception:
                return False
        if dt.tzinfo:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt

    def _shopify_get_order_contact(self, order):
        customer = order.get('customer') or {}
        shipping = order.get('shipping_address') or {}
        billing = order.get('billing_address') or {}

        email = (
            (order.get('email') or '')
            or (order.get('contact_email') or '')
            or (customer.get('email') or '')
        ).strip()

        phone = (
            (order.get('phone') or '')
            or (customer.get('phone') or '')
            or (shipping.get('phone') or '')
            or (billing.get('phone') or '')
        ).strip()

        first_name = (
            (customer.get('first_name') or '')
            or (shipping.get('first_name') or '')
            or (billing.get('first_name') or '')
        ).strip()
        last_name = (
            (customer.get('last_name') or '')
            or (shipping.get('last_name') or '')
            or (billing.get('last_name') or '')
        ).strip()
        full_name = (f"{first_name} {last_name}").strip()
        if not full_name:
            full_name = (shipping.get('name') or billing.get('name') or 'Shopify Customer').strip()

        customer_id = customer.get('id')
        customer_id_str = str(customer_id) if customer_id else ""

        return {
            "name": full_name or "Shopify Customer",
            "email": email or "",
            "phone": phone or "",
            "shopify_customer_id": customer_id_str,
            "shipping": shipping or {},
            "billing": billing or {},
        }

    def _shopify_country_state(self, country_code, state_code):
        Country = self.env['res.country']
        State = self.env['res.country.state']

        country = False
        if country_code:
            country = Country.search([('code', '=', country_code)], limit=1)

        state = False
        if country and state_code:
            state = State.search([('country_id', '=', country.id), ('code', '=', state_code)], limit=1)

        return country, state

    def _shopify_upsert_child_address(self, parent, addr, addr_type):
        if not parent or not addr:
            return False

        country_code = (addr.get('country_code') or addr.get('countryCode') or addr.get('country') or '').strip()
        province_code = (addr.get('province_code') or addr.get('provinceCode') or addr.get('province') or '').strip()
        country, state = self._shopify_country_state(country_code, province_code)

        vals = {
            'type': addr_type,
            'parent_id': parent.id,
            'name': (addr.get('name') or '').strip() or parent.name,
            'street': (addr.get('address1') or addr.get('street') or '').strip() or False,
            'street2': (addr.get('address2') or '').strip() or False,
            'city': (addr.get('city') or '').strip() or False,
            'zip': (addr.get('zip') or addr.get('postal_code') or addr.get('postalCode') or '').strip() or False,
            'phone': (addr.get('phone') or '').strip() or False,
            'state_id': state.id if state else False,
            'country_id': country.id if country else False,
        }

        existing = self.env['res.partner'].search([
            ('parent_id', '=', parent.id),
            ('type', '=', addr_type),
            ('street', '=', vals['street'] or False),
            ('zip', '=', vals['zip'] or False),
            ('city', '=', vals['city'] or False),
        ], limit=1)
        if existing:
            update_vals = {}
            for key in ('name', 'street2', 'phone', 'state_id', 'country_id'):
                new_val = vals.get(key)
                if key in ('state_id', 'country_id'):
                    old_val = existing[key].id if existing[key] else False
                    if (new_val or False) != (old_val or False):
                        update_vals[key] = new_val or False
                else:
                    old_val = existing[key]
                    if new_val and (not old_val or old_val != new_val):
                        update_vals[key] = new_val
            if update_vals:
                existing.with_context(tracking_disable=True).write(update_vals)
            return existing

        return self.env['res.partner'].create(vals)

    def _shopify_get_or_create_partner(self, order, update_only=False):
        Partner = self.env['res.partner']
        data = self._shopify_get_order_contact(order)
        email = (data.get('email') or '').strip()
        phone = (data.get('phone') or '').strip()
        name = (data.get('name') or 'Shopify Customer').strip()
        customer_id_str = (data.get('shopify_customer_id') or '').strip()

        partner = False
        if customer_id_str:
            partner = Partner.search([
                ('shopify_instance_id', '=', self.id),
                ('shopify_customer_id', '=', customer_id_str),
                ('parent_id', '=', False),
            ], limit=1)

        if not partner and email:
            partner = Partner.search([
                ('shopify_instance_id', '=', self.id),
                ('email', '=', email),
                ('parent_id', '=', False),
            ], limit=1)
        if not partner and phone:
            partner = Partner.search([
                '&',
                ('shopify_instance_id', '=', self.id),
                '|', ('phone', '=', phone), ('mobile', '=', phone),
            ], limit=1)

        # Fallback for legacy data where partners were created without the instance id.
        if not partner and email:
            partner = Partner.search([('email', '=', email), ('parent_id', '=', False)], limit=1)
        if not partner and phone:
            partner = Partner.search(['|', ('phone', '=', phone), ('mobile', '=', phone)], limit=1)

        if not partner:
            if update_only:
                return False, False, False
            partner = Partner.create({
                'name': name or 'Shopify Customer',
                'email': email or False,
                'phone': phone or False,
                'shopify_instance_id': self.id,
                'shopify_customer_id': customer_id_str or False,
            })
        else:
            # Backfill instance/customer id so future syncs are stable.
            vals = {}
            if name and (not partner.name or partner.name != name):
                vals['name'] = name
            if email and (not partner.email or partner.email != email):
                vals['email'] = email
            if phone and (not partner.mobile and not partner.phone):
                vals['mobile'] = phone
            if not partner.shopify_instance_id:
                vals['shopify_instance_id'] = self.id
            if customer_id_str and not partner.shopify_customer_id:
                vals['shopify_customer_id'] = customer_id_str
            if vals:
                partner.write(vals)

        invoice_partner = self._shopify_upsert_child_address(partner, data.get('billing') or {}, 'invoice')
        shipping_partner = self._shopify_upsert_child_address(partner, data.get('shipping') or {}, 'delivery')

        return partner, invoice_partner, shipping_partner

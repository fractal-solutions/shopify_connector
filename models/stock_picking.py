import logging
from collections import defaultdict

import requests
from markupsafe import Markup

from odoo import fields, models

_logger = logging.getLogger(__name__)


class StockPicking(models.Model):
    _inherit = "stock.picking"

    shopify_fulfillment_id = fields.Char('Shopify Fulfillment ID', copy=False, readonly=True)
    shopify_fulfillment_status = fields.Char('Shopify Fulfillment Status', copy=False, readonly=True)

    def button_validate(self):
        result = super().button_validate()
        self._shopify_send_fulfillment_webhook('delivery_done')
        return result

    def action_cancel(self):
        result = super().action_cancel()
        self.filtered(lambda picking: picking.state == 'cancel')._shopify_send_fulfillment_webhook('delivery_cancelled')
        return result

    def write(self, vals):
        result = super().write(vals)
        if self.env.context.get('shopify_skip_fulfillment_webhook'):
            return result

        trigger_fields = {
            'carrier_tracking_ref',
            'tracking_url',
            'delivery_status',
            'uber_delivery_workflow_state',
            'little_delivery_workflow_state',
        }
        if trigger_fields.intersection(vals):
            self._shopify_send_fulfillment_webhook('tracking_updated')
        return result

    def _shopify_send_fulfillment_webhook(self, event):
        if self.env.context.get('no_send_status_update') or self.env.context.get('shopify_skip_fulfillment_webhook'):
            return

        for picking in self:
            instance = picking._shopify_fulfillment_instance()
            if not picking._shopify_should_send_fulfillment_webhook(instance, event):
                continue

            # Send webhook to all configured webhooks for this event
            webhooks = self.env['shopify.instance.webhook'].search([
                ('shopify_instance_id', '=', instance.id),
                ('enabled', '=', True),
                ('event_type', 'in', [event, 'all']),
            ])

            if not webhooks:
                continue

            for webhook in webhooks:
                picking._shopify_send_webhook_request(webhook, event)

    def _shopify_send_webhook_request(self, webhook, event):
        """Send a webhook request to a specific webhook configuration."""
        self.ensure_one()
        payload = self._shopify_fulfillment_webhook_payload(event)
        headers = {
            'Content-Type': 'application/json',
            'X-Odoo-Shopify-Event': event,
        }

        if webhook.secret:
            headers['X-Odoo-Shopify-Webhook-Secret'] = webhook.secret

        try:
            response = requests.post(
                webhook.url,
                json=payload,
                headers=headers,
                timeout=webhook.timeout,
            )
            response.raise_for_status()
            webhook.log_delivery(event, success=True)
            self.message_post(body=Markup(
                f"<b>Webhook sent:</b> {webhook.name} ({event})"
            ))
        except Exception as error:
            _logger.exception("Failed to send webhook %s for picking %s: %s", webhook.name, self.name, str(error))
            webhook.log_delivery(event, success=False, error=str(error))
            self.message_post(body=Markup(
                f"<b>Webhook failed:</b> {webhook.name} - {str(error)}"
            ))

    def _shopify_fulfillment_instance(self):
        self.ensure_one()
        sale_order = self.sale_id
        return sale_order.shopify_instance_id if sale_order else False

    def _shopify_should_send_fulfillment_webhook(self, instance, event):
        self.ensure_one()
        if not instance:
            return False
        if not self.sale_id.shopify_order_id:
            return False
        if self.picking_type_code != 'outgoing':
            return False
        if event != 'delivery_cancelled' and self.state != 'done':
            return False
        if any(move.origin_returned_move_id for move in self.move_ids):
            return False
        return True

    def _shopify_fulfillment_webhook_payload(self, event):
        self.ensure_one()
        sale_order = self.sale_id
        instance = sale_order.shopify_instance_id
        return {
            'event': event,
            'event_id': 'shopify.%s.%s.%s' % (event, self.id, fields.Datetime.now()),
            'odoo': {
                'database': self.env.cr.dbname,
                'company_id': self.company_id.id,
                'company_name': self.company_id.name,
            },
            'shopify': {
                'instance_id': instance.id,
                'instance_name': instance.name,
                'order_id': sale_order.shopify_order_id,
                'order_name': sale_order.client_order_ref or sale_order.origin or sale_order.name,
                'fulfillment_id': self.shopify_fulfillment_id or False,
            },
            'sale_order': {
                'id': sale_order.id,
                'name': sale_order.name,
                'state': sale_order.state,
                'shopify_fulfillment_status': sale_order.shopify_fulfillment_status or False,
            },
            'picking': {
                'id': self.id,
                'name': self.name,
                'state': self.state,
                'scheduled_date': fields.Datetime.to_string(self.scheduled_date) if self.scheduled_date else False,
                'date_done': fields.Datetime.to_string(self.date_done) if self.date_done else False,
                'is_full_order': self._shopify_picking_covers_full_order(),
            },
            'carrier': self._shopify_carrier_payload(),
            'tracking': self._shopify_tracking_payload(),
            'lines': self._shopify_fulfillment_line_payload(),
        }

    def _shopify_carrier_payload(self):
        self.ensure_one()
        payload = {
            'id': self.carrier_id.id if self.carrier_id else False,
            'name': self.carrier_id.name if self.carrier_id else False,
            'delivery_type': self.carrier_id.delivery_type if self.carrier_id else False,
        }
        for field_name in ('delivery_status', 'uber_delivery_workflow_state', 'little_delivery_workflow_state'):
            if field_name in self._fields:
                payload[field_name] = self[field_name] or False
        return payload

    def _shopify_tracking_payload(self):
        self.ensure_one()
        tracking_url = self.carrier_tracking_url
        if not tracking_url and 'tracking_url' in self._fields:
            tracking_url = self.tracking_url
        return {
            'number': self.carrier_tracking_ref or False,
            'url': tracking_url or False,
            'company': self.carrier_id.name if self.carrier_id else False,
        }

    def _shopify_fulfillment_line_payload(self):
        self.ensure_one()
        quantities_by_line = self._shopify_done_quantities_by_sale_line()
        lines = []
        for sale_line_id, quantity in quantities_by_line.items():
            sale_line = self.env['sale.order.line'].browse(sale_line_id)
            lines.append({
                'sale_line_id': sale_line.id,
                'shopify_line_item_id': sale_line.shopify_line_item_id or False,
                'product_id': sale_line.product_id.id,
                'sku': sale_line.product_id.default_code or False,
                'product_name': sale_line.product_id.display_name,
                'quantity_done': quantity,
                'quantity_ordered': sale_line.product_uom_qty,
                'uom': sale_line.product_uom.name,
            })
        return lines

    def _shopify_done_quantities_by_sale_line(self):
        self.ensure_one()
        quantities = defaultdict(float)
        for move in self.move_ids.filtered(lambda item: item.state == 'done' and item.sale_line_id):
            if move.location_dest_id.usage != 'customer':
                continue
            quantity = move.product_uom._compute_quantity(move.quantity, move.sale_line_id.product_uom)
            if quantity > 0:
                quantities[move.sale_line_id.id] += quantity
        return dict(quantities)

    def _shopify_picking_covers_full_order(self):
        self.ensure_one()
        if not self.sale_id:
            return False

        quantities_by_line = self._shopify_done_quantities_by_sale_line()
        sale_lines = self.sale_id.order_line.filtered(
            lambda line: not line.display_type
            and not line.is_delivery
            and line.product_id
            and line.product_id.type != 'service'
        )
        if not sale_lines:
            return False

        for sale_line in sale_lines:
            if quantities_by_line.get(sale_line.id, 0.0) + 0.00001 < sale_line.product_uom_qty:
                return False
        return True

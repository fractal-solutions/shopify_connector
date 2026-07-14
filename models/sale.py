from odoo import _, fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    shopify_instance_id = fields.Many2one('shopify.instance', string='Shopify Instance')
    shopify_order_id = fields.Char('Shopify Order ID')
    shopify_payment_status = fields.Char('Shopify Payment Status')
    shopify_fulfillment_status = fields.Char('Shopify Fulfillment Status')

    def _shopify_fulfillment_pickings(self):
        self.ensure_one()
        return self.picking_ids.filtered(
            lambda picking: picking.picking_type_code == 'outgoing'
            and picking.state == 'done'
            and not any(move.origin_returned_move_id for move in picking.move_ids)
        )

    def action_shopify_send_fulfillment_webhook(self):
        triggered = 0
        for order in self:
            pickings = order._shopify_fulfillment_pickings()
            if not pickings:
                order.message_post(body=_(
                    "Shopify fulfillment webhook not sent: no completed outgoing delivery was found."
                ))
                continue
            pickings._shopify_send_fulfillment_webhook('delivery_done')
            triggered += len(pickings)

        message = _(
            "Shopify fulfillment webhook triggered for %(count)s delivery order(s). "
            "Check the delivery order chatter for sent/failed details."
        ) % {'count': triggered}
        if not triggered:
            message = _("No Shopify fulfillment webhook was triggered.")
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _("Shopify Fulfillment"),
                'message': message,
                'type': 'success' if triggered else 'warning',
                'sticky': False,
            },
        }


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    shopify_line_item_id = fields.Char('Shopify Line Item ID', copy=False, readonly=True)

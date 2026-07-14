from odoo import models


class StockQuant(models.Model):
    _inherit = 'stock.quant'

    def _shopify_update_inventory(self, product_id):
        template = product_id.product_tmpl_id
        instance = template.shopify_instance_id
        if not instance:
            return False
        if not instance.sync_stock or not instance.location_id:
            return False
        if not product_id.shopify_inventory_item_id:
            return False

        available_quantity = 0
        for sq in self.env['stock.quant'].search([
            ('product_id', '=', product_id.id),
            ('quantity', '>', 0),
            ('location_id.usage', '=', 'internal')
        ]):
            available_quantity += sq.quantity - sq.reserved_quantity

        instance._shopify_set_inventory(
            product_id.shopify_inventory_item_id,
            instance.location_id,
            available_quantity,
        )
        return True

    def write(self, vals):
        result = super(StockQuant, self).write(vals)
        for rec in self:
            if rec.product_id and rec.product_id.shopify_inventory_item_id:
                rec.product_id._compute_quantities()
                rec._shopify_update_inventory(rec.product_id)
        return result

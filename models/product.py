from odoo import fields, models


class ProductProduct(models.Model):
    _inherit = "product.product"

    shopify_variant_id = fields.Char('Shopify Variant ID')
    shopify_inventory_item_id = fields.Char('Shopify Inventory Item ID')
    shopify_sync_hash = fields.Char('Shopify Sync Hash')
    odoo_available_on_shopify = fields.Boolean(
        string='Available on Shopify',
        default=True,
        help='Disable to keep this variant from the Shopify storefront.'
    )

    def button_sync_product_to_shopify(self):
        self.ensure_one()
        if not self.product_tmpl_id:
            return False
        return self.product_tmpl_id.with_context(
            active_variant_id=self.id
        ).button_sync_product_to_shopify()

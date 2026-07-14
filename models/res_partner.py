from odoo import fields, models


class ResPartner(models.Model):
    _inherit = 'res.partner'

    shopify_instance_id = fields.Many2one('shopify.instance', string='Shopify Instance')
    shopify_customer_id = fields.Char('Shopify Customer ID')

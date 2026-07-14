import logging

import requests
from markupsafe import Markup

from odoo import _, fields, models

_logger = logging.getLogger(__name__)


class ShopifyInstanceWebhook(models.Model):
    _name = 'shopify.instance.webhook'
    _description = 'Shopify Instance Webhook Configuration'
    _inherit = ['mail.thread']

    shopify_instance_id = fields.Many2one(
        'shopify.instance',
        string='Shopify Instance',
        required=True,
        ondelete='cascade',
        help="The Shopify instance this webhook belongs to.",
    )
    name = fields.Char(
        string='Webhook Name',
        required=True,
        help="Display name for this webhook (e.g., 'External API', 'Slack Notifications').",
    )
    event_type = fields.Selection([
        ('delivery_done', 'Delivery Done'),
        ('delivery_cancelled', 'Delivery Cancelled'),
        ('tracking_updated', 'Tracking Updated'),
        ('all', 'All Events'),
    ], string='Event Type', required=True, default='all',
        help="Which events trigger this webhook.",
    )
    url = fields.Char(
        string='Webhook Target URL',
        required=True,
        groups="base.group_system",
        help="The endpoint that receives fulfillment events, for example n8n or a custom API.",
    )
    secret = fields.Char(
        string='Webhook Secret',
        groups="base.group_system",
        help="Optional shared secret sent in X-Odoo-Shopify-Webhook-Secret header.",
    )
    enabled = fields.Boolean(
        string='Enabled',
        default=True,
        help="Enable or disable this webhook without deleting it.",
    )
    timeout = fields.Integer(
        string='Timeout (seconds)',
        default=20,
        help="HTTP request timeout in seconds.",
    )
    description = fields.Text(
        string='Description',
        help="Internal notes about this webhook.",
    )
    last_event = fields.Char(
        string='Last Event Type',
        readonly=True,
        help="The last event sent through this webhook.",
    )
    last_error = fields.Text(
        string='Last Error',
        readonly=True,
        help="The last error encountered when sending to this webhook.",
    )
    last_sent_at = fields.Datetime(
        string='Last Sent At',
        readonly=True,
        help="When the last webhook was sent.",
    )
    success_count = fields.Integer(
        string='Success Count',
        default=0,
        readonly=True,
        help="Number of successful webhook deliveries.",
    )
    error_count = fields.Integer(
        string='Error Count',
        default=0,
        readonly=True,
        help="Number of failed webhook deliveries.",
    )

    _sql_constraints = [
        ('name_instance_uniq', 'unique(shopify_instance_id, name)', 'Webhook name must be unique per instance.'),
    ]

    def action_test_webhook(self):
        """Send a test webhook to verify connectivity."""
        self.ensure_one()
        if not self.enabled:
            raise ValueError(_("Cannot test a disabled webhook."))

        test_payload = {
            'event': 'test',
            'event_id': f'shopify.test.{self.id}.test',
            'odoo': {
                'database': self.env.cr.dbname,
                'company_id': self.env.company.id,
                'company_name': self.env.company.name,
            },
            'shopify': {
                'instance_id': self.shopify_instance_id.id,
                'instance_name': self.shopify_instance_id.name,
            },
            'test': True,
        }

        headers = {
            'Content-Type': 'application/json',
            'X-Odoo-Shopify-Event': 'test',
        }

        if self.secret:
            headers['X-Odoo-Shopify-Webhook-Secret'] = self.secret

        try:
            response = requests.post(
                self.url,
                json=test_payload,
                headers=headers,
                timeout=self.timeout,
            )
            response.raise_for_status()
            self.shopify_instance_id.message_post(body=Markup(
                f"<b>Test webhook successful:</b> {self.name} → {self.url}"
            ))
        except Exception as error:
            _logger.exception("Test webhook failed for %s", self.name)
            self.shopify_instance_id.message_post(body=Markup(
                f"<b>Test webhook failed:</b> {self.name} → {str(error)}"
            ))
            raise

    def log_delivery(self, event, success, error=None):
        """Log a webhook delivery attempt."""
        self.ensure_one()
        self.write({
            'last_event': event,
            'last_error': error or False,
            'last_sent_at': fields.Datetime.now(),
            'success_count': self.success_count + (1 if success else 0),
            'error_count': self.error_count + (0 if success else 1),
        })

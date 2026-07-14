from unittest.mock import patch

from odoo.tests.common import TransactionCase


class TestShopifyOrderImport(TransactionCase):

    def setUp(self):
        super().setUp()
        self.instance = self.env['shopify.instance'].create({
            'name': 'Test Shopify',
            'shop_domain': 'example.myshopify.com',
            'access_token': 'test_token',
            'state': 'on',
            'sync_orders': True,
        })
        self.product = self.env['product.template'].create({
            'name': 'Hand Sanitiser',
            'default_code': 'FG-00010',
            'list_price': 100.0,
        }).product_variant_id
        self.partner = self.env['res.partner'].create({
            'name': 'Emma Hechle',
            'email': 'Emma.hechle@gmail.com',
            'shopify_instance_id': self.instance.id,
            'shopify_customer_id': '9408742260799',
        })

    def _shopify_order_payload(self):
        return {
            'id': 7195765178431,
            'name': '#1006',
            'created_at': '2026-04-28T16:17:59+03:00',
            'processed_at': '2026-04-28T16:17:58+03:00',
            'financial_status': 'paid',
            'fulfillment_status': None,
            'email': 'Emma.hechle@gmail.com',
            'contact_email': 'Emma.hechle@gmail.com',
            'taxes_included': True,
            'total_discounts': '15.00',
            'discount_codes': [{
                'code': 'FRIENDS@15',
                'amount': '15.00',
                'type': 'percentage',
            }],
            'discount_applications': [{
                'target_type': 'line_item',
                'type': 'discount_code',
                'value': '15.0',
                'value_type': 'percentage',
                'allocation_method': 'across',
                'target_selection': 'all',
                'code': 'FRIENDS@15',
            }],
            'customer': {
                'id': 9408742260799,
                'first_name': 'Emma',
                'last_name': 'Hechle',
                'email': 'Emma.hechle@gmail.com',
            },
            'billing_address': {
                'first_name': 'Emma',
                'last_name': 'Hechle',
                'name': 'Emma Hechle',
                'address1': '3.7e Forward Close',
                'city': 'Nairobi',
                'country_code': 'KE',
            },
            'shipping_address': {
                'first_name': 'Emma',
                'last_name': 'Hechle',
                'name': 'Emma Hechle',
                'address1': '3.7e Forward Close',
                'city': 'Nairobi',
                'country_code': 'KE',
            },
            'line_items': [{
                'id': 17528749031487,
                'current_quantity': 1,
                'quantity': 1,
                'name': 'Hand Sanitiser - 30ml',
                'price': '100.00',
                'sku': 'FG-00010',
                'title': 'Hand Sanitiser',
                'tax_lines': [{
                    'price': '11.72',
                    'rate': 0.16,
                    'title': 'VAT',
                }],
                'discount_allocations': [{
                    'amount': '15.00',
                    'amount_set': {
                        'shop_money': {
                            'amount': '15.00',
                            'currency_code': 'KES',
                        },
                    },
                    'discount_application_index': 0,
                }],
            }],
            'shipping_lines': [{
                'id': 5900808323135,
                'code': 'LITTLE_CAB',
                'discounted_price': '250.00',
                'price': '250.00',
                'source': 'Little Cab Rates',
                'title': 'Little Cab Delivery Fee',
                'tax_lines': [],
                'discount_allocations': [],
            }],
        }

    def _run_sync(self, payload):
        with patch.object(type(self.instance), '_shopify_fetch_orders', return_value={'orders': [payload]}):
            self.instance.action_getorders()

    def test_order_import_applies_discount_and_delivery(self):
        self._run_sync(self._shopify_order_payload())

        order = self.env['sale.order'].search([
            ('shopify_order_id', '=', '7195765178431'),
            ('shopify_instance_id', '=', self.instance.id),
        ])
        self.assertEqual(len(order), 1)

        product_line = order.order_line.filtered(lambda line: line.product_id == self.product)
        self.assertEqual(product_line.discount, 15.0)
        self.assertEqual(product_line.price_unit, 100.0)
        self.assertAlmostEqual(product_line.price_total, 85.0, places=2)

        delivery_line = order.order_line.filtered('is_delivery')
        self.assertEqual(len(delivery_line), 1)
        self.assertEqual(delivery_line.name, 'Little Cab Delivery Fee')
        self.assertEqual(delivery_line.price_unit, 250.0)
        self.assertFalse(delivery_line.tax_ids)
        self.assertAlmostEqual(order.amount_total, 335.0, places=2)

    def test_existing_draft_order_is_repaired(self):
        existing = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'shopify_order_id': '7195765178431',
            'shopify_instance_id': self.instance.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1,
                'price_unit': 100.0,
                'discount': 0.0,
            })],
        })

        self._run_sync(self._shopify_order_payload())

        product_line = existing.order_line.filtered(lambda line: line.product_id == self.product)
        self.assertEqual(product_line.discount, 15.0)
        self.assertAlmostEqual(product_line.price_total, 85.0, places=2)
        delivery_line = existing.order_line.filtered('is_delivery')
        self.assertEqual(len(delivery_line), 1)
        self.assertEqual(delivery_line.price_unit, 250.0)
        self.assertAlmostEqual(existing.amount_total, 335.0, places=2)

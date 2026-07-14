from odoo import fields, models
import hashlib
import json
import logging
from markupsafe import Markup

_logger = logging.getLogger(__name__)


class ProductTemplate(models.Model):
    _inherit = "product.template"

    shopify_instance_id = fields.Many2one('shopify.instance', string='Shopify Instance')
    shopify_product_id = fields.Char('Shopify Product ID')
    website_name = fields.Char('Website Name')

    def _get_shopify_publishable_variants(self):
        self.ensure_one()
        if not self.product_variant_ids:
            return self.product_variant_ids
        return self.product_variant_ids.filtered('odoo_available_on_shopify')

    def _prepare_shopify_product_payload(self):
        self.ensure_one()
        report = {"included": [], "skipped": [], "changed": [], "hashes": {}}

        publishable_variants = self._get_shopify_publishable_variants()
        if self.product_variant_ids and not publishable_variants:
            _logger.info(
                "Skipping Shopify payload for %s: no variants marked as available.",
                self.display_name,
            )
            report["skipped"].append(("", self.display_name, "no variants enabled"))
            return False, report

        for variant in publishable_variants:
            if not variant.default_code:
                _logger.warning("Shopify Sync Skipped: missing SKU for %s", variant.display_name)
                report["skipped"].append(("", variant.display_name, "missing SKU"))
                return "skipped", report

        title = self.website_name or self.name
        description = self.description or ""

        option_lines = self.attribute_line_ids
        options = []
        if not option_lines and len(publishable_variants) > 1:
            options = [{"name": "Variant"}]
        else:
            for line in option_lines[:3]:
                options.append({"name": line.attribute_id.name})

        variants_payload = []
        for variant in publishable_variants:
            payload = {
                "sku": variant.default_code or "",
                "price": str(variant.lst_price),
                "inventory_management": "shopify",
            }

            missing_option = False
            if option_lines:
                for idx, line in enumerate(option_lines[:3], start=1):
                    value = variant.product_template_attribute_value_ids.filtered(
                        lambda v: v.attribute_id == line.attribute_id
                    )[:1]
                    if value:
                        payload[f"option{idx}"] = value.name
                    else:
                        missing_option = True
            else:
                if options:
                    payload["option1"] = variant.display_name

            if missing_option:
                report["skipped"].append((variant.default_code or "", variant.display_name, "missing option values"))
                continue

            variants_payload.append(payload)
            report["included"].append((variant.default_code or "", variant.display_name, variant.id))
            payload_hash = self._shopify_variant_hash(payload)
            report["hashes"][variant.id] = payload_hash
            if variant.shopify_sync_hash != payload_hash:
                report["changed"].append((variant.default_code or "", variant.display_name, variant.id))

        if not variants_payload:
            return "skipped", report

        product_payload = {
            "title": title,
            "body_html": description,
            "variants": variants_payload,
        }
        if options:
            product_payload["options"] = options

        return product_payload, report

    def _sync_product_to_shopify(self):
        for product_template in self:
            instance = product_template.shopify_instance_id
            if not instance:
                product_template.message_post(body="Shopify Sync Failed: Instance not set.")
                return "failed", {}

            product_payload, report = product_template._prepare_shopify_product_payload()
            if not product_payload:
                body = "<b>Shopify Sync Skipped:</b> Missing SKU or no variants enabled for Shopify."
                instance._notify(body, is_error=True)
                instance.message_post(body=f"Shopify sync skipped for {product_template.display_name}.")
                product_template.message_post(body="Shopify sync skipped: missing SKU or no variants enabled.")
                product_template._post_shopify_variant_report(report)
                return "failed", report

            response = None
            if product_template.shopify_product_id:
                response = instance._shopify_update_product(product_template.shopify_product_id, product_payload)
            else:
                response = instance._shopify_create_product(product_payload)

            if not response or not response.get('product'):
                body = "Shopify Sync Failed: Error during product creation/update."
                instance._notify(body, is_error=True)
                instance.message_post(body=f"Shopify sync FAILED for {product_template.display_name}.")
                product_template.message_post(body="Shopify sync FAILED. Check instance chatter for details.")
                product_template._post_shopify_variant_report(report)
                return "failed", report

            shopify_product = response.get('product')
            _logger.info('Shopify sync OK for %s (Shopify ID: %s)', product_template.display_name, shopify_product.get('id'))
            instance.sudo().message_post(body=f"Shopify sync OK: {product_template.display_name} (Shopify ID: {shopify_product.get('id')})", message_type='comment', subtype_xmlid='mail.mt_comment')
            product_template.sudo().message_post(body=f"Shopify sync OK: {product_template.display_name}", message_type='comment', subtype_xmlid='mail.mt_comment')
            if not product_template.shopify_product_id and shopify_product.get('id'):
                product_template.write({'shopify_product_id': str(shopify_product.get('id'))})

            variants = shopify_product.get('variants') or []
            for variant_data in variants:
                sku = (variant_data.get('sku') or '').strip()
                if not sku:
                    continue
                variant = product_template.product_variant_ids.filtered(lambda v: v.default_code == sku)
                if variant:
                    variant.write({
                        'shopify_variant_id': str(variant_data.get('id')),
                        'shopify_inventory_item_id': str(variant_data.get('inventory_item_id') or ''),
                    })

            product_template._post_shopify_variant_report(report)
            if report and report.get("hashes"):
                variants_to_update = self.env['product.product'].browse(list(report["hashes"].keys()))
                for variant in variants_to_update:
                    new_hash = report["hashes"].get(variant.id)
                    if new_hash:
                        variant.shopify_sync_hash = new_hash

            return "success", report

    def _post_shopify_variant_report(self, report):
        if not report:
            return
        included = report.get("included") or []
        skipped = report.get("skipped") or []
        changed = report.get("changed") or []
        if not included and not skipped:
            return
        lines = ["Shopify variant selection:"]
        if changed:
            lines.append("Changed:")
            for sku, name, _vid in changed[:20]:
                lines.append(f"- {sku} | {name}" if sku else f"- {name}")
            if len(changed) > 20:
                lines.append(f"- ... and {len(changed) - 20} more")
        if included:
            lines.append("Included:")
            for sku, name, _vid in included[:20]:
                lines.append(f"- {sku} | {name}" if sku else f"- {name}")
            if len(included) > 20:
                lines.append(f"- ... and {len(included) - 20} more")
        if skipped:
            lines.append("Skipped:")
            for sku, name, reason in skipped[:20]:
                label = f"- {sku} | {name}" if sku else f"- {name}"
                if reason:
                    label = f"{label} ({reason})"
                lines.append(label)
            if len(skipped) > 20:
                lines.append(f"- ... and {len(skipped) - 20} more")
        body = Markup("<br/>".join(lines))
        self.sudo().message_post(body=body, message_type='comment', subtype_xmlid='mail.mt_comment')

    def _shopify_variant_hash(self, payload):
        data = {
            "sku": payload.get("sku") or "",
            "price": payload.get("price") or "",
            "option1": payload.get("option1") or "",
            "option2": payload.get("option2") or "",
            "option3": payload.get("option3") or "",
        }
        digest = hashlib.sha1(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest()
        return digest

    def button_sync_product_to_shopify(self):
        self._sync_product_to_shopify()
        return True

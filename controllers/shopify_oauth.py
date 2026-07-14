import hashlib
import hmac
import logging
from urllib.parse import parse_qsl, unquote_plus
from urllib.parse import urlencode

import requests

from odoo import http
from odoo.http import request, Response


_logger = logging.getLogger(__name__)

OAUTH_CALLBACK_ROUTE = "/shopify_connector/oauth/callback"


class ShopifyOAuthController(http.Controller):
    def _sanitize_shop_domain(self, shop):
        shop = (shop or "").strip()
        shop = shop.replace("https://", "").replace("http://", "")
        return shop.strip("/").lower()

    def _build_query_string(self, params):
        parts = []
        for key, value in params:
            if key in ("hmac", "signature"):
                continue
            if value in (None, ""):
                continue
            parts.append((key, value))
        parts.sort(key=lambda item: item[0])
        return "&".join([f"{key}={value}" for key, value in parts])

    def _verify_hmac(self, raw_query_string, client_secret):
        params = []
        received = ""
        for key, value in parse_qsl(raw_query_string, keep_blank_values=True):
            if key == "hmac":
                received = (value or "").strip()
            else:
                params.append((key, value))
        if not received or not client_secret:
            return False
        message = self._build_query_string(params)
        digest = hmac.new(client_secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(received, digest)

    def _render_html(self, title, body, status=200):
        html = f"""
        <html>
            <head><title>{title}</title></head>
            <body style="font-family: sans-serif; padding: 24px;">
                <h2>{title}</h2>
                <p>{body}</p>
            </body>
        </html>
        """
        return Response(html, status=status, content_type="text/html; charset=utf-8")

    @http.route(OAUTH_CALLBACK_ROUTE, type="http", auth="public", methods=["GET"], csrf=False)
    def shopify_oauth_callback(self, **kwargs):
        raw_query_string = (request.httprequest.query_string or b"").decode("utf-8", errors="replace")
        params = dict(parse_qsl(raw_query_string, keep_blank_values=True))
        shop = self._sanitize_shop_domain(params.get("shop"))
        code = (params.get("code") or "").strip()
        state = (params.get("state") or "").strip()

        if not shop or not code or not state:
            return self._render_html(
                "Shopify connection failed",
                "Missing shop, code, or state in the callback.",
                status=400,
            )

        try:
            instance_id_str, nonce = state.split(":", 1)
            instance_id = int(instance_id_str)
        except Exception:
            return self._render_html(
                "Shopify connection failed",
                "Invalid OAuth state.",
                status=400,
            )

        instance = request.env["shopify.instance"].sudo().browse(instance_id)
        if not instance.exists():
            return self._render_html(
                "Shopify connection failed",
                "Shopify instance not found.",
                status=404,
            )

        client_secret = (instance.oauth_client_secret or "").strip()
        if not self._verify_hmac(raw_query_string, client_secret):
            return self._render_html(
                "Shopify connection failed",
                "Invalid Shopify callback signature.",
                status=400,
            )

        if (instance.oauth_state_nonce or "").strip() != nonce:
            return self._render_html(
                "Shopify connection failed",
                "OAuth state validation failed.",
                status=400,
            )

        configured_shop = self._sanitize_shop_domain(instance.shop_domain)
        if configured_shop and configured_shop != shop:
            _logger.warning(
                "Shopify OAuth callback shop mismatch for instance %s: configured=%s callback=%s",
                instance.id,
                configured_shop,
                shop,
            )

        client_id = (instance.oauth_client_id or "").strip()
        if not client_id or not client_secret:
            return self._render_html(
                "Shopify connection failed",
                "Missing Shopify client credentials on the Shopify instance.",
                status=400,
            )

        token_url = f"https://{shop}/admin/oauth/access_token"
        token_payload = {
            "client_id": client_id.strip(),
            "client_secret": client_secret.strip(),
            "code": code,
            "expiring": "0",
        }

        try:
            response = requests.post(
                token_url,
                data=token_payload,
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
                timeout=60,
            )
            response.raise_for_status()
            payload = response.json() if response.content else {}
        except Exception as exc:
            _logger.exception("Shopify OAuth token exchange failed for instance %s", instance.id)
            instance.message_post(body=f"Shopify connect failed: could not exchange OAuth code. {exc}")
            return self._render_html(
                "Shopify connection failed",
                "Shopify rejected the token exchange. Check the Odoo chatter for details.",
                status=400,
            )

        access_token = (payload.get("access_token") or "").strip()
        if not access_token:
            instance.message_post(body=f"Shopify connect failed: token response did not include an access token. {payload}")
            return self._render_html(
                "Shopify connection failed",
                "Token exchange succeeded but no access token was returned.",
                status=400,
            )

        write_vals = {
            "access_token": access_token,
            "shop_domain": shop,
            "state": "on",
            "oauth_state_nonce": False,
        }
        instance.with_context(tracking_disable=True).write(write_vals)

        shop_name = shop
        try:
            shop_payload = instance._shopify_request("get", "/shop.json")
            if shop_payload and isinstance(shop_payload, dict):
                shop_name = (shop_payload.get("shop") or {}).get("name") or shop_name
        except Exception:
            pass

        instance.message_post(body=f"Shopify connected successfully. Shop: {shop_name}")
        return self._render_html(
            "Shopify connected",
            f"Shopify connected successfully for <strong>{shop_name}</strong>. You can close this tab and return to Odoo.",
        )

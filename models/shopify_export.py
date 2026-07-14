import json
import logging
import requests
import random
import time

from odoo import models

_logger = logging.getLogger(__name__)

URLOPEN_TIMEOUT = 60
SHOPIFY_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class ShopifyInstanceExport(models.Model):
    _inherit = 'shopify.instance'

    def _shopify_request_response(self, method, path, params=None, payload=None):
        """
        Shopify request that returns the raw `requests.Response` so callers can
        inspect headers (pagination, rate limiting).
        """
        self.ensure_one()
        base_url = self._get_shopify_base_url()
        if not base_url:
            return False

        token = (self.sudo().access_token or "").strip()
        if not token:
            self.message_post(body="Shopify API call aborted: Access token is missing.")
            return False

        headers = {
            "Content-Type": "application/json",
            "X-Shopify-Access-Token": token,
        }

        if isinstance(path, str) and path.lower().startswith(("http://", "https://")):
            url = path
        else:
            url = f"{base_url}/{str(path).lstrip('/')}"

        attempts = 5
        last_response = None
        for attempt in range(1, attempts + 1):
            try:
                response = requests.request(
                    method,
                    url,
                    params=params,
                    data=json.dumps(payload) if payload is not None else None,
                    headers=headers,
                    timeout=URLOPEN_TIMEOUT,
                )
                last_response = response

                if response.status_code in SHOPIFY_RETRYABLE_STATUS_CODES and attempt < attempts:
                    retry_after = response.headers.get("Retry-After")
                    delay = None
                    if retry_after:
                        try:
                            delay = float(retry_after)
                        except ValueError:
                            delay = None
                    if delay is None:
                        delay = min(30.0, (2 ** (attempt - 1))) + random.uniform(0.0, 0.25)
                    request_id = response.headers.get("x-request-id") or response.headers.get("X-Request-Id") or ""
                    _logger.warning(
                        "Shopify API retryable response (attempt %s/%s): status=%s url=%s request_id=%s delay=%.2fs body=%s",
                        attempt,
                        attempts,
                        response.status_code,
                        url,
                        request_id,
                        delay,
                        (response.text or "")[:5000],
                    )
                    time.sleep(delay)
                    continue

                response.raise_for_status()
                return response

            except requests.exceptions.Timeout as e:
                _logger.error("Shopify API timeout (attempt %s/%s): %s", attempt, attempts, e)
                if attempt >= attempts:
                    self.message_post(body=f"Shopify API timeout while calling {url}.")
                    return False
                time.sleep(min(30.0, (2 ** (attempt - 1))) + random.uniform(0.0, 0.25))
                continue
            except requests.exceptions.ConnectionError as e:
                _logger.error("Shopify API connection error (attempt %s/%s): %s", attempt, attempts, e)
                if attempt >= attempts:
                    self.message_post(body=f"Shopify API connection error while calling {url}: {e}")
                    return False
                time.sleep(min(30.0, (2 ** (attempt - 1))) + random.uniform(0.0, 0.25))
                continue
            except requests.HTTPError as e:
                response = last_response
                status = getattr(response, "status_code", None)
                request_id = ""
                if response is not None:
                    request_id = response.headers.get("x-request-id") or response.headers.get("X-Request-Id") or ""
                error_body = response.text if response is not None else ""
                _logger.error(
                    "Shopify API error: %s | status=%s request_id=%s token_len=%s body=%s",
                    e,
                    status,
                    request_id,
                    len(token),
                    error_body,
                )

                parts = [f"Shopify API error calling {url}: {e}."]
                if status:
                    parts.append(f"HTTP {status}.")
                if request_id:
                    parts.append(f"Request-ID: {request_id}.")
                if status == 401:
                    parts.append(
                        "Unauthorized (401): verify this token belongs to this store, the app is installed, and the token was copied without leading/trailing spaces/newlines. Use 'Test Connection' on the instance."
                    )
                if error_body:
                    parts.append(error_body)
                self.message_post(body=" ".join(parts))
                return False

        return False

    def _get_shopify_admin_root_url(self):
        """
        Returns https://{shop_domain}/admin (derived from the configured API base URL).
        Useful for non-versioned endpoints like /admin/oauth/access_scopes.json.
        """
        self.ensure_one()
        base_url = self._get_shopify_base_url()
        if not base_url:
            return False
        if "/admin/api" in base_url:
            return f"{base_url.split('/admin/api', 1)[0]}/admin".rstrip('/')
        if "/admin" in base_url:
            return f"{base_url.split('/admin', 1)[0]}/admin".rstrip('/')
        return f"{base_url.rstrip('/')}/admin".rstrip('/')

    def _get_shopify_base_url(self):
        self.ensure_one()
        api_version = (self.api_version or "").strip().strip("/")
        if self.api_base_url:
            base = self.api_base_url.rstrip('/')
            # Normalize to Shopify Admin API base.
            if "/admin/api" not in base:
                base = f"{base}/admin/api"
            if api_version:
                if not base.rstrip('/').endswith(api_version):
                    base = f"{base}/{api_version}"
            return base.rstrip('/')
        shop_domain = (self.shop_domain or "").strip()
        shop_domain = shop_domain.replace("https://", "").replace("http://", "").strip().strip("/")
        if not shop_domain:
            return False
        if api_version:
            return f"https://{shop_domain}/admin/api/{api_version}".rstrip('/')
        return f"https://{shop_domain}/admin/api".rstrip('/')

    def _shopify_request(self, method, path, params=None, payload=None):
        response = self._shopify_request_response(method, path, params=params, payload=payload)
        if not response:
            return False
        if response.content:
            try:
                return response.json()
            except ValueError:
                return False
        return True

    def action_test_connection(self):
        """
        Quick auth check against Shopify. Posts a chatter message with the token scopes
        (or an error) without exposing the access token.
        """
        for instance in self:
            if not instance.sudo().access_token:
                instance.message_post(body="Shopify test failed: Access token is missing.")
                continue

            shop_payload = instance._shopify_request("get", "/shop.json")
            if not shop_payload:
                instance.message_post(body="Shopify test failed: could not fetch shop details (check logs for details).")
                continue

            admin_root = instance._get_shopify_admin_root_url()
            payload = False
            if admin_root:
                payload = instance._shopify_request("get", f"{admin_root}/oauth/access_scopes.json")

            scopes = []
            if payload and isinstance(payload, dict):
                scopes = payload.get("access_scopes") or []
            handles = sorted([s.get("handle") for s in scopes if isinstance(s, dict) and s.get("handle")])
            shop = shop_payload.get("shop") or {}
            shop_name = shop.get("name") or ""
            msg = "Shopify test OK."
            if shop_name:
                msg += f" Shop: {shop_name}."
            if handles:
                msg += f" Token scopes: {', '.join(handles)}"
            instance.message_post(body=msg)

    def _shopify_create_product(self, product_payload):
        self.ensure_one()
        return self._shopify_request("post", "/products.json", payload={"product": product_payload})

    def _shopify_update_product(self, shopify_product_id, product_payload):
        self.ensure_one()
        return self._shopify_request(
            "put",
            f"/products/{shopify_product_id}.json",
            payload={"product": product_payload},
        )

    def _shopify_set_inventory(self, inventory_item_id, location_id, available):
        self.ensure_one()
        payload = {
            "location_id": location_id,
            "inventory_item_id": inventory_item_id,
            "available": int(available),
        }
        return self._shopify_request("post", "/inventory_levels/set.json", payload=payload)

    def _shopify_fetch_orders(self, params=None):
        self.ensure_one()
        orders = []
        next_url_or_path = "/orders.json"
        next_params = params
        max_pages = 50

        for _page in range(max_pages):
            response = self._shopify_request_response("get", next_url_or_path, params=next_params)
            if not response:
                break
            try:
                payload = response.json() if response.content else {}
            except ValueError:
                payload = {}
            batch = payload.get("orders") or []
            if isinstance(batch, list):
                orders.extend(batch)

            next_url = response.links.get("next", {}).get("url") if hasattr(response, "links") else None
            if not next_url:
                break
            next_url_or_path = next_url
            next_params = None

        return {"orders": orders}

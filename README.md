# Shopify Connector

Odoo module for syncing Shopify orders into Odoo and pushing products, prices, and stock from Odoo to Shopify.

## What it does

- Imports Shopify orders into Odoo
- Syncs Odoo products to Shopify
- Syncs stock to Shopify
- Sends fulfillment webhooks to external targets like n8n

## Shopify OAuth

This module now authorizes Shopify through Odoo.

Flow:

1. Open a Shopify instance in Odoo
2. Fill the OAuth fields on the **OAuth** tab
3. Click **Authorize Shopify**
4. Shopify redirects back to the Odoo callback URL
5. Odoo stores the access token on the instance

Callback URL pattern:

`https://<your-odoo-domain>/shopify_connector/oauth/callback`

## Important fields

On each `shopify.instance`:

- `Shop Domain`
- `OAuth Client ID`
- `OAuth Client Secret`
- `OAuth Scopes`
- `OAuth Callback URL`

## Tabs in the UI

- **Configuration**: shop and API settings
- **OAuth**: Shopify authorization settings and callback URL
- **Sync**: sync controls and status
- **Webhooks**: webhook delivery targets

## Webhooks vs OAuth

- OAuth callback URL is for Shopify to authorize Odoo
- Webhook target URLs are for external receivers like n8n
- They are separate on purpose

## Token behavior

The OAuth flow requests an offline token with `expiring=0`, so the saved access token should not expire after 24 hours.

If Shopify revokes or invalidates the token, click **Authorize Shopify** again to reconnect.

## Setup checklist

1. Upgrade the module
2. Configure the Shopify instance
3. Set the Shopify app `App URL` to the Odoo domain
4. Use the Odoo OAuth callback URL shown on the instance
5. Click **Authorize Shopify**

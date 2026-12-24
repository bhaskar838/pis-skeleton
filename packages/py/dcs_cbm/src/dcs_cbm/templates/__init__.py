"""Mapping templates (P2-T10, ADR-0067): the format and matcher are in ``format``, one module per source."""

from __future__ import annotations

from dcs_cbm.templates import (
    amazon_seller,
    freshdesk,
    freshsales,
    generic,
    google_ads,
    google_analytics_4,
    google_search_console,
    hubspot,
    klaviyo,
    leadsquared,
    linkedin_ads,
    mailchimp,
    meta_ads,
    odoo,
    paypal,
    pipedrive,
    quickbooks_online,
    razorpay,
    salesforce,
    shopify,
    stripe,
    tally,
    woocommerce,
    xero,
    zendesk,
    zoho_books,
    zoho_crm,
)
from dcs_cbm.templates.format import CURRENCY, Dsl, Found, Role, Template, Value, match, normalise

TEMPLATES: tuple[Template, ...] = (
    *tally.TEMPLATES,
    *razorpay.TEMPLATES,
    *hubspot.TEMPLATES,
    *zoho_crm.TEMPLATES,
    *pipedrive.TEMPLATES,
    *salesforce.TEMPLATES,
    *freshsales.TEMPLATES,
    *leadsquared.TEMPLATES,
    *quickbooks_online.TEMPLATES,
    *xero.TEMPLATES,
    *zoho_books.TEMPLATES,
    *odoo.TEMPLATES,
    *stripe.TEMPLATES,
    *paypal.TEMPLATES,
    *shopify.TEMPLATES,
    *woocommerce.TEMPLATES,
    *amazon_seller.TEMPLATES,
    *generic.TEMPLATES,
    *google_ads.TEMPLATES,
    *meta_ads.TEMPLATES,
    *linkedin_ads.TEMPLATES,
    *google_analytics_4.TEMPLATES,
    *google_search_console.TEMPLATES,
    *mailchimp.TEMPLATES,
    *klaviyo.TEMPLATES,
    *freshdesk.TEMPLATES,
    *zendesk.TEMPLATES,
)

kept = tally.kept  # the streams that stay in Bronze as they came (ADR-0163)

__all__ = [
    "CURRENCY",
    "TEMPLATES",
    "Dsl",
    "Found",
    "Role",
    "Template",
    "Value",
    "kept",
    "match",
    "normalise",
]

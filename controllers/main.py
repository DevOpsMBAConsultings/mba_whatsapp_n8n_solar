import logging

from odoo import http
from odoo.http import request

from odoo.addons.mba_whatsapp_n8n.controllers.main import WhatsAppN8nController

_logger = logging.getLogger(__name__)


class WhatsAppN8nSolarController(WhatsAppN8nController):
    """Conector HTTP hacia n8n: autentica, valida propiedad de los recursos y traduce a ORM.

    No contiene reglas de negocio: cada endpoint delega en el método del puente
    correspondiente (``crm.lead``, ``sale.order``, ``product.template``, ``solar.sizing``).
    """

    # ------------------------------------------------------------------
    # CRM
    # ------------------------------------------------------------------
    @http.route(
        "/whatsapp/n8n/lead",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=False,
    )
    def whatsapp_n8n_lead(self, **kwargs):
        """Crea una oportunidad (crm.lead) vinculada estrictamente a la cuenta y canal."""
        payload = self._parse_json_body()
        if payload is None:
            return self._json_response({"error": "Bad Request"}, status=400)

        account_id = payload.get("account_id")
        name = (payload.get("name") or "").strip()
        if not account_id or not name:
            return self._json_response({"error": "Missing parameters"}, status=400)

        account = self._authenticate_account(account_id)
        if not account:
            return self._json_response({"error": "Forbidden"}, status=403)

        channel = None
        if payload.get("channel_id"):
            channel = account._resolve_n8n_channel(payload.get("channel_id"))
            if not channel:
                return self._json_response({"error": "Channel not found"}, status=404)

        partner = False
        if payload.get("partner_id"):
            partner = account._resolve_n8n_partner(payload.get("partner_id"), channel=channel)
            if not partner:
                return self._json_response({"error": "Partner not found"}, status=404)

        lead = request.env["crm.lead"].sudo().create_from_whatsapp(
            account,
            name,
            partner=partner,
            description=payload.get("description") or "",
            expected_revenue=payload.get("expected_revenue"),
            channel=channel,
        )
        return self._json_response({"status": "created", "lead_id": lead.id})

    # ------------------------------------------------------------------
    # Ventas
    # ------------------------------------------------------------------
    @http.route(
        "/whatsapp/n8n/products",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        save_session=False,
    )
    def whatsapp_n8n_products(self, account_id=None, q="", limit=10, **kwargs):
        """Consulta productos vendibles aislados por compañía de la cuenta."""
        if not account_id:
            return self._json_response({"error": "Missing account_id"}, status=400)

        account = self._authenticate_account(account_id)
        if not account:
            return self._json_response({"error": "Forbidden"}, status=403)

        try:
            maximum = int(limit or 10)
        except (TypeError, ValueError):
            maximum = 10

        products = request.env["product.template"].sudo().whatsapp_search(
            account, query=q, limit=maximum
        )
        return self._json_response({"products": [
            {
                "id": product.id,
                "name": product.name,
                "price": product.list_price,
                "qty_available": product.qty_available,
                "uom": product.uom_id.name if product.uom_id else "",
            }
            for product in products
        ]})

    @http.route(
        "/whatsapp/n8n/quote",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=False,
    )
    def whatsapp_n8n_quote(self, **kwargs):
        """Crea un borrador de cotización validando cuenta, canal, partner y productos."""
        payload = self._parse_json_body()
        if payload is None:
            return self._json_response({"error": "Bad Request"}, status=400)

        account_id = payload.get("account_id")
        partner_id = payload.get("partner_id")
        lines = payload.get("lines") or []

        if not account_id or not partner_id or not isinstance(lines, list) or not lines:
            return self._json_response({"error": "Missing parameters"}, status=400)

        account = self._authenticate_account(account_id)
        if not account:
            return self._json_response({"error": "Forbidden"}, status=403)

        channel = None
        if payload.get("channel_id"):
            channel = account._resolve_n8n_channel(payload.get("channel_id"))
            if not channel:
                return self._json_response({"error": "Channel not found"}, status=404)

        partner = account._resolve_n8n_partner(partner_id, channel=channel)
        if not partner:
            return self._json_response({"error": "Partner not found"}, status=404)

        order = request.env["sale.order"].sudo().create_from_whatsapp(
            account,
            partner,
            lines,
            channel=channel,
            send_pdf=bool(payload.get("send_pdf")),
        )
        if not order:
            return self._json_response({"error": "No valid products"}, status=400)

        return self._json_response({
            "status": "created",
            "order_id": order.id,
            "order_name": order.name,
            "amount_total": order.amount_total,
            "pdf_sent": bool(payload.get("send_pdf") and channel),
        })

    @http.route(
        "/whatsapp/n8n/send_quote_pdf",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=False,
    )
    def whatsapp_n8n_send_quote_pdf(self, **kwargs):
        """Envía por WhatsApp el PDF de una cotización del canal/contacto de la cuenta."""
        payload = self._parse_json_body()
        if payload is None:
            return self._json_response({"error": "Bad Request"}, status=400)

        account_id = payload.get("account_id")
        channel_id = payload.get("channel_id")
        order_id = payload.get("order_id")
        partner_id = payload.get("partner_id")

        if not account_id or not channel_id or (not order_id and not partner_id):
            return self._json_response({"error": "Missing parameters"}, status=400)

        account = self._authenticate_account(account_id)
        if not account:
            return self._json_response({"error": "Forbidden"}, status=403)

        channel = account._resolve_n8n_channel(channel_id)
        if not channel:
            return self._json_response({"error": "Channel not found"}, status=404)

        SaleOrder = request.env["sale.order"].sudo()
        if order_id:
            try:
                oid = int(order_id)
            except (TypeError, ValueError):
                return self._json_response({"error": "Invalid order_id"}, status=400)
            order = SaleOrder.browse(oid)
            if (
                not order.exists()
                or order.company_id != account.company_id
                or order.partner_id != channel.whatsapp_partner_id
            ):
                return self._json_response({"error": "Order not found"}, status=404)
        else:
            partner = account._resolve_n8n_partner(partner_id, channel=channel)
            if not partner:
                return self._json_response({"error": "Partner not found"}, status=404)
            order = SaleOrder.search(
                [("partner_id", "=", partner.id), ("company_id", "=", account.company_id.id)],
                order="id desc",
                limit=1,
            )
            if not order:
                return self._json_response({"error": "Order not found"}, status=404)

        if not payload.get("force") and order._whatsapp_quote_was_sent(channel):
            return self._json_response({"status": "already_sent", "pdf_sent": False})

        sent = order.action_send_whatsapp_quote(channel)
        return self._json_response({"status": "sent" if sent else "failed", "pdf_sent": sent})

    # ------------------------------------------------------------------
    # Solar
    # ------------------------------------------------------------------
    @http.route(
        "/whatsapp/n8n/sizing",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=False,
    )
    def whatsapp_n8n_sizing(self, **kwargs):
        """Crea un dimensionamiento solar rápido desde el recibo adjunto del canal validado."""
        payload = self._parse_json_body()
        if payload is None:
            return self._json_response({"error": "Bad Request"}, status=400)

        account_id = payload.get("account_id")
        partner_id = payload.get("partner_id")
        channel_id = payload.get("channel_id")

        if not account_id or not partner_id or not channel_id:
            return self._json_response({"error": "Missing parameters"}, status=400)

        account = self._authenticate_account(account_id)
        if not account:
            return self._json_response({"error": "Forbidden"}, status=403)

        channel = account._resolve_n8n_channel(channel_id)
        if not channel:
            return self._json_response({"error": "Channel not found"}, status=404)

        partner = account._resolve_n8n_partner(partner_id, channel=channel)
        if not partner:
            return self._json_response({"error": "Partner not found"}, status=404)

        if "solar.sizing" not in request.env:
            return self._json_response(
                {"error": "Módulo solar.sizing no instalado"}, status=400
            )

        attachment_id = False
        if payload.get("attachment_id"):
            try:
                attachment_id = int(payload["attachment_id"])
            except (TypeError, ValueError):
                return self._json_response({"error": "Invalid attachment_id"}, status=400)
            if not request.env["solar.sizing"]._whatsapp_channel_attachment(
                channel, attachment_id
            ):
                return self._json_response(
                    {"error": "Attachment not found in channel"}, status=404
                )

        try:
            result = request.env["solar.sizing"].sudo().create_from_whatsapp(
                account, partner, channel, attachment_id=attachment_id
            )
        except Exception as exc:
            _logger.error("Error creando solar.sizing desde n8n: %s", exc)
            return self._json_response({"error": str(exc)}, status=400)
        return self._json_response(result)

    # ------------------------------------------------------------------
    # Contactos
    # ------------------------------------------------------------------
    @http.route(
        "/whatsapp/n8n/partner",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=False,
    )
    def whatsapp_n8n_partner(self, **kwargs):
        """Actualiza un contacto vinculado a la cuenta de WhatsApp (personal o empresa + contacto)."""
        payload = self._parse_json_body()
        if payload is None:
            return self._json_response({"error": "Bad Request"}, status=400)

        account_id = payload.get("account_id")
        partner_id = payload.get("partner_id")
        name = (payload.get("name") or "").strip()
        email = (payload.get("email") or "").strip()
        company_name = (payload.get("company_name") or "").strip()
        is_company = bool(payload.get("is_company"))

        if not account_id or not partner_id or not name:
            return self._json_response({"error": "Missing parameters"}, status=400)

        account = self._authenticate_account(account_id)
        if not account:
            return self._json_response({"error": "Forbidden"}, status=403)

        channel = None
        if payload.get("channel_id"):
            channel = account._resolve_n8n_channel(payload.get("channel_id"))
            if not channel:
                return self._json_response({"error": "Channel not found"}, status=404)

        partner = account._resolve_n8n_partner(partner_id, channel=channel)
        if not partner:
            return self._json_response({"error": "Partner not found"}, status=404)

        partner.upsert_from_whatsapp(
            account,
            name,
            email=email,
            company_name=company_name,
            is_company=is_company,
        )
        return self._json_response({
            "status": "updated",
            "partner_id": partner.id,
            "partner_name": partner.name,
            "company_id": partner.parent_id.id if partner.parent_id else False,
        })

import logging
from odoo import http
from odoo.http import request
from odoo.addons.mba_whatsapp_n8n.controllers.main import WhatsAppN8nController

_logger = logging.getLogger(__name__)


class WhatsAppN8nSolarController(WhatsAppN8nController):
    """Vertical de negocio (CRM, Ventas, Inventario, Contactos y Solar) sobre mba_whatsapp_n8n."""

    def _send_order_pdf(self, account, channel, order):
        if not channel or not channel.whatsapp_number:
            return False
        try:
            pdf_bytes, _ = request.env["ir.actions.report"].sudo()._render_qweb_pdf(
                "sale.action_report_saleorder", [order.id]
            )
            if pdf_bytes:
                filename = f"{order.name}.pdf"
                caption = f"Cotización {order.name}"
                media_id = account.upload_media(pdf_bytes, filename, "application/pdf")
                if media_id:
                    res = account.send_media_to_phone(
                        channel.whatsapp_number,
                        media_id,
                        media_type="document",
                        filename=filename,
                        caption=caption,
                    )
                    if res and not res.get("error"):
                        agent_user = (account.notify_user_ids[:1] or request.env.ref("base.user_admin").sudo()).sudo()
                        channel.with_user(agent_user).sudo().with_context(
                            whatsapp_no_dispatch=True,
                            whatsapp_n8n_reply=True,
                        ).message_post(
                            body=caption,
                            attachments=[(filename, pdf_bytes)],
                            message_type="comment",
                            subtype_xmlid="mail.mt_comment",
                        )
                        return True
        except Exception as ex_pdf:
            _logger.warning("No se pudo enviar PDF de cotización %s por WhatsApp: %s", order.name, ex_pdf)
        return False

    @http.route(
        "/whatsapp/n8n/lead",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=False,
    )
    def whatsapp_n8n_lead(self, **kwargs):
        """Crea una oportunidad (crm.lead) en Odoo vinculada estrictamente a la cuenta y canal."""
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

        vals = {
            "name": name,
            "type": "opportunity",
            "description": payload.get("description") or "",
            "company_id": account.company_id.id,
        }
        if payload.get("partner_id"):
            partner = account._resolve_n8n_partner(payload.get("partner_id"), channel=channel)
            if not partner:
                return self._json_response({"error": "Partner not found"}, status=404)
            vals["partner_id"] = partner.id
        elif channel and channel.whatsapp_partner_id:
            vals["partner_id"] = channel.whatsapp_partner_id.id

        if payload.get("expected_revenue"):
            try:
                vals["expected_revenue"] = float(payload["expected_revenue"])
            except (TypeError, ValueError):
                pass

        lead = request.env["crm.lead"].sudo().create(vals)
        if channel:
            atts = request.env["ir.attachment"].sudo().search(
                [("res_model", "=", "discuss.channel"), ("res_id", "=", channel.id)],
                order="id desc",
                limit=1,
            )
            for att in atts:
                att.copy({"res_model": "crm.lead", "res_id": lead.id})
        return self._json_response({"status": "created", "lead_id": lead.id})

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

        domain = [
            ("sale_ok", "=", True),
            ("active", "=", True),
            ("company_id", "in", [False, account.company_id.id]),
        ]
        query = (q or "").strip()
        if query:
            domain.append(("name", "ilike", query))

        try:
            lim = max(1, min(int(limit or 10), 20))
        except (TypeError, ValueError):
            lim = 10

        products = (
            request.env["product.template"]
            .sudo()
            .with_company(account.company_id.id)
            .search(domain, limit=lim)
        )
        result = [
            {
                "id": p.id,
                "name": p.name,
                "price": p.list_price,
                "qty_available": p.qty_available,
                "uom": p.uom_id.name if p.uom_id else "",
            }
            for p in products
        ]
        return self._json_response({"products": result})

    @http.route(
        "/whatsapp/n8n/quote",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        save_session=False,
    )
    def whatsapp_n8n_quote(self, **kwargs):
        """Crea un borrador de cotización (sale.order) validando cuenta, canal, partner y productos."""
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

        order_lines = []
        Template = request.env["product.template"].sudo().with_company(account.company_id.id)
        for item in lines:
            if not isinstance(item, dict):
                continue
            try:
                pid = int(item.get("product_id", 0))
                qty = float(item.get("qty") or 1)
            except (TypeError, ValueError):
                continue
            if qty <= 0:
                continue
            tmpl = Template.browse(pid)
            if (
                tmpl.exists()
                and tmpl.sale_ok
                and tmpl.product_variant_id
                and (not tmpl.company_id or tmpl.company_id == account.company_id)
            ):
                order_lines.append((0, 0, {
                    "product_id": tmpl.product_variant_id.id,
                    "product_uom_qty": qty,
                }))

        if not order_lines:
            return self._json_response({"error": "No valid products"}, status=400)

        order = request.env["sale.order"].sudo().with_company(account.company_id.id).create({
            "partner_id": partner.id,
            "company_id": account.company_id.id,
            "order_line": order_lines,
        })

        pdf_sent = False
        if channel and payload.get("send_pdf"):
            pdf_sent = self._send_order_pdf(account, channel, order)

        return self._json_response({
            "status": "created",
            "order_id": order.id,
            "order_name": order.name,
            "amount_total": order.amount_total,
            "pdf_sent": pdf_sent,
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
        """Envía por WhatsApp el PDF de una cotización perteneciente al canal/contacto de la cuenta."""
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

        if not payload.get("force"):
            already = request.env["whatsapp.message"].sudo().search_count([
                ("wa_account_id", "=", account.id),
                ("mobile_number", "=", channel.whatsapp_number),
                ("msg_type", "=", "outbound"),
                ("media_type", "=", "document"),
                ("body", "=", f"Cotización {order.name}"),
                ("state", "in", ("sent", "delivered", "read")),
            ])
            if already:
                return self._json_response({"status": "already_sent", "pdf_sent": False})

        sent = self._send_order_pdf(account, channel, order)
        return self._json_response({"status": "sent" if sent else "failed", "pdf_sent": sent})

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
            return self._json_response({"error": "Módulo solar.sizing no instalado"}, status=400)

        vals = {
            "partner_id": partner.id,
            "calc_mode": "quick",
        }

        att = False
        if payload.get("attachment_id"):
            try:
                att_id = int(payload["attachment_id"])
            except (TypeError, ValueError):
                return self._json_response({"error": "Invalid attachment_id"}, status=400)
            # Prevención estricta de IDOR: el adjunto DEBE pertenecer a este discuss.channel
            att = request.env["ir.attachment"].sudo().search([
                ("id", "=", att_id),
                ("res_model", "=", "discuss.channel"),
                ("res_id", "=", channel.id),
            ], limit=1)
            if not att:
                return self._json_response({"error": "Attachment not found in channel"}, status=404)
        else:
            att = request.env["ir.attachment"].sudo().search(
                [("res_model", "=", "discuss.channel"), ("res_id", "=", channel.id)],
                order="id desc",
                limit=1,
            )

        if att and att.exists() and att.datas:
            vals["invoice_file"] = att.datas
            vals["invoice_file_name"] = att.name or "recibo.pdf"

        try:
            sizing = request.env["solar.sizing"].sudo().create(vals)
        except Exception as ex:
            _logger.error("Error creando solar.sizing desde n8n: %s", ex)
            return self._json_response({"error": str(ex)}, status=400)

        if vals.get("invoice_file") and hasattr(sizing, "action_analyze_invoice"):
            try:
                agent_user = (account.notify_user_ids[:1] or request.env.ref("base.user_admin").sudo()).sudo()
                channel.with_user(agent_user).sudo().with_context(whatsapp_n8n_reply=True).message_post(
                    body="Con gusto, ya recibí su factura de luz. Déjeme analizarla unos segundos para preparar su dimensionamiento y cotización.",
                    message_type="comment",
                    subtype_xmlid="mail.mt_comment",
                )
            except Exception as ex_ack:
                _logger.warning("No se pudo enviar acknowledge de sizing en canal %s: %s", channel.id, ex_ack)
            try:
                sizing.action_analyze_invoice()
            except Exception as ex:
                _logger.warning("Error analizando recibo en solar.sizing %s: %s", sizing.id, ex)

        yearly_kwh = getattr(sizing, "total_yearly_consumption", 0) or 0
        lines = getattr(sizing, "consumption_line_ids", False)
        months_detected = len(lines.filtered(lambda l: (getattr(l, "kwh", 0) or 0) > 0)) if lines else 0
        scan_ok = bool(yearly_kwh > 0 and months_detected >= 12)
        status = "created" if scan_ok else ("insufficient_history" if yearly_kwh > 0 else "scan_failed")
        order = False
        if scan_ok:
            if hasattr(sizing, "action_build_recommendation"):
                try:
                    sizing.action_build_recommendation()
                except Exception as ex_rec:
                    _logger.warning("Error armando recomendación en solar.sizing %s: %s", sizing.id, ex_rec)

            if hasattr(sizing, "action_generate_quotation"):
                try:
                    sizing.action_generate_quotation()
                    order = getattr(sizing, "sale_order_id", False) or getattr(sizing, "quotation_id", False)
                except Exception as ex_q:
                    _logger.warning("Error generando cotización en solar.sizing %s: %s", sizing.id, ex_q)

        avg_monthly = round(yearly_kwh / 12.0, 1) if yearly_kwh else 0
        kwp = getattr(sizing, "plant_size_installed_kwp", 0) or getattr(sizing, "plant_size_kwp", 0) or 0
        panels = getattr(sizing, "panel_count", 0) or getattr(sizing, "panel_count_suggested", 0) or 0
        gen_monthly = getattr(sizing, "generation_monthly_kwh", 0) or 0
        _logger.info(
            "n8n sizing %s: status=%s, months=%s, yearly_kwh=%s, kwp=%s, panels=%s, order=%s",
            sizing.name, status, months_detected, yearly_kwh, kwp, panels, order.name if order else None,
        )

        resp_data = {
            "status": status,
            "scan_ok": scan_ok,
            "months_detected": months_detected,
            "sizing_id": sizing.id,
            "sizing_name": sizing.name,
            "avg_monthly_kwh": avg_monthly,
            "total_yearly_kwh": yearly_kwh,
            "system_power_kwp": round(kwp, 2),
            "panel_count": panels,
            "generation_monthly_kwh": round(gen_monthly, 1),
            "order_id": order.id if order else False,
            "order_name": order.name if order else False,
            "amount_total": order.amount_total if order else 0,
        }
        if status == "insufficient_history":
            resp_data["message"] = (
                f"El recibo solo contiene {months_detected} meses de historial de consumo; "
                "se requieren 12 meses completos para emitir una cotización automática. "
                "No inventar cotización; derivar a un asesor técnico creando un Lead."
            )
        return self._json_response(resp_data)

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

        Partner = request.env["res.partner"].sudo()
        vals = {"name": name, "company_type": "person"}
        if email:
            vals["email"] = email
        if is_company and company_name:
            company_rec = Partner.search(
                [
                    ("name", "=ilike", company_name),
                    ("is_company", "=", True),
                    ("company_id", "in", [False, account.company_id.id]),
                ],
                limit=1,
            )
            if not company_rec:
                company_rec = Partner.create({
                    "name": company_name,
                    "company_type": "company",
                    "company_id": account.company_id.id,
                })
            vals["parent_id"] = company_rec.id

        partner.write(vals)
        return self._json_response({
            "status": "updated",
            "partner_id": partner.id,
            "partner_name": partner.name,
            "company_id": partner.parent_id.id if partner.parent_id else False,
        })

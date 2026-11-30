"""Buttons on the app's forms and on invoices, the Flick workspace, and the webhook Flick posts to."""

import hashlib
import hmac
import json
from urllib.parse import quote

import frappe
from frappe import _
from frappe.utils import add_days, cint, cstr, flt, now_datetime, time_diff_in_seconds

from flick_einvoicing import compat
from flick_einvoicing.einvoice import code_lists, codes, inbound, peppol_directory, reconcile, service, setup
from flick_einvoicing.einvoice import status as st
from flick_einvoicing.einvoice.payload import invoice_problems_with_links
from flick_einvoicing.einvoice.scope import settings_for, skip_reason
from flick_einvoicing.providers import get_client
from flick_einvoicing.providers.flick import ARTIFACTS

SUBMISSION = "E Invoice Submission"
SETTINGS = "E Invoicing Settings"
# Status updates are read every 5 minutes; a feed unread for half an hour means the scheduler stopped.
EVENTS_LATE_AFTER = 30 * 60
ATTENTION_ROWS = 5
BANNER_LINES = 6
# Roll-ups plus arrivals; subscribing to the granular types as well would notify twice.
WEBHOOK_EVENT_TYPES = ["document.completed", "document.failed", "document.received"]
INVOICE_DOCTYPES = ("Sales Invoice", "POS Invoice", "Purchase Invoice")


def _submission(name: str, permission: str = "write"):
	frappe.has_permission(SUBMISSION, permission, doc=name, throw=True)
	return frappe.get_doc(SUBMISSION, name)


def _settings(company: str):
	frappe.has_permission(SETTINGS, "write", doc=company, throw=True)
	settings = frappe.get_doc(SETTINGS, company)
	if not settings.base_url or not settings.participant_id:
		frappe.throw(_("Fill in the connection details for {0} first.").format(company))
	return settings


def _any_settings():
	"""Credentials to ask the Peppol network with: the user's company's, else any enabled."""
	company = frappe.defaults.get_user_default("Company")
	settings = settings_for(company) if company else None
	if settings and settings.enabled:
		return settings
	name = frappe.db.get_value(SETTINGS, {"enabled": 1}, "name")
	if not name:
		frappe.throw(_("Enable e-invoicing for a company first."))
	return frappe.get_doc(SETTINGS, name)


# Settings


@frappe.whitelist()
def test_connection(company: str) -> dict:
	settings = _settings(company)
	response = get_client(settings).list_participants()
	if not response.ok:
		frappe.throw(_("Flick answered {0}: {1}").format(response.status or "nothing", response.message))
	participants = (response.data or {}).get("participants") or []
	match = next((p for p in participants if p.get("id") == settings.participant_id), None)
	# Keep the company's own Peppol ID, which the supplier letter prints, in step with Flick.
	if match and match.get("peppol_id") and frappe.get_meta("Company").has_field("einvoice_peppol_id"):
		if not frappe.db.get_value("Company", company, "einvoice_peppol_id"):
			frappe.db.set_value("Company", company, "einvoice_peppol_id", match["peppol_id"])
	return {
		"participants": [
			{
				"id": p.get("id"),
				"name": p.get("registered_name"),
				"peppol_id": p.get("peppol_id"),
				"status": p.get("status"),
			}
			for p in participants
		],
		"participant_found": bool(match),
		"participant": match
		and {
			"name": match.get("registered_name"),
			"peppol_id": match.get("peppol_id"),
			"status": match.get("status"),
			"onboarding": match.get("onboarding"),
		},
	}


@frappe.whitelist()
def charge_reasons() -> list[dict]:
	"""The reason codes a document-level charge may carry, for the settings form's dropdowns."""
	return [
		{"value": code, "label": f"{code} - {name}", "description": description}
		for code, (name, description) in code_lists.codes(code_lists.CHARGE_REASONS).items()
	]


@frappe.whitelist()
def sync_events_now(company: str) -> int:
	settings = _settings(company)
	if not settings.enabled:
		frappe.throw(_("Enable e-invoicing for {0} first.").format(company))
	return service.sync_events(settings)


@frappe.whitelist()
def send_queued_now() -> None:
	frappe.only_for(("System Manager", "Accounts Manager"))
	frappe.enqueue(
		"flick_einvoicing.jobs.send_queued",
		queue="long",
		job_id="flick_einvoicing_send_queued",
		deduplicate=True,
		force=True,
	)


@frappe.whitelist()
def register_webhook(company: str) -> dict:
	settings = _settings(company)
	endpoint = f"{frappe.utils.get_url()}/api/method/flick_einvoicing.api.webhook?company={quote(company)}"
	if not endpoint.startswith("https://"):
		frappe.throw(_("Flick only posts to HTTPS. This site answers at {0}.").format(frappe.utils.get_url()))
	response = get_client(settings).create_webhook(
		name=f"ERPNext {frappe.local.site} {company}"[:100],
		endpoint=endpoint,
		event_types=WEBHOOK_EVENT_TYPES,
	)
	data = response.data if isinstance(response.data, dict) else {}
	if not response.ok or not data.get("secret"):
		frappe.throw(_("Flick did not register the webhook: {0}").format(response.message))
	# The secret is shown once: keep it now, encrypted.
	settings.webhook_subscription_id = data.get("uuid")
	settings.webhook_secret = data["secret"]
	settings.status_updates = "Webhook"
	settings.save()
	return {"subscription": data.get("uuid"), "endpoint": endpoint}


@frappe.whitelist()
def rotate_webhook_secret(company: str) -> None:
	settings = _settings(company)
	if not settings.webhook_subscription_id:
		frappe.throw(_("No webhook is registered."))
	response = get_client(settings).rotate_webhook_secret(settings.webhook_subscription_id)
	secret = (response.data or {}).get("secret") if isinstance(response.data, dict) else None
	if not response.ok or not secret:
		frappe.throw(_("Flick did not rotate the secret: {0}").format(response.message))
	settings.webhook_secret = secret
	settings.save()


@frappe.whitelist()
def remove_webhook(company: str) -> None:
	settings = _settings(company)
	if settings.webhook_subscription_id:
		response = get_client(settings).delete_webhook(settings.webhook_subscription_id)
		if not response.ok and response.status != 404:
			frappe.throw(_("Flick did not remove the webhook: {0}").format(response.message))
	settings.webhook_subscription_id = None
	settings.webhook_secret = None
	settings.status_updates = "Events Feed"
	settings.save()


@frappe.whitelist()
def webhook_deliveries(company: str) -> list:
	settings = _settings(company)
	if not settings.webhook_subscription_id:
		return []
	response = get_client(settings).webhook_deliveries(settings.webhook_subscription_id)
	if not response.ok:
		frappe.throw(_("Flick answered {0}: {1}").format(response.status or "nothing", response.message))
	data = response.data
	return (data.get("deliveries") if isinstance(data, dict) else data) or []


@frappe.whitelist(allow_guest=True, methods=["POST"])
def webhook(company: str):
	"""Flick's push. Trusted only once X-Flick-Signature (HMAC-SHA256 of the raw body under the
	subscription's secret) checks out."""
	settings = settings_for(company)
	secret = settings.get_password("webhook_secret", raise_exception=False) if settings else None
	raw = frappe.request.get_data() or b""
	signature = frappe.get_request_header("X-Flick-Signature") or ""
	expected = "sha256=" + hmac.new((secret or "").encode(), raw, hashlib.sha256).hexdigest()
	if not settings or not settings.enabled or not secret or not hmac.compare_digest(signature, expected):
		frappe.local.response.http_status_code = 401
		return {"ok": False}

	payload = json.loads(raw or b"{}")
	if payload.get("participant_id") not in (None, settings.participant_id):
		return {"ok": True, "ignored": True}

	frappe.set_user("Administrator")  # the signature, not a session, authenticates Flick
	try:
		service.apply_webhook(payload, settings)
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		frappe.log_error(title="E-invoice webhook failed")
		frappe.local.response.http_status_code = 500  # Flick retries; we are idempotent
		return {"ok": False}
	return {"ok": True}


# Submissions


@frappe.whitelist()
def retry(name: str) -> str:
	sub = _submission(name)
	if sub.docstatus != 0 or sub.status not in (st.REJECTED, st.ERROR, st.QUEUED):
		frappe.throw(_("Only drafts that were rejected or failed to send can be retried."))
	try:
		return service.send(name, manual=True)
	except service.AuthFailure as e:
		frappe.db.commit()  # keep the saved Error before reporting it
		frappe.throw(_("Flick refused the credential: {0}").format(e))


@frappe.whitelist()
def check_on_flick(name: str) -> str:
	sub = _submission(name)
	if sub.docstatus == 0:
		return service.reconcile(sub)
	service.refresh(sub)
	return sub.status


@frappe.whitelist()
def resubmit(name: str) -> str:
	return service.resubmit(_submission(name))


@frappe.whitelist()
def download(name: str, kind: str = "pdf"):
	"""Flick's PDF, the UBL, or any stored artifact (signed SBD, MLS receipts, the TDD)."""
	sub = _submission(name, "read")
	if kind not in ("pdf", "xml", *ARTIFACTS):
		frappe.throw(_("Unknown file: {0}").format(kind))
	if not sub.document_id:
		frappe.throw(_("Flick has not accepted this document yet."))
	response = get_client(settings_for(sub.company)).get_file(sub.document_id, kind, submission=sub.name)
	if not response.ok or response.content is None:
		frappe.throw(_("Flick has no {0} for this document yet: {1}").format(kind, response.message))
	extension = "pdf" if kind == "pdf" else "xml"
	frappe.local.response.filename = f"{sub.document_identifier}-{kind.lower()}.{extension}"
	frappe.local.response.filecontent = response.content
	frappe.local.response.type = "download"


# Invoices and parties


@frappe.whitelist()
def einvoicing_enabled(company: str) -> bool:
	"""For the invoice form, which marks the tax template required where it decides the VAT."""
	settings = settings_for(company)
	return bool(settings and settings.enabled)


@frappe.whitelist()
def check_invoice(doctype: str, name: str) -> dict:
	"""Run every check without submitting: ours, then Flick's full validation."""
	if doctype not in INVOICE_DOCTYPES:
		frappe.throw(_("Not an invoice: {0}").format(doctype))
	invoice = frappe.get_doc(doctype, name)
	invoice.check_permission("read")
	settings = settings_for(invoice.company)
	reason = skip_reason(invoice, settings)
	if reason:
		return {"skipped": reason}
	problems, links = invoice_problems_with_links(invoice, settings)
	if problems:
		return {"valid": False, "problems": problems, "links": _link_routes(links), "checked_by": "this app"}
	valid, issues = service.validate_with_flick(invoice, settings)
	result = {"valid": valid, "problems": issues, "checked_by": "Flick"}
	peppol = _buyer_peppol(invoice, settings)
	if peppol:
		result["peppol"] = peppol
	return result


def _link_routes(links: dict) -> dict:
	"""Problem text -> {label, route} for the record that fixes it."""
	return {
		text: {"label": _("Open {0} {1}").format(_(doctype), name), "route": ["Form", doctype, name]}
		for text, (doctype, name) in links.items()
	}


def _buyer_peppol(invoice, settings) -> dict | None:
	"""Whether the buyer's Peppol ID is registered on the network. Flick's validation reads
	the XML only, so a well-formed but wrong ID would otherwise surface after submit."""
	if invoice.doctype == "Purchase Invoice":
		return None  # self-billing: the supplier's ID is checked from the supplier form
	customer = frappe.db.get_value(
		"Customer", invoice.customer, ["einvoice_routing", "einvoice_peppol_id"], as_dict=True
	)
	if not customer or (customer.einvoice_routing or codes.ROUTING_PEPPOL) != codes.ROUTING_PEPPOL:
		return None
	peppol_id = (customer.einvoice_peppol_id or "").strip()
	if not peppol_id:
		return None
	pre_production = settings.environment != "Production"
	try:
		response = get_client(settings).lookup(peppol_id)
	except Exception:
		frappe.log_error(f"Peppol lookup for {peppol_id}")
		response = None
	if not response or not response.ok or not isinstance(response.data, dict):
		return {"identifier": peppol_id, "is_registered": None, "pre_production": pre_production}
	result = {
		"identifier": response.data.get("identifier") or peppol_id,
		"is_registered": bool(response.data.get("is_registered")),
		"participant_name": response.data.get("participant_name"),
		"pre_production": pre_production,
	}
	if not result["is_registered"]:
		result["directory"] = peppol_directory.lookup(peppol_id, settings)
	return result


@frappe.whitelist()
def invoice_banner(doctype: str, name: str) -> dict | None:
	"""The banner on an invoice: what e-invoicing will do with it, or did, and what it lacks."""
	if doctype not in INVOICE_DOCTYPES:
		frappe.throw(_("Not an invoice: {0}").format(doctype))
	invoice = frappe.get_doc(doctype, name)
	invoice.check_permission("read")
	try:
		return _invoice_banner(invoice)
	except Exception:
		# A banner must never get in the way of opening an invoice.
		frappe.log_error(f"E-invoice banner for {doctype} {name}")
		return None


def _invoice_banner(invoice) -> dict | None:
	if invoice.doctype == "Purchase Invoice" and invoice.get("einvoice_received"):
		return _received_banner(invoice)
	if invoice.doctype == "Purchase Invoice" and not (
		invoice.get("einvoice_submission")
		or invoice.get("einvoice_received")
		or frappe.get_cached_value("Supplier", invoice.supplier, "einvoice_self_billing")
	):
		return None  # an ordinary purchase: the supplier e-invoices it
	settings = settings_for(invoice.company)
	if not settings or not settings.enabled:
		uae = frappe.get_cached_value("Company", invoice.company, "country") == setup.UAE
		if not uae or not frappe.has_permission(SETTINGS, "write"):
			return None
		left = [step for step in setup.steps(invoice.company, settings) if not step["done"]]
		return {
			"color": "yellow",
			"title": _(
				"E-invoicing is not switched on for {0} yet, so this invoice will not be e-invoiced."
			).format(invoice.company),
			"lines": [_("Next setup step: {0}").format(left[0]["label"])] if left else [],
			"action": {
				"label": _("Open E Invoicing Settings"),
				"route": ["Form", SETTINGS, invoice.company] if settings else ["List", SETTINGS],
			},
		}
	if invoice.get("einvoice_submission"):
		return _submission_banner(invoice.einvoice_submission)
	reason = skip_reason(invoice, settings)
	if reason:
		return {"color": "blue", "title": _("E-invoicing not applicable: {0}").format(_(reason))}
	if invoice.docstatus != 0:
		return {"color": "blue", "title": _("Not e-invoiced: submitted before e-invoicing was switched on.")}
	problems, links = invoice_problems_with_links(invoice, settings)
	if problems:
		return {
			"links": _link_routes(links),
			"color": "orange",
			"title": _("Not ready to e-invoice: {0} to fix before submitting.").format(
				_("1 problem") if len(problems) == 1 else _("{0} problems").format(len(problems))
			),
			"lines": problems[:BANNER_LINES],
			"more": max(len(problems) - BANNER_LINES, 0),
		}
	when = (
		_("it is queued when you submit it and sent to Flick within {0} minutes").format(
			max(cint(settings.get("batch_interval")) or 10, 1)
		)
		if settings.submission_mode == "Batch"
		else _("it goes to Flick when you submit it")
	)
	if settings.get("validate_before_submit"):
		flick = _("This app's own checks pass. On submit, Flick validates it too and stops the submit if it finds a problem.")
	else:
		flick = _("This app's own checks pass. Flick validates it again when it is sent, after you submit.")
	lines = [
		flick,
		_("Check with Flick asks Flick for its answer now, before you submit. Nothing is filed or delivered."),
	]
	warnings = [w for w in (export_vat_warning(invoice, settings), advance_warning(invoice)) if w]
	if warnings:
		return {
			"color": "yellow",
			"title": _("Ready to e-invoice, but check: {0}").format(warnings[0]),
			"lines": warnings[1:] + lines,
			"action": {"label": _("Check with Flick"), "check": True},
		}
	return {
		"color": "green",
		"title": _("Ready to e-invoice: {0}.").format(when),
		"lines": lines,
		"action": {"label": _("Check with Flick"), "check": True},
	}


def advance_warning(invoice) -> str | None:
	"""An invoice settling an advance. Flick's guide (Advances and retention): "Issue a tax invoice
	for the advance at the time of receipt. The final invoice later covers only the remaining ...
	Leave invoice_totals.prepaid_amount off the final invoice"; the advance invoice number goes in
	document_references. A warning, never a block: without an advance tax invoice the full amount is
	right."""
	if invoice.doctype != "Sales Invoice" or invoice.get("is_return") or not flt(invoice.get("total_advance")):
		return None
	if any(cstr(row.document_identifier).strip() for row in invoice.get("einvoice_preceding_invoices") or []):
		return None
	return _(
		"an advance is allocated on it. If a tax invoice was already issued for that advance, Flick's guide "
		"(Advances and retention) says the final invoice covers only the remainder and names the advance "
		"invoice: list it under Preceding Invoices on the E-Invoicing tab. If no advance invoice was issued, "
		"the full amount is right."
	)


def export_vat_warning(invoice, settings) -> str | None:
	"""Exported goods are normally zero-rated; 5% on an export is usually the wrong tax template.
	A warning, never a block: some supplies to a buyer abroad do carry VAT."""
	if not invoice.get("einvoice_is_export"):
		return None
	from flick_einvoicing.einvoice.payload import build_payload

	lines = build_payload(invoice, settings).get("invoice_lines") or []
	standard = [str(number) for number, line in enumerate(lines, 1) if line.get("tax_category") == "S"]
	if not standard:
		return None
	return _(
		"it is marked as an export, yet {0} at 5% VAT. Exports are normally zero-rated; check the tax template."
	).format(_("line {0} is").format(standard[0]) if len(standard) == 1 else _("lines {0} are").format(", ".join(standard)))


def _submission_banner(name: str) -> dict | None:
	sub = frappe.db.get_value(
		SUBMISSION, name, ["status", "next_action", "validation_errors", "error_message"], as_dict=True
	)
	if not sub:
		return None
	color, title = {
		st.QUEUED: ("blue", _("E-invoice queued")),
		st.REJECTED: ("red", _("E-invoice refused by Flick")),
		st.ERROR: ("orange", _("E-invoice not sent yet")),
		st.CANCELLED: ("blue", _("E-invoice cancelled")),
		st.PROCESSING: ("yellow", _("E-invoice accepted by Flick")),
		st.COMPLETED: ("green", _("E-invoice completed")),
		st.FAILED: ("red", _("E-invoice failed")),
	}.get(sub.status, ("blue", _("E-invoice: {0}").format(sub.status)))
	details = {st.REJECTED: sub.validation_errors, st.ERROR: sub.error_message, st.FAILED: sub.error_message}
	details = details.get(sub.status) or ""
	details = [line.strip() for line in details.splitlines() if line.strip()]
	return {
		"color": color,
		"title": title,
		"lines": [sub.next_action, *details[:BANNER_LINES]] if sub.next_action else details[:BANNER_LINES],
		"more": max(len(details) - BANNER_LINES, 0),
		"action": {"label": _("Open submission"), "route": ["Form", SUBMISSION, name]},
	}


def _received_banner(invoice) -> dict | None:
	"""A purchase invoice made from a supplier's e-invoice: whether it still comes to the supplier's
	figures, what differs where it doesn't, and which lines still wait for our item."""
	if invoice.docstatus == 2:
		return None
	document = reconcile.document_of(invoice)
	if not document:
		return None
	identifier = frappe.db.get_value(inbound.RECEIVED, invoice.einvoice_received, "document_identifier")
	identifier = identifier or invoice.bill_no or invoice.einvoice_received
	found = reconcile.differences(invoice, document)
	result = reconcile.absorbed(invoice, document)
	draft = invoice.docstatus == 0
	precision = invoice.precision("grand_total")
	actions = []

	def money(value):
		return reconcile.money(value, precision)

	if not draft or reconcile.same(invoice.discount_amount, result.discount, invoice.precision("discount_amount")):
		made_of = reconcile.explain(invoice, result)
	else:
		made_of = [
			_(
				"Matching to the e-invoice would make the Additional Discount {0}: the rounding and the supplier's "
				"invoice-level allowances less charges, on the lines as they now stand."
			).format(money(result.discount))
		]
		actions.append({"label": _("Match to e-invoice"), "method": "flick_einvoicing.api.match_einvoice"})
	if draft and reconcile.vat_row_to_fix(invoice, document):
		actions.append({"label": _("Use the supplier's VAT"), "method": "flick_einvoicing.api.use_supplier_vat"})
	if not draft:
		actions.append({"label": _("Received e-invoice"), "route": ["Form", inbound.RECEIVED, invoice.einvoice_received]})
	actions.append({"label": _("How this works"), "guide": "receiving"})

	held = inbound._placeholders(invoice.company)
	waiting = [row for row in invoice.items if row.item_code in held] if draft else []
	if waiting:
		wait = (
			_(
				"Row {0} waits on {1} until you choose our item. Choosing it here keeps the supplier's price; "
				"elsewhere, ERPNext puts in our item's own price instead. Submitting remembers the choice "
				"for the supplier's next invoice."
			)
			if len(waiting) == 1
			else _(
				"Rows {0} wait on {1} until you choose our item. Choosing it here keeps the supplier's price; "
				"elsewhere, ERPNext puts in our item's own price instead. Submitting remembers the choices "
				"for the supplier's next invoice."
			)
		)
		found.insert(0, wait.format(", ".join(str(row.idx) for row in waiting), waiting[0].item_code))

	supplier = reconcile.figures(document)
	if supplier.total is None:
		amounts = _("net {0} {1}").format(money(supplier.net), invoice.currency)
	else:
		amounts = _("net {0}, VAT {1}, total {2} {3}").format(
			money(supplier.net), money(supplier.vat), money(supplier.total), invoice.currency
		)
	if not found:
		title = (
			_("Matches the supplier's e-invoice {0}: {1}.") if draft else _("Booked as the supplier's e-invoice {0} states it: {1}.")
		).format(identifier, amounts)
		return {"color": "green", "title": title, "lines": made_of, "actions": actions}
	differs = len(found) - len(waiting[:1])
	if not differs:
		title = _("Matches the supplier's e-invoice {0}: {1}. Choose our item for {2} before submitting.").format(
			identifier, amounts, _("1 line") if len(waiting) == 1 else _("{0} lines").format(len(waiting))
		)
	elif draft:
		title = _("{0} from the supplier's e-invoice {1}: review before submitting.").format(
			_("1 difference") if differs == 1 else _("{0} differences").format(differs), identifier
		)
	else:
		title = _("Booked with {0} from the supplier's e-invoice {1}.").format(
			_("1 difference") if differs == 1 else _("{0} differences").format(differs), identifier
		)
	lines = found + made_of
	return {
		"color": "orange" if draft else "blue",
		"title": title,
		"lines": lines[:BANNER_LINES],
		"more": max(len(lines) - BANNER_LINES, 0),
		"actions": actions,
	}


@frappe.whitelist()
def check_peppol(doctype: str, name: str) -> dict:
	if doctype not in ("Customer", "Supplier"):
		frappe.throw(_("Peppol IDs live on customers and suppliers."))
	party = frappe.get_doc(doctype, name)
	party.check_permission("read")
	peppol_id = (party.get("einvoice_peppol_id") or "").strip()
	if not peppol_id:
		frappe.throw(_("{0} has no Peppol ID.").format(name))
	settings = _any_settings()
	response = get_client(settings).lookup(peppol_id)
	if not response.ok:
		frappe.throw(_("Flick answered {0}: {1}").format(response.status or "nothing", response.message))
	result = response.data if isinstance(response.data, dict) else {}
	result["pre_production"] = settings.environment != "Production"
	if not result.get("is_registered"):
		result["directory"] = peppol_directory.lookup(peppol_id, settings)
	return result


# Received invoices


@frappe.whitelist()
def create_purchase_invoice(name: str) -> str:
	frappe.has_permission("E Invoice Received", "write", doc=name, throw=True)
	frappe.has_permission("Purchase Invoice", "create", throw=True)
	return inbound.create_purchase_invoice(name)


@frappe.whitelist()
def received_review(name: str) -> dict | None:
	"""The banner and the readable lines on a received e-invoice."""
	record = frappe.get_doc("E Invoice Received", name)
	record.check_permission("read")
	try:
		return inbound.review(record)
	except Exception:
		# A review must never get in the way of opening the record.
		frappe.log_error(f"E-invoice review for {name}")
		return None


@frappe.whitelist()
def supplier_prices(name: str) -> dict:
	"""The supplier's price for each line of a draft made from a received e-invoice, and the items
	that only hold a line: choosing our item on the form then keeps the supplier's price."""
	invoice = frappe.get_doc("Purchase Invoice", name)
	invoice.check_permission("read")
	lines = reconcile.document_of(invoice).get("invoice_lines") or []
	return {
		"prices": {number: reconcile.unit_rate(line) for number, line in enumerate(lines, 1)},
		"placeholders": sorted(inbound._placeholders(invoice.company)),
	}


def _received_draft(name: str):
	invoice = frappe.get_doc("Purchase Invoice", name)
	invoice.check_permission("write")
	if invoice.docstatus != 0 or not invoice.get("einvoice_received"):
		frappe.throw(_("Only a draft purchase invoice made from a received e-invoice can be matched to it."))
	return invoice


@frappe.whitelist(methods=["POST"])
def match_einvoice(name: str) -> None:
	"""Work the Additional Discount out again on the lines as they now stand, after a review."""
	invoice = _received_draft(name)
	reconcile.apply(invoice, reconcile.document_of(invoice))
	invoice.save()


@frappe.whitelist(methods=["POST"])
def use_supplier_vat(name: str) -> None:
	"""Charge the VAT the supplier's e-invoice states, where only rounding keeps ERPNext's apart."""
	invoice = _received_draft(name)
	reconcile.use_supplier_vat(invoice, reconcile.document_of(invoice))
	invoice.save()


@frappe.whitelist()
def ignore_received(name: str) -> None:
	frappe.has_permission("E Invoice Received", "write", doc=name, throw=True)
	record = frappe.get_doc("E Invoice Received", name)
	if record.purchase_invoice:
		frappe.throw(_("A purchase invoice was already made from it."))
	record.status = "Ignored"
	record.save()


# Setup and the Flick workspace


@frappe.whitelist()
def setup_overview(company: str | None = None) -> list[dict]:
	"""What each UAE company still needs, for the settings list and form."""
	frappe.has_permission(SETTINGS, "read", throw=True)
	return setup.overview(company)


@frappe.whitelist()
def dashboard(days: int = 30, company: str | None = None) -> dict:
	"""Figures for the Flick workspace. The companies and what needs attention are as of now;
	the rest counts the submissions made in the last `days` (0 for all time)."""
	frappe.has_permission(SUBMISSION, "read", throw=True)
	companies = setup.overview(details=frappe.has_permission(SETTINGS, "read"))
	for row in companies:
		# One latest row per company: Frappe v16 refuses SQL functions written as strings.
		latest = frappe.get_list(
			SUBMISSION,
			filters={"company": row["company"], "last_attempt": ("is", "set")},
			pluck="last_attempt",
			order_by="last_attempt desc",
			limit=1,
		)
		row["last_sent"] = latest[0] if latest else None
		synced = row.get("events_synced_at")
		row["updates_late"] = bool(
			row["enabled"]
			and row.get("status_updates") != "Webhook"
			and (not synced or time_diff_in_seconds(now_datetime(), synced) > EVENTS_LATE_AFTER)
		)

	attention = {"status": ("in", st.NEEDS_ATTENTION)}
	period = {"company": company} if company else {}
	if cint(days) > 0:
		period["creation"] = (">=", add_days(now_datetime(), -cint(days)))
	tracks = {"reporting": dict.fromkeys(st.TRACK_STAGES, 0), "delivery": dict.fromkeys(st.TRACK_STAGES, 0)}
	for row in frappe.get_list(
		SUBMISSION,
		filters={**period, "status": ("in", st.ACCEPTED)},
		fields=[
			"reporting_status",
			"reporting_settled",
			"exchange_status",
			"exchange_settled",
			compat.count(),
		],
		group_by="reporting_status, reporting_settled, exchange_status, exchange_settled",
	):
		tracks["reporting"][st.track_stage(row.reporting_status, row.reporting_settled)] += row.count
		tracks["delivery"][st.track_stage(row.exchange_status, row.exchange_settled)] += row.count

	return {
		"companies": companies,
		"attention": {
			"count": frappe.get_list(SUBMISSION, filters=attention, fields=[compat.count()])[0].count,
			"rows": frappe.get_list(
				SUBMISSION,
				filters=attention,
				fields=["name", "status", "invoice", "customer", "supplier", "next_action", "modified"],
				order_by="modified desc",
				limit_page_length=ATTENTION_ROWS,
			),
		},
		"statuses": dict(
			frappe.get_list(
				SUBMISSION, filters=period, fields=["status", compat.count()], group_by="status", as_list=True
			)
		),
		"tracks": tracks,
	}


TREATMENT_FIELDS = ("tax_category", "exemption_reason_code", "exemption_reason_text", "reverse_charge_item_type")
TEMPLATE_DOCTYPES = (
	"Item Tax Template",
	"Sales Taxes and Charges Template",
	"Purchase Taxes and Charges Template",
)


def _template_company(template_type: str, template: str) -> str:
	if template_type not in TEMPLATE_DOCTYPES:
		frappe.throw(_("{0} has no PINT-AE tax treatment.").format(template_type))
	frappe.has_permission(template_type, "read", template, throw=True)
	company = frappe.db.get_value(template_type, template, "company")
	if not company:
		frappe.throw(_("{0} {1} has no company.").format(template_type, template))
	return company


@frappe.whitelist()
def tax_treatment(template_type: str, template: str) -> dict:
	"""The PINT-AE treatment mapped to a VAT template, read from its company's E Invoicing Settings."""
	company = _template_company(template_type, template)
	out = {"company": company, "settings": bool(frappe.db.exists(SETTINGS, company)), "row": None}
	if out["settings"]:
		row = frappe.db.get_value(
			"E Invoicing Tax Treatment",
			{"parenttype": SETTINGS, "parent": company, "template_type": template_type, "template": template},
			TREATMENT_FIELDS,
			as_dict=True,
		)
		out["row"] = row
	return out


@frappe.whitelist(methods=["POST"])
def set_tax_treatment(template_type: str, template: str, values: str | dict) -> None:
	"""Add or update the template's row in Tax Treatments; the settings validate it as on their own form."""
	company = _template_company(template_type, template)
	values = frappe.parse_json(values) or {}
	if not frappe.db.exists(SETTINGS, company):
		frappe.throw(_("Create the E Invoicing Settings for {0} first.").format(company))
	frappe.has_permission(SETTINGS, "write", doc=company, throw=True)
	settings = frappe.get_doc(SETTINGS, company)
	row = next(
		(r for r in settings.tax_treatments if r.template_type == template_type and r.template == template),
		None,
	) or settings.append("tax_treatments", {"template_type": template_type, "template": template})
	for field in TREATMENT_FIELDS:
		row.set(field, values.get(field) or None)
	settings.save()


CHARGE_FIELDS = ("reason_code", "reason", "tax_category")
CHARGE_ACCOUNT_TYPES = ("Tax", "Chargeable", "Expenses Included In Valuation")


@frappe.whitelist()
def charge_account(account: str) -> dict:
	"""For the Account form: whether this account is mapped as a document-level charge."""
	frappe.has_permission("Account", "read", account, throw=True)
	acc = frappe.db.get_value("Account", account, ["company", "is_group", "account_type"], as_dict=True)
	if not acc or acc.is_group or not frappe.db.exists(SETTINGS, acc.company):
		return {"applies": False}
	row = frappe.db.get_value(
		"E Invoicing Charge Account",
		{"parenttype": SETTINGS, "parent": acc.company, "account": account},
		CHARGE_FIELDS,
		as_dict=True,
	)
	if not row and acc.account_type not in CHARGE_ACCOUNT_TYPES:
		return {"applies": False}
	return {"applies": True, "company": acc.company, "row": row}


@frappe.whitelist(methods=["POST"])
def set_charge_account(account: str, values: str | dict | None = None, remove: int = 0) -> None:
	"""Add, update or remove the account's row in Document-Level Charges."""
	frappe.has_permission("Account", "read", account, throw=True)
	company = frappe.db.get_value("Account", account, "company")
	if not company or not frappe.db.exists(SETTINGS, company):
		frappe.throw(_("Create the E Invoicing Settings for {0} first.").format(company))
	frappe.has_permission(SETTINGS, "write", doc=company, throw=True)
	settings = frappe.get_doc(SETTINGS, company)
	rows = [r for r in settings.charge_accounts if r.account == account]
	if cint(remove):
		for r in rows:
			settings.remove(r)
	else:
		values = frappe.parse_json(values) or {}
		row = rows[0] if rows else settings.append("charge_accounts", {"account": account})
		for field in CHARGE_FIELDS:
			row.set(field, values.get(field) or None)
	settings.save()


def _uom_code_lists() -> list[str]:
	return sorted(
		{
			s.uom_code_list
			for s in frappe.get_all(SETTINGS, filters={"enabled": 1}, fields=["uom_code_list"])
			if s.uom_code_list
		}
	)


@frappe.whitelist()
def uom_code(uom: str) -> dict:
	"""For the UOM form: the PINT-AE unit code e-invoices send for this UOM."""
	frappe.has_permission("UOM", "read", uom, throw=True)
	lists = _uom_code_lists()
	if not lists:
		return {"applies": False}
	from erpnext.edi.doctype.code_list.code_list import get_codes_for

	units = code_lists.codes(code_lists.UNITS)
	result = {"applies": True, "code_list": lists[0], "codes": []}
	for code_list in lists:
		for code in get_codes_for(code_list, "UOM", uom):
			result["codes"].append(
				{"code": code, "code_list": code_list, "valid": code in units, "name": (units.get(code) or [""])[0]}
			)
	return result


@frappe.whitelist()
def unit_codes(txt: str = "") -> list[dict]:
	"""PINT-AE unit codes matching txt, for the UOM form's picker."""
	txt = (txt or "").strip().lower()

	def rank(code: str, name: str) -> int | None:
		code, name = code.lower(), (name or "").lower()
		if not txt:
			return 9
		if txt == code or txt == name:
			return 0
		if code.startswith(txt) or name.startswith(txt):
			return 1
		if txt in code or txt in name:
			return 2
		return None

	found = []
	for code, (name, _description) in code_lists.codes(code_lists.UNITS).items():
		r = rank(code, name)
		if r is not None:
			found.append((r, len(name or ""), code, name))
	return [{"value": code, "label": f"{code} - {name}"} for _r, _n, code, name in sorted(found)[:50]]


@frappe.whitelist(methods=["POST"])
def set_uom_code(uom: str, code: str) -> None:
	"""Link the UOM to one PINT-AE unit code in each code list e-invoicing uses, unlinking any other."""
	frappe.has_permission("UOM", "read", uom, throw=True)
	frappe.has_permission("Common Code", "write", throw=True)
	code = (codes.code_of((code or "").strip()) or "").upper()
	units = code_lists.codes(code_lists.UNITS)
	if code not in units:
		frappe.throw(_("{0} is not a PINT-AE unit code.").format(code))
	lists = _uom_code_lists()
	if not lists:
		frappe.throw(_("Set the UOM Code List in E Invoicing Settings first."))
	for code_list in lists:
		for name in frappe.get_all(
			"Common Code",
			filters=[
				["code_list", "=", code_list],
				["Dynamic Link", "link_doctype", "=", "UOM"],
				["Dynamic Link", "link_name", "=", uom],
			],
			pluck="name",
		):
			doc = frappe.get_doc("Common Code", name)
			doc.applies_to = [r for r in doc.applies_to if not (r.link_doctype == "UOM" and r.link_name == uom)]
			doc.save()
		target = frappe.db.get_value("Common Code", {"code_list": code_list, "common_code": code})
		if target:
			doc = frappe.get_doc("Common Code", target)
		else:
			doc = frappe.get_doc(
				{"doctype": "Common Code", "code_list": code_list, "common_code": code, "title": units[code][0] or code}
			)
		doc.append("applies_to", {"link_doctype": "UOM", "link_name": uom})
		doc.save()

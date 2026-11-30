import frappe

from flick_einvoicing.einvoice.peppol_directory import DEFAULT_URL


def execute():
	"""Turn the public Peppol Directory check on for settings that existed before it."""
	frappe.db.sql(
		"""update `tabE Invoicing Settings`
		set check_public_directory = 1, peppol_directory_url = %s
		where ifnull(peppol_directory_url, '') = ''""",
		DEFAULT_URL,
	)

// "Check Peppol" and the e-invoice readiness line on Customer and Supplier. Loaded per doctype, registered once.
frappe.provide("flick_einvoicing");

// What the public Peppol Directory (live network) says about an ID Flick found unregistered.
flick_einvoicing.directory_line =
	flick_einvoicing.directory_line ||
	((r) => {
		const d = r && r.directory;
		if (!d) return "";
		const where = r.pre_production ? __("Pre-production checks Peppol's test network.") + " " : "";
		if (d.is_registered) {
			const name = d.participant_name ? ` ${__("as")} <b>${frappe.utils.escape_html(d.participant_name)}</b>` : "";
			return `<br><small>${where}${__("The public Peppol Directory lists it on the live network{0}.", [name])}</small>`;
		}
		return `<br><small>${where}${__("The public Peppol Directory does not list it either (not every participant is listed there).")}</small>`;
	});

if (!flick_einvoicing.party_form_registered) {
	flick_einvoicing.party_form_registered = true;

	// The line at the top of the form: ready, or what's missing before invoices to/for it will submit.
	const show_status = (frm) =>
		frappe.xcall("flick_einvoicing.readiness.party_status", { doctype: frm.doctype, name: frm.doc.name }).then((r) => {
			if (!r || !r.applies) return;
			if (r.missing.length) {
				// Each item links to what fixes it: the field on this form, or the address.
				const fixes = r.fixes || r.missing.map((label) => ({ label }));
				const list = fixes
					.map((f, i) =>
						f.field || f.address || f.new_address
							? `<a href="#" class="einvoice-fix" data-idx="${i}" style="text-decoration: underline">${frappe.utils.escape_html(f.label)}</a>`
							: frappe.utils.escape_html(f.label)
					)
					.join(", ");
				frm.dashboard.add_comment(`${__("Not ready to e-invoice, missing")}: ${list}`, "orange", true);
				frm.dashboard.wrapper.find("a.einvoice-fix").on("click", (e) => {
					e.preventDefault();
					const f = fixes[$(e.currentTarget).data("idx")];
					if (f.field) {
						frm.scroll_to_field(f.field);
					} else if (f.address) {
						frappe.set_route("Form", "Address", f.address);
					} else {
						frappe.dynamic_link = { doc: frm.doc, fieldname: "name", doctype: frm.doctype };
						frappe.new_doc("Address");
					}
				});
			} else {
				frm.dashboard.add_comment(__("Ready to e-invoice"), "green", true);
			}
		});

	const handlers = {
		refresh(frm) {
			if (!frm.is_new()) show_status(frm);
			if (frm.is_new() || !frm.doc.einvoice_peppol_id) return;
			frm.add_custom_button(
				__("Check Peppol"),
				() =>
					frappe
						.call({
							method: "flick_einvoicing.api.check_peppol",
							args: { doctype: frm.doctype, name: frm.doc.name },
							freeze: true,
						})
						.then(({ message: r }) => {
							const types = (r.supported_document_types || []).map((t) => frappe.utils.escape_html(t.name || t.id || t)).join(", ");
							let text = r.is_registered
								? __("{0} is registered on Peppol{1}.", [frappe.utils.escape_html(r.identifier), r.participant_name ? ` as ${frappe.utils.escape_html(r.participant_name)}` : ""])
								: __("{0} is not registered on Peppol.", [frappe.utils.escape_html(r.identifier || frm.doc.einvoice_peppol_id)]);
							if (types) text += `<br>${__("Receives")}: ${types}`;
							if (!r.is_registered) text += flick_einvoicing.directory_line(r);
							const live = !r.is_registered && r.directory && r.directory.is_registered;
							frappe.msgprint({ title: __("Peppol"), message: text, indicator: r.is_registered ? "green" : live ? "blue" : "orange" });
						}),
				__("E-Invoice")
			);
		},
	};

	frappe.ui.form.on("Customer", handlers);
	// One-time link the customer opens to send its e-invoicing master data. Each click makes a
	// new link and retires any earlier one that was not used.
	frappe.ui.form.on("Customer", {
		refresh(frm) {
			if (frm.is_new()) return;
			frm.add_custom_button(
				__("Data Collection Form"),
				() =>
					frappe
						.call({ method: "flick_einvoicing.data_form.create_request", args: { customer: frm.doc.name }, freeze: true })
						.then(({ message: r }) => {
							const d = new frappe.ui.Dialog({
								title: __("Customer Data Collection Form"),
								fields: [
									{ fieldtype: "Data", fieldname: "url", label: __("Link"), read_only: 1, default: r.url },
									{
										fieldtype: "HTML",
										options: `<p class="text-muted small">${__("Works once. Earlier unused links for this customer no longer work.")}${
											r.expires_on ? " " + __("Expires {0}.", [frappe.datetime.str_to_user(r.expires_on)]) : ""
										} <a href="/app/customer-data-request/${encodeURIComponent(r.name)}">${frappe.utils.escape_html(r.name)}</a></p>`,
									},
								],
								primary_action_label: __("Copy Link"),
								primary_action() {
									frappe.utils.copy_to_clipboard(r.url);
									d.hide();
								},
							});
							d.show();
						}),
				__("E-Invoice")
			);
		},
	});
	frappe.ui.form.on("Supplier", handlers);
}

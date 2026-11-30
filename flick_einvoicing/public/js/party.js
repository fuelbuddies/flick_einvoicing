// "Check Peppol" and the e-invoice readiness line on Customer and Supplier. Loaded per doctype, registered once.
frappe.provide("flick_einvoicing");

// A Peppol ID's lookup as a short table: Flick's answer for this environment's network,
// and the public Peppol Directory's for the live network when Flick found nothing.
flick_einvoicing.peppol_summary =
	flick_einvoicing.peppol_summary ||
	((r, fallback_id) => {
		const esc = frappe.utils.escape_html;
		const id = esc(r.identifier || fallback_id || "");
		const as = (name) => (name ? ` ${__("as")} <b>${esc(name)}</b>` : "");
		const yes = (t) => `<span class="text-success">&#10003; ${t}</span>`;
		const no = (t) => `<span class="text-warning">&#10007; ${t}</span>`;
		const rows = [];
		const flick_net = r.pre_production ? __("Test network") : __("Live network");
		const live = !r.is_registered && r.directory && r.directory.is_registered;
		if (r.is_registered === true) rows.push([flick_net, yes(__("Registered") + as(r.participant_name))]);
		else if (r.is_registered === false) rows.push([flick_net, no(__("Not registered"))]);
		else rows.push([flick_net, `<span class="text-muted">${__("Could not look it up")}</span>`]);
		if (r.directory && r.is_registered === false) {
			const d = r.directory;
			const label = r.pre_production ? __("Live network") : __("Peppol Directory");
			rows.push([label, d.is_registered ? yes(__("Registered") + as(d.participant_name)) : `<span class="text-muted">${__("Not listed in the Peppol Directory")}</span>`]);
		}
		const types = (r.supported_document_types || []).map((t) => esc(t.name || t.id || t)).join(", ");
		if (types) rows.push([__("Receives"), types]);
		let hint = "";
		if (live && r.pre_production)
			hint = __("The buyer is on Peppol. Pre-production only reaches test participants, so the test network not finding it is expected.");
		else if (r.is_registered === false) hint = __("Check the Peppol ID with the customer before submitting.");
		const table = rows
			.map(([k, v]) => `<tr><td class="text-muted" style="padding:4px 16px 4px 0;white-space:nowrap">${k}</td><td style="padding:4px 0">${v}</td></tr>`)
			.join("");
		return {
			html: `<div><b>${id}</b></div><table style="margin:6px 0 8px">${table}</table>${hint ? `<div class="text-muted small">${hint}</div>` : ""}`,
			indicator: r.is_registered ? "green" : live ? "blue" : "orange",
			warn: r.is_registered === false && !live,
		};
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
							const { html, indicator } = flick_einvoicing.peppol_summary(r, frm.doc.einvoice_peppol_id);
							frappe.msgprint({ title: __("Peppol"), message: html, indicator });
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

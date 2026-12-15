// Copyright (c) 2026, Runo and contributors
// For license information, please see license.txt

// `recording_url` is a Small Text field, which Desk does not draw as a link, so the form offers a button for it:
// "Listen in Runo" for the temporary link to the customer's page on Runo's portal (web.runo.in), "Open Recording"
// for a real audio URL (AWS S3, later). Either opens in a new tab; only http(s) URLs are offered.
frappe.ui.form.on("Runo Call Log", {
	refresh(frm) {
		const value = String(frm.doc.recording_url || "").trim();
		if (!/^https?:\/\//i.test(value)) return;

		let url;
		try {
			url = new URL(value);
		} catch (e) {
			return;
		}
		const label = url.hostname.toLowerCase() === "web.runo.in" ? __("Listen in Runo") : __("Open Recording");
		frm.add_custom_button(label, () => {
			window.open(url.href, "_blank", "noopener,noreferrer");
		});
	},
});

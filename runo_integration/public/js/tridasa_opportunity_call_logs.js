// The deal's "Call Logs" tab (between Other Charges and Receipt Details): every Runo call matched to this
// Tridasa Opportunity by phone number, newest first. The tab and its HTML field are Custom Fields shipped by
// runo_integration's fixtures; the data comes from `runo_integration.api.get_opportunity_call_logs`.
// Loaded the first time the tab is opened (and on Refresh), not on every form load.
// A call's `recording_url` is either real audio (played inline) or, until recordings are stored on AWS S3, a link
// to the customer's page on Runo's web portal (web.runo.in), which is opened in a new tab -- never fed to <audio>.

(function () {
	const TAB = "tab_call_logs";
	const FIELD = "call_logs_html";
	const METHOD = "runo_integration.api.get_opportunity_call_logs";

	const RUNO_PORTAL_HOST = "web.runo.in";

	const esc = (v) => frappe.utils.escape_html(v == null ? "" : String(v));

	/** The URL when it is http(s), else null -- nothing else goes into an href or src. */
	function web_url(value) {
		try {
			const url = new URL(String(value || "").trim());
			return url.protocol === "http:" || url.protocol === "https:" ? url : null;
		} catch (e) {
			return null;
		}
	}

	function recording_block(value) {
		const url = web_url(value);
		if (!url) return "";
		if (url.hostname.toLowerCase() === RUNO_PORTAL_HOST) {
			return `<a class="btn btn-xs btn-default" style="margin-top:10px" href="${esc(url.href)}"
				target="_blank" rel="noopener noreferrer">${esc(__("Listen in Runo"))} ↗</a>`;
		}
		return `<audio controls preload="none" style="width:100%;max-width:420px;height:36px;margin-top:10px"
			src="${esc(url.href)}"></audio>`;
	}

	function format_duration(seconds) {
		seconds = parseInt(seconds, 10) || 0;
		const h = Math.floor(seconds / 3600);
		const m = Math.floor((seconds % 3600) / 60);
		const s = seconds % 60;
		if (h) return `${h}h ${m}m ${s}s`;
		if (m) return `${m}m ${s}s`;
		return `${s}s`;
	}

	function call_type_badge(type) {
		const t = (type || "").toLowerCase();
		const known = {
			incoming: ["Incoming", "blue"],
			outgoing: ["Outgoing", "green"],
			missed: ["Missed", "red"],
		};
		const [label, colour] = known[t] || [type || "Unknown", "gray"];
		return `<span class="indicator-pill ${colour}">${esc(__(label))}</span>`;
	}

	function summary_block(row) {
		if (row.ai_summary) {
			return `<div style="white-space:pre-wrap;line-height:1.5">${esc(row.ai_summary)}</div>`;
		}
		const status = row.ai_summary_status || "Pending";
		const colour = { Pending: "orange", "Not Available": "gray", Failed: "red" }[status] || "gray";
		return `<span class="indicator-pill ${colour}">${esc(__("AI Summary"))}: ${esc(__(status))}</span>`;
	}

	function card(row) {
		const when = row.start_time ? frappe.datetime.str_to_user(row.start_time) : "—";
		const link = frappe.utils.get_form_link("Runo Call Log", row.name);
		const agent = row.called_by || row.sales_person || "—";
		const recording = recording_block(row.recording_url);
		const tag = row.tag
			? `<span class="indicator-pill gray" title="${esc(__("Tag"))}">${esc(row.tag)}</span>`
			: "";

		return `<div style="border:1px solid var(--border-color);border-radius:8px;padding:12px 14px;margin-bottom:10px">
			<div style="display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;justify-content:space-between">
				<div style="display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center">
					<span style="font-weight:600">${esc(when)}</span>
					${call_type_badge(row.call_type)}
					<span class="text-muted">${esc(__("Called By"))}: <span style="color:var(--text-color)">${esc(agent)}</span></span>
					<span class="text-muted">${esc(__("Duration"))}: <span style="color:var(--text-color)">${esc(format_duration(row.duration))}</span></span>
					${row.phone_number ? `<span class="text-muted">${esc(row.phone_number)}</span>` : ""}
					${tag}
				</div>
				<a href="${esc(link)}" class="runo-call-open" data-name="${esc(row.name)}">${esc(__("Open Call Log"))} →</a>
			</div>
			${recording}
			<div style="margin-top:10px">${summary_block(row)}</div>
		</div>`;
	}

	function render(frm, rows) {
		const field = frm.fields_dict[FIELD];
		if (!field) return;
		const n = rows.length;
		let h = `<div style="display:flex;justify-content:space-between;align-items:center;padding:4px 0 14px">
			<span style="font-weight:600;color:var(--text-muted)">${n} ${n === 1 ? __("Call Log") : __("Call Logs")}</span>
			<button class="btn btn-xs btn-default runo-call-refresh">${__("Refresh")}</button></div>`;
		if (!n) {
			h += `<div class="text-muted" style="padding:24px;text-align:center;border:1px dashed var(--border-color);border-radius:8px">${__("No call logs found for this opportunity.")}</div>`;
		} else {
			h += rows.map(card).join("");
		}
		field.$wrapper.html(h);
		field.$wrapper.find(".runo-call-refresh").on("click", () => load(frm));
		field.$wrapper.find(".runo-call-open").on("click", function (e) {
			if (e.ctrlKey || e.metaKey || e.shiftKey) return;   // let a new-tab click be a new tab
			e.preventDefault();
			frappe.set_route("Form", "Runo Call Log", this.dataset.name);
		});
	}

	function load(frm) {
		const field = frm.fields_dict[FIELD];
		if (!field) return;
		const name = frm.doc.name;
		frm.__runo_call_logs_loaded = name;
		field.$wrapper.html(`<div class="text-muted" style="padding:16px">${__("Loading call logs…")}</div>`);
		frappe
			.call({ method: METHOD, args: { opportunity: name } })
			.then((r) => {
				if (frm.doc.name !== name) return;   // the user moved to another deal meanwhile
				render(frm, r.message || []);
			})
			.catch(() => {
				frm.__runo_call_logs_loaded = null;
				field.$wrapper.html(`<div class="text-muted" style="padding:16px">${__("Could not load call logs.")}</div>`);
			});
	}

	frappe.ui.form.on("Tridasa Opportunity", {
		refresh(frm) {
			const field = frm.fields_dict[FIELD];
			if (!field) return;
			if (frm.is_new()) {
				field.$wrapper.html(`<div class="text-muted" style="padding:16px">${__("Save the record first.")}</div>`);
				return;
			}
			frm.__runo_call_logs_loaded = null;   // a refresh (save, reload) fetches again on the next open
			const $tab = frm.page.wrapper.find(`.form-tabs .nav-link[data-fieldname="${TAB}"]`);
			$tab.off(".runo").on("click.runo shown.bs.tab.runo", () => {
				if (frm.__runo_call_logs_loaded !== frm.doc.name) load(frm);
			});
			if ($tab.hasClass("active")) load(frm);
		},
	});
})();

import json
import frappe

no_cache = 1


def get_context(context):
    if frappe.session.user == "Guest":
        frappe.local.flags.redirect_location = "/login?redirect-to=/hr_command"
        raise frappe.Redirect

    app_name = __name__.split(".")[0]
    api_mod = frappe.get_module(f"{app_name}.api.hr_command")
    payload = api_mod.get_dashboard_payload()

    context.no_header = 1
    context.no_breadcrumbs = 1
    context.full_width = 1
    context.api_base = f"/api/method/{app_name}.api.hr_command"
    context.csrf_token = frappe.sessions.get_csrf_token()
    context.initial_data = (
        json.dumps(payload, default=str)
        .replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

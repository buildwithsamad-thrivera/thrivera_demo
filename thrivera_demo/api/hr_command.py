import datetime
import frappe
from frappe.utils import add_days, getdate, now_datetime, today

PALETTE = [
    "#4a45d1", "#0e8a72", "#6b5bb5", "#c2761f", "#2f7fc4", "#b84d6b",
    "#9a6a3a", "#4d8a3d", "#5a6472", "#c94f8e", "#7d6c56", "#3a3f4a",
]
METRO_HINTS = ("delhi", "mumbai", "kolkata", "chennai")


def _require_login():
    if frappe.session.user == "Guest":
        frappe.throw("Please log in to access the HR Command Center.", frappe.PermissionError)


def _has_col(dt, col):
    try:
        return frappe.db.has_column(dt, col)
    except Exception:
        return False


def _existing_fields(dt, fields):
    base = ("name", "creation", "modified", "owner", "docstatus")
    return [f for f in fields if f in base or _has_col(dt, f)]


def _slug(val):
    s = "".join(c.lower() if c.isalnum() else "_" for c in str(val or "unassigned")).strip("_")
    return s or "unassigned"


def _initials(name):
    parts = [p for p in str(name or "").split() if p]
    if not parts:
        return "NA"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def _ts_ms(dt_val):
    if not dt_val:
        return int(now_datetime().timestamp() * 1000)
    if isinstance(dt_val, datetime.datetime):
        return int(dt_val.timestamp() * 1000)
    if isinstance(dt_val, datetime.date):
        return int(datetime.datetime.combine(dt_val, datetime.time(9, 0)).timestamp() * 1000)
    try:
        return int(frappe.utils.get_datetime(dt_val).timestamp() * 1000)
    except Exception:
        return int(now_datetime().timestamp() * 1000)


def _get_company():
    comp = frappe.db.get_single_value("Global Defaults", "default_company")
    if not comp:
        comps = frappe.get_all("Company", pluck="name", limit=1)
        if not comps:
            frappe.throw("No Company found in this Frappe site.")
        comp = comps[0]
    return frappe.get_doc("Company", comp)


def _get_holidays(company_doc):
    hl_name = company_doc.default_holiday_list
    if not hl_name and frappe.db.exists("DocType", "Holiday List Assignment"):
        hl_name = frappe.db.get_value(
            "Holiday List Assignment",
            {"applicable_for": "Company", "assigned_to": company_doc.name, "docstatus": ["!=", 2]},
            "holiday_list",
            order_by="from_date desc",
        )
    if not hl_name:
        hl_name = frappe.db.get_value("Holiday List", {}, "name", order_by="creation desc")
    if not hl_name:
        return [], set()

    rows = frappe.get_all(
        "Holiday",
        filters={"parent": hl_name},
        fields=_existing_fields("Holiday", ["holiday_date", "description", "weekly_off"]),
        order_by="holiday_date asc",
    )
    holidays = []
    weekly_offs = set()
    for r in rows:
        d_str = str(r.holiday_date)
        if r.get("weekly_off"):
            weekly_offs.add(d_str)
        else:
            holidays.append({
                "date": d_str,
                "name": frappe.utils.strip_html(r.get("description") or "Public Holiday").strip() or "Public Holiday",
                "locations": "all",
            })
    return holidays, weekly_offs


def _build_attendance_snapshot(date_str, company_name, staff_ids, holiday_dates, weekly_off_dates):
    dt = getdate(date_str)
    is_weekend = dt.weekday() == 6 or date_str in weekly_off_dates
    is_holiday = date_str in holiday_dates

    att_rows = frappe.get_all(
        "Attendance",
        filters={"company": company_name, "attendance_date": date_str, "docstatus": 1},
        fields=_existing_fields("Attendance", ["employee", "status", "late_entry"]),
    )
    att_by_emp = {r.employee: r for r in att_rows}

    checkin_by_emp = {}
    if frappe.db.exists("DocType", "Employee Checkin"):
        checkins = frappe.get_all(
            "Employee Checkin",
            filters={
                "time": ["between", [f"{date_str} 00:00:00", f"{date_str} 23:59:59"]],
                "log_type": "IN",
            },
            fields=["employee", "time"],
            order_by="time asc",
        )
        for c in checkins:
            if c.employee not in checkin_by_emp and c.time:
                checkin_by_emp[c.employee] = frappe.utils.get_datetime(c.time).strftime("%H:%M")

    leave_emps = set(
        frappe.get_all(
            "Leave Application",
            filters={
                "company": company_name,
                "status": "Approved",
                "docstatus": 1,
                "from_date": ["<=", date_str],
                "to_date": [">=", date_str],
            },
            pluck="employee",
        )
    )

    counts = {
        "present": 0, "wfh": 0, "on_duty": 0, "late": 0,
        "half_day": 0, "leave": 0, "absent": 0, "holiday": 0, "weekly_off": 0,
    }
    rows = []
    for emp_id in staff_ids:
        rec = att_by_emp.get(emp_id)
        if rec:
            st_raw = rec.status
            if st_raw == "Present":
                st = "late" if rec.get("late_entry") else "present"
            elif st_raw == "Work From Home":
                st = "wfh"
            elif st_raw == "Half Day":
                st = "half_day"
            elif st_raw == "On Leave":
                st = "leave"
            else:
                st = "absent"
        elif emp_id in leave_emps:
            st = "leave"
        elif is_weekend:
            st = "weekly_off"
        elif is_holiday:
            st = "holiday"
        else:
            st = "absent"

        counts[st] += 1
        rows.append({
            "empId": emp_id,
            "status": st,
            "checkIn": checkin_by_emp.get(emp_id),
        })

    total = len(rows)
    expected = total - counts["weekly_off"] - counts["holiday"] - counts["leave"]
    attended = counts["present"] + counts["wfh"] + counts["on_duty"] + counts["late"] + counts["half_day"] * 0.5
    rate = (attended / expected * 100.0) if expected > 0 else 0.0

    return {
        "date": date_str,
        "rows": rows,
        "counts": counts,
        "total": total,
        "expected": expected,
        "attended": attended,
        "rate": round(rate, 2),
        "isWeekend": is_weekend,
    }


@frappe.whitelist()
def get_attendance_for_date(date=None):
    _require_login()
    comp = _get_company()
    date_str = str(getdate(date or today()))
    holidays, weekly_offs = _get_holidays(comp)
    holiday_dates = {h["date"] for h in holidays}
    staff_ids = frappe.get_all(
        "Employee",
        filters={"company": comp.name, "status": ["!=", "Left"]},
        pluck="name",
    )
    return _build_attendance_snapshot(date_str, comp.name, staff_ids, holiday_dates, weekly_offs)


@frappe.whitelist()
def get_dashboard_payload():
    _require_login()
    comp = _get_company()
    company_name = comp.name
    today_str = today()
    today_dt = getdate(today_str)

    # 1. Viewer & Company
    user_doc = frappe.get_doc("User", frappe.session.user)
    viewer_emp = frappe.db.get_value(
        "Employee", {"user_id": frappe.session.user}, ["employee_name", "designation"], as_dict=True
    )
    viewer_name = (viewer_emp.employee_name if viewer_emp else None) or user_doc.full_name or frappe.session.user
    viewer = {
        "name": viewer_name,
        "initials": _initials(viewer_name),
        "role": (viewer_emp.designation if viewer_emp and viewer_emp.designation else None) or "HR Administrator",
        "email": user_doc.email or frappe.session.user,
    }

    company_info = {
        "name": comp.company_name or comp.name,
        "legal": comp.company_name or comp.name,
        "short": comp.abbr or _initials(comp.name),
        "plan": "Frappe HR v16 Live",
        "industry": comp.get("domain") or "Enterprise HRMS",
        "hq": comp.country or "India",
    }

    # 2. Holidays
    holidays, weekly_offs = _get_holidays(comp)
    holiday_dates = {h["date"] for h in holidays}

    # 3. Departments
    dept_docs = frappe.get_all(
        "Department",
        filters={"company": company_name, "is_group": 0},
        fields=["name", "department_name"],
        order_by="department_name asc",
    )
    dept_list = []
    dept_key_map = {}
    for idx, d in enumerate(dept_docs):
        clean_name = d.department_name or d.name
        dept_list.append({
            "id": d.name,
            "name": clean_name,
            "color": PALETTE[idx % len(PALETTE)],
            "count": 0,
        })
        dept_key_map[d.name] = clean_name
    if "Unassigned" not in dept_key_map:
        dept_list.append({"id": "Unassigned", "name": "Unassigned", "color": "#8a8f98", "count": 0})
        dept_key_map["Unassigned"] = "Unassigned"

    # 4. Branches / Locations
    branches = frappe.get_all("Branch", pluck="name") or ["Head Office"]
    locations = []
    loc_ids = set()
    for b in branches:
        lid = _slug(b)
        if lid in loc_ids:
            continue
        loc_ids.add(lid)
        locations.append({
            "id": lid,
            "name": b,
            "state": comp.country or "India",
            "metro": any(m in b.lower() for m in METRO_HINTS),
        })
    if "head_office" not in loc_ids:
        locations.append({"id": "head_office", "name": "Head Office", "state": comp.country or "India", "metro": False})
        loc_ids.add("head_office")

    # 5. Employees + Real Salary
    emp_fields = _existing_fields("Employee", [
        "name", "first_name", "last_name", "employee_name", "department",
        "designation", "branch", "employment_type", "grade", "status",
        "date_of_joining", "relieving_date", "date_of_birth",
        "cell_number", "company_email", "personal_email", "user_id", "reports_to",
        "ctc", "final_confirmation_date", "resignation_letter_date",
    ])
    emp_docs = frappe.get_all("Employee", filters={"company": company_name}, fields=emp_fields, order_by="employee_name asc")
    emp_name_map = {
        e.name: (e.get("employee_name") or f"{e.get('first_name') or ''} {e.get('last_name') or ''}".strip() or e.name)
        for e in emp_docs
    }
    managers_set = {e.get("reports_to") for e in emp_docs if e.get("reports_to")}

    ssa_base = {}
    if frappe.db.exists("DocType", "Salary Structure Assignment"):
        for r in frappe.get_all(
            "Salary Structure Assignment",
            filters={"company": company_name, "docstatus": 1},
            fields=["employee", "base", "from_date"],
            order_by="from_date desc",
        ):
            if r.employee not in ssa_base and r.base:
                ssa_base[r.employee] = float(r.base)

    grade_pay = {}
    if frappe.db.exists("DocType", "Employee Grade") and _has_col("Employee Grade", "default_base_pay"):
        for g in frappe.get_all("Employee Grade", fields=["name", "default_base_pay"]):
            grade_pay[g.name] = float(g.default_base_pay or 0)

    latest_slip_by_emp = {}
    monthly_payroll_map = {}
    if frappe.db.exists("DocType", "Salary Slip"):
        slips = frappe.get_all(
            "Salary Slip",
            filters={"company": company_name, "docstatus": 1},
            fields=["name", "employee", "start_date", "end_date", "gross_pay", "net_pay", "total_deduction"],
            order_by="end_date desc",
        )
        for sl in slips:
            ym = str(sl.start_date)[:7]
            monthly_payroll_map[ym] = monthly_payroll_map.get(ym, 0.0) + float(sl.gross_pay or 0)
            if sl.employee not in latest_slip_by_emp:
                latest_slip_by_emp[sl.employee] = sl

    slip_details_by_parent = {}
    if latest_slip_by_emp:
        slip_names = [s.name for s in latest_slip_by_emp.values()]
        for sd in frappe.get_all(
            "Salary Detail",
            filters={"parent": ["in", slip_names]},
            fields=["parent", "parentfield", "salary_component", "amount"],
        ):
            slip_details_by_parent.setdefault(sd.parent, []).append(sd)

    on_leave_today = set(
        frappe.get_all(
            "Leave Application",
            filters={
                "company": company_name,
                "status": "Approved",
                "docstatus": 1,
                "from_date": ["<=", today_str],
                "to_date": [">=", today_str],
            },
            pluck="employee",
        )
    )

    employees_out = []
    for e in emp_docs:
        full_name = emp_name_map[e.name]
        dept_val = e.get("department")
        dept_id = dept_val if dept_val in dept_key_map else "Unassigned"
        if dept_val and dept_val not in dept_key_map:
            dept_id = dept_val
            dept_list.append({
                "id": dept_id,
                "name": dept_val.split(" - ")[0],
                "color": PALETTE[len(dept_list) % len(PALETTE)],
                "count": 0,
            })
            dept_key_map[dept_id] = dept_val.split(" - ")[0]

        branch_name = e.get("branch") or "Head Office"
        loc_id = _slug(branch_name)
        if loc_id not in loc_ids:
            locations.append({
                "id": loc_id, "name": branch_name, "state": comp.country or "India",
                "metro": any(m in branch_name.lower() for m in METRO_HINTS),
            })
            loc_ids.add(loc_id)

        if e.get("status") in ("Left", "Inactive", "Suspended"):
            ui_status = "Departed"
        elif e.name in on_leave_today:
            ui_status = "On Leave"
        elif e.get("resignation_letter_date"):
            ui_status = "Notice Period"
        else:
            conf = getdate(e.get("final_confirmation_date")) if e.get("final_confirmation_date") else None
            if (conf and conf > today_dt) or (e.get("employment_type") == "Probation"):
                ui_status = "Probation"
            else:
                ui_status = "Active"

        sl = latest_slip_by_emp.get(e.name)
        monthly_base = ssa_base.get(e.name) or (float(sl.gross_pay) if sl else 0.0) or grade_pay.get(e.get("grade") or "", 0.0)
        annual_ctc = float(e.get("ctc") or 0) or round(monthly_base * 12)

        slip_breakdown = None
        if sl:
            dets = slip_details_by_parent.get(sl.name, [])
            basic_amt = sum(float(d.amount or 0) for d in dets if d.parentfield == "earnings" and "basic" in (d.salary_component or "").lower())
            hra_amt = sum(float(d.amount or 0) for d in dets if d.parentfield == "earnings" and ("hra" in (d.salary_component or "").lower() or "house rent" in (d.salary_component or "").lower()))
            gross_amt = float(sl.gross_pay or 0)
            special_amt = max(0.0, gross_amt - basic_amt - hra_amt)
            pf_amt = sum(float(d.amount or 0) for d in dets if d.parentfield == "deductions" and ("provident" in (d.salary_component or "").lower() or d.salary_component == "PF" or "epf" in (d.salary_component or "").lower()))
            pt_amt = sum(float(d.amount or 0) for d in dets if d.parentfield == "deductions" and ("professional tax" in (d.salary_component or "").lower() or d.salary_component == "PT"))
            grat_amt = round(basic_amt * 0.0481)
            slip_breakdown = {
                "annualCTC": annual_ctc,
                "monthlyCTC": annual_ctc / 12.0,
                "gross": round(gross_amt),
                "basic": round(basic_amt),
                "hra": round(hra_amt),
                "special": round(special_amt),
                "epfEmployee": round(pf_amt),
                "epfEmployer": round(pf_amt),
                "pt": round(pt_amt),
                "gratuity": grat_amt,
                "net": round(float(sl.net_pay or 0)),
                "employerContrib": round(pf_amt + grat_amt),
            }

        dob = getdate(e.get("date_of_birth")) if e.get("date_of_birth") else None
        bday = dob.strftime("%m-%d") if dob else "01-01"
        join_iso = str(getdate(e.get("date_of_joining"))) if e.get("date_of_joining") else today_str
        exit_iso = str(getdate(e.get("relieving_date"))) if (ui_status == "Departed" and e.get("relieving_date")) else None

        employees_out.append({
            "id": e.name,
            "first": e.get("first_name") or full_name.split()[0],
            "last": e.get("last_name") or (full_name.split()[-1] if len(full_name.split()) > 1 else ""),
            "name": full_name,
            "initials": _initials(full_name),
            "dept": dept_id,
            "deptName": dept_key_map[dept_id],
            "title": e.get("designation") or "Employee",
            "level": 4 if e.name in managers_set else 2,
            "salary": annual_ctc,
            "isManager": e.name in managers_set,
            "joinDate": join_iso,
            "joinT": _ts_ms(getdate(join_iso)),
            "exitDate": exit_iso,
            "exitT": _ts_ms(getdate(exit_iso)) if exit_iso else None,
            "status": ui_status,
            "locationId": loc_id,
            "location": branch_name,
            "employmentType": e.get("employment_type") or "Full-time",
            "managerId": e.get("reports_to"),
            "managerName": emp_name_map.get(e.get("reports_to")) if e.get("reports_to") else None,
            "birthday": bday,
            "phone": e.get("cell_number") or "—",
            "email": e.get("company_email") or e.get("user_id") or e.get("personal_email") or "—",
            "_slip": slip_breakdown,
        })

    # 6. Attendance (Frappe v16 safe order_by)
    latest_att_date = frappe.db.get_value(
        "Attendance",
        {"company": company_name, "docstatus": 1},
        "attendance_date",
        order_by="attendance_date desc",
    )
    default_att_date = str(latest_att_date) if latest_att_date else today_str
    active_ids = [e["id"] for e in employees_out if e["status"] != "Departed"]

    attendance_by_date = {}
    attendance_trend = []
    anchor_dt = getdate(default_att_date)
    for offset in range(14, -1, -1):
        d = add_days(anchor_dt, -offset)
        d_str = str(d)
        if d.weekday() == 6 or d_str in weekly_offs:
            continue
        snap = _build_attendance_snapshot(d_str, company_name, active_ids, holiday_dates, weekly_offs)
        attendance_by_date[d_str] = snap
        if snap["expected"] > 0:
            attendance_trend.append({
                "date": d_str, "rate": snap["rate"], "counts": snap["counts"],
                "total": snap["total"], "expected": snap["expected"],
            })
    if today_str not in attendance_by_date:
        attendance_by_date[today_str] = _build_attendance_snapshot(today_str, company_name, active_ids, holiday_dates, weekly_offs)

    # 7. Requests
    requests_out = []
    leave_types = frappe.get_all("Leave Type", pluck="name", order_by="name asc") or ["Casual Leave", "Privilege Leave", "Sick Leave"]

    for la in frappe.get_all(
        "Leave Application",
        filters={"company": company_name},
        fields=_existing_fields("Leave Application", ["name", "employee", "leave_type", "from_date", "to_date", "total_leave_days", "status", "description", "creation", "docstatus"]),
        order_by="creation desc",
        limit=50,
    ):
        if la.docstatus == 2 or la.get("status") == "Rejected":
            st = "rejected"
        elif la.get("status") == "Approved" and la.docstatus == 1:
            st = "approved"
        else:
            st = "pending"
        requests_out.append({
            "id": la.name,
            "doctype": "Leave Application",
            "kind": "leave",
            "empId": la.get("employee"),
            "type": la.get("leave_type") or "Leave",
            "from": str(la.get("from_date") or today_str),
            "to": str(la.get("to_date") or today_str),
            "days": float(la.get("total_leave_days") or 1),
            "submittedAt": _ts_ms(la.creation),
            "status": st,
            "note": la.get("description") or "Leave request submitted in HRMS.",
            "priority": "normal",
        })

    if frappe.db.exists("DocType", "Expense Claim"):
        exp_claims = frappe.get_all(
            "Expense Claim",
            filters={"company": company_name},
            fields=_existing_fields("Expense Claim", ["name", "employee", "total_claimed_amount", "approval_status", "remark", "creation", "docstatus"]),
            order_by="creation desc",
            limit=30,
        )
        exp_cat_map = {}
        if exp_claims:
            for row in frappe.get_all(
                "Expense Claim Detail",
                filters={"parent": ["in", [c.name for c in exp_claims]]},
                fields=_existing_fields("Expense Claim Detail", ["parent", "expense_type", "description"]),
            ):
                if row.parent not in exp_cat_map:
                    exp_cat_map[row.parent] = (row.get("expense_type"), row.get("description"))
        for ec in exp_claims:
            if ec.docstatus == 2 or ec.get("approval_status") == "Rejected":
                st = "rejected"
            elif ec.get("approval_status") == "Approved" and ec.docstatus == 1:
                st = "approved"
            else:
                st = "pending"
            cat, desc = exp_cat_map.get(ec.name, ("Expense Claim", ""))
            requests_out.append({
                "id": ec.name,
                "doctype": "Expense Claim",
                "kind": "expense",
                "empId": ec.get("employee"),
                "category": cat or "Expense",
                "amount": float(ec.get("total_claimed_amount") or 0),
                "submittedAt": _ts_ms(ec.creation),
                "status": st,
                "note": ec.get("remark") or desc or "Reimbursement claim.",
            })

    if frappe.db.exists("DocType", "Bank Details Change Request"):
        bd_fields = _existing_fields("Bank Details Change Request", ["name", "employee", "bank_name", "new_bank_name", "bank_ac_no", "new_bank_ac_no", "creation", "docstatus"])
        for bd in frappe.get_all("Bank Details Change Request", fields=bd_fields, order_by="creation desc", limit=15):
            st = "approved" if bd.docstatus == 1 else ("rejected" if bd.docstatus == 2 else "pending")
            bname = bd.get("new_bank_name") or bd.get("bank_name") or "Bank"
            bac = str(bd.get("new_bank_ac_no") or bd.get("bank_ac_no") or "")
            requests_out.append({
                "id": bd.name,
                "doctype": "Bank Details Change Request",
                "kind": "datafix",
                "empId": bd.get("employee"),
                "field": "Bank Account Details",
                "oldValue": "Existing Bank Record",
                "newValue": f"{bname} · ••••{bac[-4:]}" if bac else bname,
                "submittedAt": _ts_ms(bd.creation),
                "status": st,
                "note": "Employee self-service bank account update request.",
            })

    if frappe.db.exists("DocType", "Travel Request"):
        tr_fields = _existing_fields("Travel Request", ["name", "employee", "purpose_of_travel", "travel_type", "creation", "docstatus"])
        for tr in frappe.get_all("Travel Request", filters={"company": company_name}, fields=tr_fields, order_by="creation desc", limit=15):
            st = "approved" if tr.docstatus == 1 else ("rejected" if tr.docstatus == 2 else "pending")
            requests_out.append({
                "id": tr.name,
                "doctype": "Travel Request",
                "kind": "training",
                "empId": tr.get("employee"),
                "course": f"{tr.get('travel_type') or 'Domestic'} Travel — {tr.get('purpose_of_travel') or 'Business Trip'}",
                "cost": 0,
                "submittedAt": _ts_ms(tr.creation),
                "status": st,
                "note": "Submitted via Travel Request.",
            })

    requests_out.sort(key=lambda r: r["submittedAt"], reverse=True)

    # 8. Recruitment Pipeline
    positions_out = []
    if frappe.db.exists("DocType", "Job Opening"):
        jo_fields = _existing_fields("Job Opening", ["name", "job_title", "designation", "department", "status", "creation", "lower_range", "upper_range", "location"])
        openings = frappe.get_all("Job Opening", filters={"company": company_name}, fields=jo_fields, order_by="creation desc")
        applicants = frappe.get_all("Job Applicant", fields=_existing_fields("Job Applicant", ["name", "applicant_name", "job_title", "status", "source"])) if frappe.db.exists("DocType", "Job Applicant") else []
        interviews = frappe.get_all("Interview", fields=_existing_fields("Interview", ["job_applicant", "status"])) if frappe.db.exists("DocType", "Interview") else []
        offers = frappe.get_all("Job Offer", filters={"company": company_name, "docstatus": ["!=", 2]}, fields=["job_applicant", "status"]) if frappe.db.exists("DocType", "Job Offer") else []

        iv_by_app = {}
        for iv in interviews:
            iv_by_app.setdefault(iv.get("job_applicant"), []).append(iv.get("status"))
        offer_apps = {o.get("job_applicant") for o in offers}

        for jo in openings:
            if jo.get("status") == "Closed":
                continue
            dept_id = jo.get("department") if jo.get("department") in dept_key_map else "Unassigned"
            apps = [a for a in applicants if a.get("job_title") == jo.name]
            stages = {"Sourcing": 0, "Screening": 0, "Technical Interview": 0, "HR Interview": 0, "Offer Released": 0}
            sources = []
            for a in apps:
                if a.get("source"):
                    sources.append(a.get("source"))
                if a.name in offer_apps or a.get("status") == "Accepted":
                    stages["Offer Released"] += 1
                elif a.name in iv_by_app:
                    if "Cleared" in iv_by_app[a.name]:
                        stages["HR Interview"] += 1
                    else:
                        stages["Technical Interview"] += 1
                elif a.get("status") in ("Replied", "Hold"):
                    stages["Screening"] += 1
                else:
                    stages["Sourcing"] += 1

            days_open = max(1, (today_dt - getdate(jo.creation)).days)
            target_days = 45
            dept_mgr = next((e for e in employees_out if e["dept"] == dept_id and e["isManager"]), None)
            positions_out.append({
                "id": jo.name,
                "title": jo.get("job_title") or jo.get("designation") or jo.name,
                "dept": dept_id,
                "deptName": dept_key_map[dept_id],
                "managerId": dept_mgr["id"] if dept_mgr else None,
                "managerName": dept_mgr["name"] if dept_mgr else viewer["name"],
                "openedDate": str(getdate(jo.creation)),
                "daysOpen": days_open,
                "targetDays": target_days,
                "status": "Overdue" if days_open > target_days else "Open",
                "employmentType": "Full-time",
                "location": jo.get("location") or company_info["hq"],
                "locationId": _slug(jo.get("location") or "head_office"),
                "ctcMin": float(jo.get("lower_range") or 800000),
                "ctcMax": float(jo.get("upper_range") or 1600000),
                "stages": stages,
                "candidates": sum(stages.values()),
                "source": sources[0] if sources else "Direct",
            })

    # 9. Training Events
    trainings_out = []
    if frappe.db.exists("DocType", "Training Event"):
        for te in frappe.get_all(
            "Training Event",
            filters={"company": company_name},
            fields=_existing_fields("Training Event", ["name", "event_name", "start_time", "location"]),
            order_by="start_time asc",
            limit=15,
        ):
            enrolled = frappe.db.count("Training Event Employee", {"parent": te.name}) if frappe.db.exists("DocType", "Training Event Employee") else 0
            trainings_out.append({
                "title": te.get("event_name") or te.name,
                "date": str(getdate(te.get("start_time"))) if te.get("start_time") else today_str,
                "meta": f"{enrolled} enrolled · {te.get('location') or 'TBD'}",
            })

    # 10. Compliance
    active_cnt = max(1, len(active_ids))
    with_ssa = len(ssa_base)
    with_bank = frappe.db.count("Employee", {"company": company_name, "status": "Active", "bank_ac_no": ["is", "set"]}) if _has_col("Employee", "bank_ac_no") else 0
    with_hl = frappe.db.count("Employee", {"company": company_name, "status": "Active", "holiday_list": ["is", "set"]}) if _has_col("Employee", "holiday_list") else 0
    open_grievances = frappe.db.count("Employee Grievance", {"status": "Open"}) if frappe.db.exists("DocType", "Employee Grievance") else 0
    hr_dept_id = next((d["id"] for d in dept_list if "hr" in d["name"].lower() or "human" in d["name"].lower()), dept_list[0]["id"])
    fin_dept_id = next((d["id"] for d in dept_list if "fin" in d["name"].lower() or "acc" in d["name"].lower()), dept_list[0]["id"])

    compliance_out = [
        {
            "id": "CMP-PAY-01",
            "name": f"Salary Structure Assignments ({with_ssa}/{active_cnt} active staff)",
            "category": "Payroll",
            "ownerDept": fin_dept_id,
            "ownerName": dept_key_map[fin_dept_id],
            "dueDate": str(add_days(today_dt, 5)),
            "dueDays": 5,
            "status": "Completed" if with_ssa >= active_cnt else "In progress",
            "completion": min(100, round(with_ssa / active_cnt * 100)),
        },
        {
            "id": "CMP-BNK-02",
            "name": f"Employee Bank Accounts Verified ({with_bank}/{active_cnt} active staff)",
            "category": "EPF / Bank",
            "ownerDept": fin_dept_id,
            "ownerName": dept_key_map[fin_dept_id],
            "dueDate": str(add_days(today_dt, 7)),
            "dueDays": 7,
            "status": "Completed" if with_bank >= active_cnt else "Action Required",
            "completion": min(100, round(with_bank / active_cnt * 100)),
        },
        {
            "id": "CMP-HOL-03",
            "name": f"Holiday List Coverage ({with_hl}/{active_cnt} active staff)",
            "category": "HR Policy",
            "ownerDept": hr_dept_id,
            "ownerName": dept_key_map[hr_dept_id],
            "dueDate": str(add_days(today_dt, 10)),
            "dueDays": 10,
            "status": "Completed" if with_hl >= active_cnt else "In progress",
            "completion": min(100, round(with_hl / active_cnt * 100)),
        },
        {
            "id": "CMP-GRV-04",
            "name": f"Open Employee Grievances ({open_grievances} open)",
            "category": "POSH / HR",
            "ownerDept": hr_dept_id,
            "ownerName": dept_key_map[hr_dept_id],
            "dueDate": str(add_days(today_dt, 3 if open_grievances else 25)),
            "dueDays": 3 if open_grievances else 25,
            "status": "Action Required" if open_grievances else "Completed",
            "completion": 40 if open_grievances else 100,
        },
    ]

    for dt_name, cat in (("TDS Return", "TDS"), ("TDS Challan", "TDS"), ("Form 16", "TDS")):
        if frappe.db.exists("DocType", dt_name):
            for rec in frappe.get_all(dt_name, fields=["name", "creation", "docstatus"], limit=5):
                compliance_out.append({
                    "id": rec.name,
                    "name": f"{dt_name} — {rec.name}",
                    "category": cat,
                    "ownerDept": fin_dept_id,
                    "ownerName": dept_key_map[fin_dept_id],
                    "dueDate": str(add_days(today_dt, 14)),
                    "dueDays": 14,
                    "status": "Completed" if rec.docstatus == 1 else "In progress",
                    "completion": 100 if rec.docstatus == 1 else 50,
                })

    # 11. Activity & Notifications
    activity_out = []
    for e in sorted(employees_out, key=lambda x: x["joinT"], reverse=True)[:4]:
        activity_out.append({
            "id": f"ACT-J-{e['id']}",
            "type": "hire",
            "tone": "success",
            "text": f"<b>{frappe.utils.escape_html(e['name'])}</b> joined {frappe.utils.escape_html(e['deptName'])} as {frappe.utils.escape_html(e['title'])}",
            "ts": e["joinT"],
        })
    for r in requests_out[:5]:
        emp_nm = emp_name_map.get(r["empId"], "Employee")
        activity_out.append({
            "id": f"ACT-R-{r['id']}",
            "type": "leave" if r["kind"] == "leave" else "doc",
            "tone": "warn" if r["status"] == "pending" else ("success" if r["status"] == "approved" else "danger"),
            "text": f"<b>{frappe.utils.escape_html(emp_nm)}</b> · {frappe.utils.escape_html(r['doctype'])} ({frappe.utils.escape_html(r['status'])})",
            "ts": r["submittedAt"],
        })
    activity_out.sort(key=lambda x: x["ts"], reverse=True)

    pending_total = sum(1 for r in requests_out if r["status"] == "pending")
    overdue_pos = sum(1 for p in positions_out if p["status"] == "Overdue")
    notifications_out = []
    if pending_total:
        notifications_out.append({
            "id": "LIVE-N1",
            "title": f"{pending_total} pending requests awaiting approval",
            "body": "Leave applications, expense claims, and ESS updates are queued.",
            "ts": _ts_ms(now_datetime()),
            "unread": True,
            "route": "approvals",
        })
    if overdue_pos:
        notifications_out.append({
            "id": "LIVE-N2",
            "title": f"{overdue_pos} open positions exceed 45-day target",
            "body": "Review recruitment pipeline and interview stages.",
            "ts": _ts_ms(now_datetime()) - 3600000,
            "unread": True,
            "route": "recruitment",
        })
    if open_grievances:
        notifications_out.append({
            "id": "LIVE-N3",
            "title": f"{open_grievances} open employee grievance(s)",
            "body": "Requires HR follow-up in Statutory Compliance.",
            "ts": _ts_ms(now_datetime()) - 7200000,
            "unread": True,
            "route": "compliance",
        })

    return {
        "today": today_str,
        "defaultAttendanceDate": default_att_date,
        "company": company_info,
        "viewer": viewer,
        "departments": dept_list,
        "locations": locations,
        "holidays": holidays,
        "weeklyOffs": list(weekly_offs),
        "leaveTypes": leave_types,
        "employees": employees_out,
        "requests": requests_out,
        "positions": positions_out,
        "compliance": compliance_out,
        "trainings": trainings_out,
        "activity": activity_out,
        "notifications": notifications_out,
        "attendanceByDate": attendance_by_date,
        "attendanceTrend": attendance_trend,
        "monthlyPayroll": monthly_payroll_map,
    }


@frappe.whitelist()
def decide_request(doctype, name, decision, reason=""):
    _require_login()
    if decision not in ("approved", "rejected"):
        frappe.throw("Invalid decision.")
    if not frappe.db.exists(doctype, name):
        frappe.throw(f"{doctype} {name} not found.")

    doc = frappe.get_doc(doctype, name)
    if doctype == "Leave Application":
        doc.status = "Approved" if decision == "approved" else "Rejected"
        if not doc.leave_approver:
            doc.leave_approver = frappe.session.user
        if reason:
            doc.add_comment("Comment", f"Decision ({doc.status}): {reason}")
        doc.save(ignore_permissions=True)
        if doc.docstatus == 0:
            doc.submit()
    elif doctype == "Expense Claim":
        doc.approval_status = "Approved" if decision == "approved" else "Rejected"
        if decision == "approved":
            for row in doc.expenses:
                if not row.sanctioned_amount:
                    row.sanctioned_amount = row.amount
        if reason:
            doc.add_comment("Comment", f"Decision ({doc.approval_status}): {reason}")
        doc.save(ignore_permissions=True)
        if decision == "approved" and doc.docstatus == 0:
            doc.submit()
    else:
        if reason:
            doc.add_comment("Comment", f"Decision ({decision}): {reason}")
        if decision == "approved" and doc.meta.is_submittable and doc.docstatus == 0:
            doc.submit()
        elif decision == "rejected":
            if doc.meta.has_field("status"):
                doc.db_set("status", "Rejected")
            if doc.docstatus == 1:
                doc.cancel()

    frappe.db.commit()
    return {"ok": True, "doctype": doctype, "name": name, "decision": decision}


@frappe.whitelist()
def create_leave_request(employee, leave_type, from_date, to_date, description=""):
    _require_login()
    comp = _get_company()
    approver = frappe.db.get_value("Employee", employee, "leave_approver") or frappe.session.user
    doc = frappe.get_doc({
        "doctype": "Leave Application",
        "employee": employee,
        "leave_type": leave_type,
        "from_date": from_date,
        "to_date": to_date,
        "status": "Open",
        "leave_approver": approver,
        "company": comp.name,
        "description": description or "Submitted from HR Command Center",
    })
    doc.insert(ignore_permissions=True)
    frappe.db.commit()
    return {"ok": True, "name": doc.name, "days": float(doc.total_leave_days or 1)}

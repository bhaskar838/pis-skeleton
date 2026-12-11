"""People/HR domain (SPEC §6.3): staff, their departments and roles, attendance and pay.

Employees are pseudonymous by default (§8.6): the loader replaces their personal fields, attributes and source keys
with keyed pseudonyms and keys their IDs (ADR-0069); attendance and pay rows point at an employee by ID only, and pay
is aggregated by default.
"""

from __future__ import annotations

import datetime as dt
import decimal as dec
from typing import Annotated, Literal
from uuid import UUID

from dcs_cbm import model as m
from dcs_cbm.model import CoreEntity, Domain, EntityKind, Pii

DIM, FACT = EntityKind.DIMENSION, EntityKind.FACT


@m.entity(
    "department",
    domain=Domain.PEOPLE,
    kind=DIM,
    label="Department",
    description="A team or department of the business.",
    synonyms=("department", "dept", "team", "division", "vibhag"),
)
class Department(CoreEntity):
    name: Annotated[
        str | None,
        m.text(
            "The department's name.",
            synonyms=("department", "dept", "department name", "team"),
            needed=True,
            required=True,
        ),
    ] = None
    code: Annotated[
        str | None, m.text("The department's code.", synonyms=("dept code", "department code", "cost centre"))
    ] = None
    parent_department_id: Annotated[
        UUID | None, m.ref("department", "The department it belongs to.", synonyms=("parent department",))
    ] = None
    location_id: Annotated[UUID | None, m.ref("location", "Where the department works.")] = None
    head_employee_id: Annotated[
        UUID | None, m.ref("employee", "The department's head.", synonyms=("head", "hod", "department head"))
    ] = None


@m.entity(
    "role",
    domain=Domain.PEOPLE,
    kind=DIM,
    label="Role",
    description="A job role or position: what someone is employed as.",
    synonyms=("role", "designation", "position", "post", "grade"),
)
class Role(CoreEntity):
    name: Annotated[
        str | None,
        m.text(
            "The role's name.",
            synonyms=("designation", "role", "position", "job title", "post"),
            needed=True,
            required=True,
        ),
    ] = None
    code: Annotated[str | None, m.text("The role's code.", synonyms=("role code", "designation code"))] = None
    department_id: Annotated[UUID | None, m.ref("department", "The department the role sits in.")] = None
    grade: Annotated[str | None, m.text("Grade, band or level.", synonyms=("grade", "band", "level"))] = None


@m.entity(
    "employee",
    domain=Domain.PEOPLE,
    kind=DIM,
    label="Employee",
    description=(
        "Someone the business employs or engages: staff, trainers, contractors. Pseudonymous by default (§8.6): "
        "names and IDs are replaced by keyed pseudonyms when loaded."
    ),
    synonyms=("employee", "staff", "trainer", "worker", "karmachari", "team member", "executive"),
)
class Employee(CoreEntity):
    employee_code: Annotated[
        str | None,
        m.text(
            "The employee's ID or staff number.",
            synonyms=("employee id", "emp id", "emp code", "staff id", "employee no", "staff no", "emp no"),
            pii=Pii.PII,
            needed=True,
        ),
    ] = None
    full_name: Annotated[
        str | None,
        m.text(
            "The employee's name.",
            synonyms=("employee name", "staff name", "name", "trainer name", "emp name"),
            pii=Pii.PII,
            semantic="person_name",
        ),
    ] = None
    email: Annotated[
        str | None,
        m.text(
            "Work e-mail address.",
            synonyms=("work email", "official email", "email", "email id"),
            pii=Pii.PII,
            semantic="email",
        ),
    ] = None
    phone_e164: Annotated[
        str | None,
        m.text(
            "Phone number in E.164 form.",
            synonyms=("phone", "mobile", "mobile no", "contact no"),
            pii=Pii.PII,
            semantic="phone",
        ),
    ] = None
    department_id: Annotated[UUID | None, m.ref("department", "The employee's department.", needed=True)] = (
        None
    )
    role_id: Annotated[UUID | None, m.ref("role", "The employee's role.", needed=True)] = None
    manager_employee_id: Annotated[
        UUID | None,
        m.ref("employee", "The employee's manager.", synonyms=("manager", "reporting to", "reports to")),
    ] = None
    location_id: Annotated[
        UUID | None,
        m.ref("location", "Where the employee works.", synonyms=("branch", "work location", "base")),
    ] = None
    employment_type: Annotated[
        Literal["full_time", "part_time", "contract", "intern", "consultant", "other"] | None,
        m.enum(
            "The kind of employment.",
            synonyms=("employment type", "contract type", "type", "engagement"),
            needed=True,
        ),
    ] = None
    status: Annotated[
        Literal["active", "on_leave", "notice", "left", "other"] | None,
        m.enum("Where the employment stands.", synonyms=("status", "employee status"), needed=True),
    ] = None
    hired_on: Annotated[
        dt.date | None,
        m.date(
            "First day of employment.",
            synonyms=("date of joining", "doj", "joining date", "hire date", "start date"),
            needed=True,
        ),
    ] = None
    left_on: Annotated[
        dt.date | None,
        m.date(
            "Last day of employment.",
            synonyms=("date of leaving", "dol", "exit date", "last working day", "relieving date"),
        ),
    ] = None
    country_code: Annotated[str | None, m.country("Country of employment.", synonyms=("country",))] = None


@m.entity(
    "employment_event",
    domain=Domain.PEOPLE,
    kind=FACT,
    label="Employment event",
    description="A change in someone's employment: hired, promoted, transferred, a pay change, left.",
    synonyms=("employment event", "hr event", "promotion", "transfer", "increment", "exit"),
)
class EmploymentEvent(CoreEntity):
    employee_id: Annotated[UUID | None, m.ref("employee", "The employee.", needed=True, required=True)] = None
    event_type: Annotated[
        Literal["hired", "promoted", "transferred", "pay_change", "role_change", "left", "rehired", "other"]
        | None,
        m.enum("What changed.", synonyms=("event", "event type", "action", "change"), needed=True),
    ] = None
    occurred_on: Annotated[
        dt.date | None,
        m.date("When it took effect.", synonyms=("effective date", "date", "event date"), needed=True),
    ] = None
    from_role_id: Annotated[UUID | None, m.ref("role", "The role before the change.")] = None
    to_role_id: Annotated[UUID | None, m.ref("role", "The role after the change.")] = None
    from_department_id: Annotated[UUID | None, m.ref("department", "The department before the change.")] = (
        None
    )
    to_department_id: Annotated[UUID | None, m.ref("department", "The department after the change.")] = None
    reason: Annotated[str | None, m.text("Why it happened.", synonyms=("reason", "remarks", "comment"))] = (
        None
    )


@m.entity(
    "attendance_daily",
    domain=Domain.PEOPLE,
    kind=FACT,
    label="Daily attendance",
    description="One employee's attendance on one day.",
    synonyms=("attendance", "muster", "timesheet", "hajri", "punch"),
)
class AttendanceDaily(CoreEntity):
    employee_id: Annotated[UUID | None, m.ref("employee", "The employee.", needed=True, required=True)] = None
    date: Annotated[
        dt.date | None,
        m.date("The day.", synonyms=("date", "attendance date", "day"), needed=True, required=True),
    ] = None
    status: Annotated[
        Literal["present", "absent", "half_day", "leave", "holiday", "week_off", "other"] | None,
        m.enum("Present, absent, on leave ...", synonyms=("status", "attendance", "p/a"), needed=True),
    ] = None
    check_in_at: Annotated[
        dt.datetime | None, m.timestamp("First check-in.", synonyms=("in time", "check in", "punch in"))
    ] = None
    check_out_at: Annotated[
        dt.datetime | None, m.timestamp("Last check-out.", synonyms=("out time", "check out", "punch out"))
    ] = None
    hours_worked: Annotated[
        dec.Decimal | None,
        m.decimal(
            "Hours worked that day.",
            precision=6,
            scale=2,
            synonyms=("hours", "working hours", "hours worked"),
        ),
    ] = None
    location_id: Annotated[UUID | None, m.ref("location", "Where the employee worked that day.")] = None


@m.entity(
    "payroll_run",
    domain=Domain.PEOPLE,
    kind=FACT,
    label="Payroll run",
    description="One pay run: the period it covers and its totals.",
    synonyms=("payroll", "pay run", "salary run", "payroll summary", "salary sheet"),
)
class PayrollRun(CoreEntity):
    period_start: Annotated[
        dt.date | None,
        m.date(
            "First day the run pays for.", synonyms=("from", "period from", "pay period start"), needed=True
        ),
    ] = None
    period_end: Annotated[
        dt.date | None,
        m.date(
            "Last day the run pays for.", synonyms=("to", "period to", "pay period end", "month"), needed=True
        ),
    ] = None
    paid_on: Annotated[
        dt.date | None, m.date("The day pay went out.", synonyms=("pay date", "paid on", "payment date"))
    ] = None
    status: Annotated[
        Literal["draft", "approved", "paid", "other"] | None,
        m.enum("Where the run stands.", synonyms=("status",)),
    ] = None
    headcount: Annotated[
        int | None,
        m.integer("Employees paid in the run.", synonyms=("employees", "headcount", "staff count")),
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amounts.", synonyms=("currency",))] = None
    gross_minor: Annotated[
        int | None,
        m.money(
            "Gross pay, in minor units.",
            synonyms=("gross", "gross pay", "gross salary", "total earnings"),
            needed=True,
        ),
    ] = None
    deductions_minor: Annotated[
        int | None, m.money("Deductions, in minor units.", synonyms=("deductions", "total deductions"))
    ] = None
    net_minor: Annotated[
        int | None,
        m.money(
            "Net pay, in minor units.", synonyms=("net", "net pay", "take home", "net salary"), needed=True
        ),
    ] = None
    employer_cost_minor: Annotated[
        int | None,
        m.money(
            "What the run cost the employer, contributions included, in minor units.",
            synonyms=("employer cost", "employer contributions", "total cost"),
        ),
    ] = None


@m.entity(
    "payroll_line",
    domain=Domain.PEOPLE,
    kind=FACT,
    label="Payroll line",
    description=(
        "One component of pay in a pay run: for one employee, or for a department when pay is aggregated "
        "(the default, §8.6)."
    ),
    synonyms=("payroll line", "pay slip", "salary component", "pay head"),
)
class PayrollLine(CoreEntity):
    payroll_run_id: Annotated[UUID | None, m.ref("payroll_run", "The pay run.", needed=True)] = None
    employee_id: Annotated[
        UUID | None, m.ref("employee", "The employee; empty when the line is a department's total.")
    ] = None
    department_id: Annotated[UUID | None, m.ref("department", "The department.")] = None
    component: Annotated[
        str | None,
        m.text(
            "The pay component: basic, HRA, PF, TDS, bonus ...",
            synonyms=("component", "pay head", "earning", "deduction", "head", "salary head"),
            needed=True,
        ),
    ] = None
    kind: Annotated[
        Literal["earning", "deduction", "employer_contribution", "reimbursement", "other"] | None,
        m.enum("Earning, deduction or employer contribution.", synonyms=("type", "kind")),
    ] = None
    headcount: Annotated[
        int | None, m.integer("Employees in an aggregated line.", synonyms=("employees", "headcount"))
    ] = None
    currency: Annotated[str | None, m.currency("Currency of the amount.", synonyms=("currency",))] = None
    amount_minor: Annotated[
        int | None,
        m.money("The amount, in minor units.", synonyms=("amount", "value", "rs", "amt"), needed=True),
    ] = None

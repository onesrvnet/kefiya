# -*- coding: utf-8 -*-
# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

"""The FinTS import of a Kefiya Login, shared by both controllers.

One Kefiya Login is one online banking access, which often has several
accounts, e.g. a current account and a savings account. An import fetches
the login's main account (Account IBAN) and, with Import All Accounts, the
other accounts as well, all in the same bank dialog, so one TAN covers them.
"""

import json
import re

import frappe
from frappe import _
from frappe.utils import getdate
from frappe.utils.file_manager import save_file

from .fints_controller import FetchFailed, fetch_fints_statement
from .import_bank_transaction import ImportBankTransaction, flatten_transactions, transaction_date


class NoAccountChosen(frappe.ValidationError):
    """The login has no account to import yet."""


def compact_iban(iban):
    return re.sub(r"\s+", "", iban or "").upper()


def login_ibans(kefiya_login):
    """The IBANs the bank returned for the login, as stored in its iban_list."""
    try:
        entries = json.loads(kefiya_login.iban_list or "[]")
    except (TypeError, ValueError):
        return []

    ibans = []
    for entry in entries if isinstance(entries, list) else []:
        # older versions stored the accounts as dicts
        iban = entry.get("iban") if isinstance(entry, dict) else entry
        if iban and isinstance(iban, str):
            ibans.append(iban)
    return ibans


def company_bank_accounts_by_iban(company):
    """The company's enabled Bank Accounts by compact IBAN."""
    accounts = frappe.get_all(
        "Bank Account",
        filters={
            "is_company_account": 1,
            "company": company,
            "disabled": 0,
            "iban": ["is", "set"],
        },
        fields=["name", "iban"],
        order_by="creation asc",
    )
    by_iban = {}
    for account in accounts:
        by_iban.setdefault(compact_iban(account.iban), account.name)
    return by_iban


def get_import_accounts(kefiya_login):
    """The accounts an import of the login fetches, main account first.

    The main account (Account IBAN) goes into the login's Bank Account. With
    Import All Accounts, each other account the bank returned for the login
    goes into the company Bank Account with the same IBAN. An account without
    such a Bank Account has bank_account None, and the import skips it.

    :return: list of frappe._dict(iban, bank_account, main)
    """
    main_iban = kefiya_login.get("account_iban")
    if not main_iban:
        # e.g. cleared after a failed connection: load the accounts again first
        return []

    accounts = [frappe._dict(
        iban=main_iban, bank_account=kefiya_login.get("bank_account"), main=True
    )]

    if kefiya_login.get("import_all_accounts"):
        by_iban = company_bank_accounts_by_iban(kefiya_login.get("company"))
        seen = {compact_iban(main_iban)}
        for iban in login_ibans(kefiya_login):
            if compact_iban(iban) in seen:
                continue
            seen.add(compact_iban(iban))
            accounts.append(frappe._dict(
                iban=iban, bank_account=by_iban.get(compact_iban(iban)), main=False
            ))

    return accounts


def imported_period(statements, with_pending):
    """The first and the last date of the import; the scheduled import goes on from the last.

    The last date is where the account furthest behind has its last booked
    transaction, e.g. Commerzbank books a Girokonto only up to its last
    statement while a Tagesgeld account may be booked up to yesterday. And it
    is no later than the oldest pending transaction: the next import has to
    fetch its booking, which takes it over.

    :param statements: (account, statement) pairs, as fetched
    :return: (start_date, end_date), both None without booked transactions
    """
    def dates(transactions):
        return sorted(
            getdate(transaction_date(t)) for t in flatten_transactions(transactions) if transaction_date(t)
        )

    starts, ends, pending = [], [], []
    for _account, statement in statements:
        booked = dates(statement.booked)
        if booked:
            starts.append(booked[0])
            ends.append(booked[-1])
        if with_pending:
            pending += dates(statement.pending)

    if not ends:
        return None, None
    return min(starts), min(ends + pending)


def run_import(controller, kefiya_import):
    """Fetch the accounts of the controller's login and create Bank Transactions.

    :param controller: A logged in FinTSController of either kind
    :param kefiya_import: Name of the Kefiya Import, which is submitted
    :return: dict with the booked "transactions", the "pending" ones (not
        imported) and the new Bank Transactions as "payments"
    """
    interactive = controller.interactive
    kefiya_login = controller.kefiya_login
    interactive.show_progress_realtime(_("Start transaction import"), 40, reload=False)
    curr_doc = frappe.get_doc("Kefiya Import", kefiya_import)

    accounts = get_import_accounts(kefiya_login)
    if not accounts:
        frappe.throw(
            _(
                "No account is chosen for Kefiya Login {0} yet. Load the"
                " accounts and choose one, then import again."
            ).format(frappe.bold(kefiya_login.name)),
            exc=NoAccountChosen,
            title=_("No Account Chosen"),
        )

    # First talk to the bank for every account, then import: a refusal of
    # the main account then leaves nothing half imported.
    statements = []
    for account in accounts:
        statement = fetch_account(controller, account, curr_doc)
        if statement is not None:
            statements.append((account, statement))

    with_pending = import_pending_transactions(kefiya_login)
    booked, pending, importers = [], [], []
    for account, statement in statements:
        booked += flatten_transactions(statement.booked)
        pending += flatten_transactions(statement.pending)
        importer = ImportBankTransaction(
            kefiya_login, interactive, bank_account=account.bank_account
        )
        importer.import_statement(
            statement.booked,
            statement.pending if with_pending else None,
            curr_doc.from_date,
            curr_doc.to_date,
        )
        importers.append(importer)

    new_bank_transactions = [bt for i in importers for bt in i.bank_transactions]
    if new_bank_transactions or any(i.booked_pending or i.dropped_pending for i in importers):
        # Save the Bank Transactions
        frappe.db.commit()

    if booked or pending:
        attach_bank_data(kefiya_import, statements)

    start_date, end_date = imported_period(statements, with_pending)
    if end_date:
        curr_doc.start_date = start_date
        curr_doc.end_date = end_date

    report(importers, booked, pending, with_pending)

    curr_doc.submit()
    interactive.show_progress_realtime(
        _("Bank Transaction import completed"), 100, reload=False
    )

    return {
        "transactions": booked,
        "pending": pending,
        "payments": new_bank_transactions,
    }


def import_pending_transactions(kefiya_login):
    """Whether the login imports pending transactions; on unless switched off."""
    value = kefiya_login.get("import_pending_transactions")
    return True if value is None else bool(value)


def report(importers, booked, pending, with_pending):
    """Tell the user what the import did."""
    new_bank_transactions = [bt for i in importers for bt in i.bank_transactions]
    new_pending = sum(len(i.new_pending) for i in importers)
    booked_pending = sum(len(i.booked_pending) for i in importers)
    dropped_pending = sum(len(i.dropped_pending) for i in importers)
    kept_pending = [name for i in importers for name in i.kept_pending]
    failed = sum(i.failed for i in importers)

    if not (booked or pending):
        frappe.msgprint(_("No transaction found"))
    elif new_bank_transactions:
        frappe.msgprint(_("Found a total of '{0}' payments").format(len(new_bank_transactions)))
    elif not (failed or booked_pending or dropped_pending):
        frappe.msgprint(_("No new payments found"))

    if new_pending:
        frappe.msgprint(
            _(
                "{0} of them are pending: the bank has not booked them yet. They"
                " are marked Pending at Bank and updated once the bank books them."
            ).format(new_pending),
            indicator="blue",
        )
    if booked_pending:
        frappe.msgprint(
            _("The bank has booked {0} pending transactions; they are updated.").format(booked_pending),
            indicator="blue",
        )
    if dropped_pending:
        frappe.msgprint(
            _("{0} pending transactions are no longer reported by the bank and were removed.").format(
                dropped_pending
            ),
            indicator="orange",
        )
    if kept_pending:
        frappe.msgprint(
            _(
                "The bank no longer reports these pending transactions, but they"
                " are reconciled, so they were kept. Please check them: {0}"
            ).format(", ".join(
                # relative: get_link_to_form uses the site's host_name
                '<a href="/desk/bank-transaction/{0}">{0}</a>'.format(n) for n in kept_pending
            )),
            indicator="orange",
        )
    if pending and not with_pending:
        frappe.msgprint(
            _(
                "{0} transactions are pending: the bank has not booked them yet."
                " This login does not import pending transactions."
            ).format(len(pending)),
            indicator="blue",
        )
    if failed:
        frappe.msgprint(
            _("{0} transactions could not be imported. The reasons are in the Error Log.").format(failed),
            indicator="orange",
        )


def fetch_account(controller, account, curr_doc):
    """Fetch one account of the import.

    The main account must work. Another account is skipped with a message,
    so that it can't stop the import of the main account.

    :return: What fetch_fints_statement returns, or None for a skipped account
    """
    if not account.bank_account:
        if account.main:
            frappe.throw(
                _("Set the Bank Account of Kefiya Login {0}, then import again.").format(
                    frappe.bold(controller.kefiya_login.name)
                ),
                exc=NoAccountChosen,
                title=_("No Bank Account"),
            )
        frappe.msgprint(
            _(
                "Account {0} was not imported: no enabled company Bank Account"
                " of {1} has this IBAN."
            ).format(frappe.bold(account.iban), frappe.bold(controller.kefiya_login.company)),
            indicator="orange",
        )
        return None

    sepa_account = controller.get_fints_account_by_iban(account.iban)
    if not sepa_account:
        message = _(
            "The bank did not return the account {0} for Kefiya Login {1}."
            " Load the accounts again."
        ).format(frappe.bold(account.iban), frappe.bold(controller.kefiya_login.name))
        if account.main:
            frappe.throw(message, exc=NoAccountChosen, title=_("Account Not Found"))
        frappe.msgprint(message, indicator="orange")
        return None

    try:
        return fetch_fints_statement(
            controller.fints_connection, sepa_account, curr_doc.from_date, curr_doc.to_date
        )
    except Exception as e:
        if account.main:
            raise
        # A clear message (frappe.throw) is already on its way to the user
        if not isinstance(e, frappe.ValidationError):
            frappe.log_error(title=_("Kefiya: Could not fetch account {0}").format(account.iban))
            frappe.msgprint(
                _("Account {0} could not be fetched: {1}").format(
                    frappe.bold(account.iban), frappe.utils.escape_html(str(e))
                ),
                indicator="orange",
            )
        return None


def attach_bank_data(kefiya_import, statements):
    """Attach what the bank sent, per account, to the import."""
    content = {
        "accounts": [
            {
                "iban": account.iban,
                "bank_account": account.bank_account,
                "booked": statement.booked,
                "pending": statement.pending,
                "bank_responses": statement.get("bank_responses") or [],
            }
            for account, statement in statements
        ]
    }
    try:
        save_file(
            kefiya_import + ".json",
            json.dumps(content, ensure_ascii=False, indent=1).encode("utf8"),
            "Kefiya Import",
            kefiya_import,
            folder="Home/Attachments/FinTS",
            decode=False,
            is_private=1,
            df=None,
        )
    except Exception:
        frappe.log_error(title=_("Kefiya: Failed to attach the bank data to {0}").format(kefiya_import))
        frappe.throw(_("Failed to attach file"))


def import_or_explain(controller, kefiya_import):
    """run_import, with unexpected errors explained and logged."""
    try:
        return run_import(controller, kefiya_import)
    except (FetchFailed, frappe.ValidationError):
        # Already a clear message for the user; don't wrap it
        raise
    except Exception as e:
        frappe.log_error(title=_("Kefiya: Import {0} failed").format(kefiya_import))
        frappe.throw(_("Error parsing transactions<br>{0}").format(frappe.utils.escape_html(str(e))))

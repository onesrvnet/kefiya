# coding=utf-8
from __future__ import unicode_literals

import collections
import hashlib
import re

import frappe
from frappe import _
from frappe.utils import flt, getdate, is_valid_iban

# MT940 debit/credit marks, as mt-940 parses them into "status": a reversal
# of a credit (storno) takes the money out again, a reversal of a debit
# brings it back.
DIRECTION_BY_STATUS = {"c": "c", "d": "d", "rc": "d", "rd": "c"}

# How far apart the dates of a pending transaction and its booking may be
PENDING_MATCH_DAYS = 10


def make_transaction_id(date, amount, applicant_name, posting_text, purpose):
    """Return the id stored as reference_number to skip already imported MT940 transactions."""
    uniquestr = "{0},{1},{2},{3},{4}".format(
        date,
        amount,
        applicant_name,
        posting_text,
        purpose
    )
    return hashlib.md5(uniquestr.encode()).hexdigest()


def split_counterparty_account(value):
    """Tell the counterparty's IBAN from another account number.

    MT940 field ?31 holds the counterparty's account. For SEPA payments it is
    an IBAN, for payments from abroad often a national account number, e.g.
    from Canada. Bank Transaction only accepts a valid IBAN as IBAN.

    :return: (iban, account_number), at most one of them set
    """
    if not value:
        return None, None
    compact = re.sub(r"\s+", "", value).upper()
    if is_valid_iban(compact):
        return compact, None
    return None, value.strip() or None


def flatten_transactions(fints_transactions):
    """One list of transaction dicts.

    Some banks wrap transactions in an extra list (CAMT returns one list per
    statement, others mix lists and dicts), so flatten one level.
    """
    flat_transactions = []
    for lvl1 in fints_transactions or []:
        if isinstance(lvl1, list):
            flat_transactions.extend(lvl1)
        else:
            flat_transactions.append(lvl1)
    return flat_transactions


def transaction_date(transaction):
    return transaction.get("date") or transaction.get("ValueDate.Date")


def read_transaction(t):
    """The fields the import needs from an MT940- or CAMT-shaped transaction.

    :return: frappe._dict, its status "c" or "d", or another value for a
        transaction the import can't handle
    """
    if isinstance(t.get("amount"), dict):
        # MT940-style transaction. Counterparty fields are optional in MT940
        # (see #158). A missing applicant_iban on every transaction means
        # mt-940 5.x parsed it into applicant_name; pyproject pins 4.x (#48)
        raw_status = (t.get("status") or "").lower()
        return frappe._dict(
            amount=abs(float(t["amount"]["amount"])),
            status=DIRECTION_BY_STATUS.get(raw_status, raw_status),
            date=t["date"],
            applicant_name=t.get("applicant_name"),
            posting_text=t.get("posting_text"),
            purpose=t.get("purpose"),
            applicant_iban=t.get("applicant_iban"),
        )

    # CAMT-shaped. Some banks also mix CAMT-shaped records (e.g. SEPA
    # direct-debit returns/refunds) into an otherwise MT940-shaped response.
    status = "d" if t.get("CreditDebitIndicator") == "DBIT" else "c"
    if status == "d":  # outgoing: Creditor is receiver
        applicant_name = t.get("EntryDetails.TransactionDetails.RelatedParties.Creditor.Party.Name")
        applicant_iban = t.get("EntryDetails.TransactionDetails.RelatedParties.CreditorAccount.Identification.IBAN")
    else:  # incoming: Debtor is sender
        applicant_name = t.get("EntryDetails.TransactionDetails.RelatedParties.Debtor.Party.Name")
        applicant_iban = t.get("EntryDetails.TransactionDetails.RelatedParties.DebtorAccount.Identification.IBAN")
    return frappe._dict(
        amount=abs(float(t["amount"][0])),
        status=status,
        date=transaction_date(t),
        applicant_name=applicant_name,
        posting_text=t.get("AdditionalEntryInformation"),
        purpose=(
            t.get("purpose")
            or t.get("EntryDetails.TransactionDetails.RemittanceInformation.Unstructured")
        ),
        applicant_iban=applicant_iban,
    )


class ImportBankTransaction:
    def __init__(self, kefiya_login, interactive, allow_error=False, bank_account=None):
        """
        :param bank_account: The ERPNext Bank Account the transactions belong
            to. Defaults to the login's Bank Account.
        """
        self.allow_error = allow_error
        self.bank_transactions = []
        self.failed = 0
        self.kefiya_login = kefiya_login
        self.bank_account = bank_account or kefiya_login.bank_account
        self.interactive = interactive
        # Bank Transaction-kefiya_pending, from the fixtures
        self.has_pending_field = frappe.db.has_column("Bank Transaction", "kefiya_pending")
        self.new_pending = []  # pending Bank Transactions created now
        self.booked_pending = []  # pending ones the bank has booked meanwhile
        self.dropped_pending = []  # pending ones the bank no longer reports
        self.kept_pending = []  # the same, but reconciled, so kept
        self.pending_seen = set()
        self.taken_over = set()

    def import_statement(self, booked, pending=None, from_date=None, to_date=None):
        """Import what the bank sent for one account.

        :param booked: The booked transactions
        :param pending: The pending ones, or None to leave them out. Some banks,
            e.g. Commerzbank, report everything since the last statement as
            pending, not only today's transactions.
        :param from_date: With to_date, the dates the fetch covered: pending
            Bank Transactions in it that the bank no longer reports are removed
        """
        self.import_transactions(booked)
        if pending is not None and self.has_pending_field:
            self.import_transactions(pending, pending=True)
            self.drop_stale_pending(from_date, to_date)

    def import_transactions(self, fints_transaction, pending=False):
        """Create a Bank Transaction for each transaction not imported yet.

        :param pending: The bank has not booked these yet. They become Bank
            Transactions marked as pending. A booked transaction later takes
            over its pending Bank Transaction instead of adding a second one:
            banks word pending transactions differently, so their ids differ.
        """
        self.interactive.progress = 0

        flat_transactions = flatten_transactions(fints_transaction)
        total_transactions = len(flat_transactions)
        # how often each transaction came in this fetch so far
        occurrences = collections.Counter()

        for idx, t in enumerate(flat_transactions):
            try:
                tx = read_transaction(t)

                if tx.amount == 0:
                    continue

                if tx.status not in ("c", "d"):
                    frappe.log_error(
                        title=_("Kefiya: Payment type not handled"),
                        message=frappe.as_json(t),
                    )
                    continue

                txn_number = idx + 1
                self.interactive.show_progress_realtime(
                    _("Query transaction {0} of {1}").format(txn_number, total_transactions),
                    txn_number / total_transactions * 100,
                    reload=False,
                )

                transaction_id = make_transaction_id(
                    tx.date, tx.amount, tx.applicant_name, tx.posting_text, tx.purpose
                )
                occurrence = occurrences[(transaction_id, tx.status)]
                occurrences[(transaction_id, tx.status)] += 1
                existing = self.existing_transactions(transaction_id, tx)
                if len(existing) > occurrence:
                    match = existing[occurrence]
                    if pending:
                        self.pending_seen.add(match.name)
                    elif match.get("kefiya_pending"):
                        # booked with the same wording it had while pending
                        self.mark_booked(match.name)
                    continue

                values = self.bank_transaction_values(tx, transaction_id)
                if not pending:
                    twin = self.find_pending_twin(tx)
                    if twin:
                        self.take_over_pending(twin, values)
                        continue

                if self.has_pending_field:
                    values["kefiya_pending"] = 1 if pending else 0
                bank_transaction = frappe.get_doc({
                    "doctype": "Bank Transaction",
                    **values,
                    "docstatus": 1,
                })
                bank_transaction.insert()
                self.bank_transactions.append(bank_transaction)
                if pending:
                    self.pending_seen.add(bank_transaction.name)
                    self.new_pending.append(bank_transaction.name)
            except Exception:
                self.failed += 1
                frappe.log_error(
                    title=_("Kefiya: Error importing bank transaction"),
                    message="{}\n\n{}".format(t, frappe.get_traceback()),
                )
                # The reason is in the Error Log; the summary says so once
                # instead of a dialog per transaction
                frappe.clear_last_message()

    def bank_transaction_values(self, tx, transaction_id):
        if tx.status == "c":
            deposit, withdrawal = tx.amount, 0
        else:
            deposit, withdrawal = 0, tx.amount

        applicant_iban, applicant_account_number = split_counterparty_account(tx.applicant_iban)
        party, party_type, bank_party_account_number = self.get_bank_account_data(applicant_iban)

        return {
            "date": tx.date,
            "status": "Unreconciled",
            "bank_account": self.bank_account,
            "company": self.kefiya_login.company,
            "deposit": deposit,
            "withdrawal": withdrawal,
            "description": tx.purpose,
            "reference_number": transaction_id,
            "allocated_amount": 0,
            "unallocated_amount": tx.amount,
            "party_type": party_type,
            "party": party,
            "bank_party_name": tx.applicant_name,
            "bank_party_account_number": applicant_account_number or bank_party_account_number,
            "bank_party_iban": applicant_iban,
        }

    def existing_transactions(self, transaction_id, tx):
        """The Bank Transactions of this account and direction with the transaction's id.

        Only this Bank Account and this direction: a transfer between two own
        accounts has the same id on both sides. All of them, oldest first, so
        that a second identical transaction on the same day (same amount,
        party and purpose) is imported as well.
        """
        known_ids = [transaction_id]
        if tx.applicant_iban:
            # Imported under mt-940 5.x, the same transaction got the
            # IBAN glued to the name and so another id (#48)
            known_ids.append(make_transaction_id(
                tx.date,
                tx.amount,
                tx.applicant_iban + (tx.applicant_name or ''),
                tx.posting_text,
                tx.purpose
            ))

        filters = {
            "reference_number": ["in", known_ids],
            "bank_account": self.bank_account,
        }
        if tx.status == "c":
            filters["deposit"] = [">", 0]
        else:
            filters["withdrawal"] = [">", 0]
        fields = ["name", "kefiya_pending"] if self.has_pending_field else ["name"]
        return frappe.get_all(
            "Bank Transaction", filters=filters, fields=fields, order_by="creation asc"
        )

    def already_imported(self, transaction_id, tx, occurrence):
        """Whether this transaction is already a Bank Transaction of this account.

        :param occurrence: How often the same transaction came before in this fetch
        """
        return len(self.existing_transactions(transaction_id, tx)) > occurrence

    def find_pending_twin(self, tx):
        """The pending Bank Transaction a booked transaction was imported as, if any.

        Same Bank Account, direction and amount, at most PENDING_MATCH_DAYS
        apart, not another counterparty IBAN. Prefers the same IBAN, then the
        same name, then the closest date.
        """
        if not self.has_pending_field:
            return None

        amount_field = "deposit" if tx.status == "c" else "withdrawal"
        candidates = frappe.get_all(
            "Bank Transaction",
            filters={
                "bank_account": self.bank_account,
                "docstatus": 1,
                "kefiya_pending": 1,
                amount_field: ["between", [tx.amount - 0.005, tx.amount + 0.005]],
                "name": ["not in", list(self.taken_over) or [""]],
            },
            fields=["name", "date", "bank_party_iban", "bank_party_name"],
            order_by="creation asc",
        )

        iban, _account_number = split_counterparty_account(tx.applicant_iban)
        name = (tx.applicant_name or "").strip().casefold()
        best = None
        for candidate in candidates:
            distance = abs((getdate(candidate.date) - getdate(tx.date)).days)
            if distance > PENDING_MATCH_DAYS:
                continue
            candidate_iban = split_counterparty_account(candidate.bank_party_iban)[0]
            if iban and candidate_iban and iban != candidate_iban:
                continue
            score = (
                0 if iban and iban == candidate_iban else 1,
                0 if name and name == (candidate.bank_party_name or "").strip().casefold() else 1,
                distance,
            )
            if best is None or score < best[0]:
                best = (score, candidate.name)
        return best[1] if best else None

    def take_over_pending(self, name, values):
        """Turn the pending Bank Transaction into the booked one; its reconciliation stays."""
        update = {
            field: values[field]
            for field in (
                "date", "description", "reference_number", "bank_party_name",
                "bank_party_account_number", "bank_party_iban",
            )
        }
        if values.get("party") and not frappe.db.get_value("Bank Transaction", name, "party"):
            update["party_type"] = values["party_type"]
            update["party"] = values["party"]
        update["kefiya_pending"] = 0
        frappe.db.set_value("Bank Transaction", name, update)
        self.taken_over.add(name)
        self.booked_pending.append(name)

    def mark_booked(self, name):
        frappe.db.set_value("Bank Transaction", name, "kefiya_pending", 0)
        self.taken_over.add(name)
        self.booked_pending.append(name)

    def drop_stale_pending(self, from_date, to_date):
        """Remove pending Bank Transactions the bank no longer reports.

        E.g. a card reservation that was never booked. Only within the dates
        the fetch covered, and only while not reconciled: a reconciled one is
        kept and reported in kept_pending.
        """
        if not (from_date and to_date):
            return

        stale = frappe.get_all(
            "Bank Transaction",
            filters={
                "bank_account": self.bank_account,
                "docstatus": 1,
                "kefiya_pending": 1,
                "date": ["between", [from_date, to_date]],
                "name": ["not in", list(self.pending_seen | self.taken_over) or [""]],
            },
            pluck="name",
        )
        for name in stale:
            doc = frappe.get_doc("Bank Transaction", name)
            if doc.payment_entries or flt(doc.allocated_amount):
                self.kept_pending.append(name)
                continue
            doc.flags.ignore_permissions = True
            doc.cancel()
            frappe.delete_doc("Bank Transaction", name, ignore_permissions=True)
            self.dropped_pending.append(name)

    # Both controllers used to have their own copy of the import
    kefiya_import = import_transactions
    old_kefiya_import = import_transactions

    @staticmethod
    def get_bank_account_data(IBAN):
        party, party_type, bank_party_account_number = '', '', ''
        if not IBAN:
            return [party, party_type, bank_party_account_number]

        bank_account_exists = frappe.db.exists('Bank Account', {'iban': IBAN})

        if bank_account_exists:
            bank_account_doc = frappe.get_doc('Bank Account', {'iban': IBAN})
            party = bank_account_doc.party
            party_type = bank_account_doc.party_type
            bank_party_account_number = bank_account_doc.bank_account_no

        return [party, party_type, bank_party_account_number]

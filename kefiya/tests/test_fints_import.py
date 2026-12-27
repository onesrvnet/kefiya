# -*- coding: utf-8 -*-
# Copyright (c) 2026, phamos GmbH and contributors
# For license information, please see license.txt

import json
from unittest.mock import MagicMock, patch

import frappe
from fints.models import SEPAAccount
from frappe.tests.utils import FrappeTestCase

from kefiya.kefiya.doctype.kefiya_login.kefiya_login import KefiyaLogin
from kefiya.utils import fints_controller, fints_import
from kefiya.utils.import_bank_transaction import (
    ImportBankTransaction,
    flatten_transactions,
    read_transaction,
    split_counterparty_account,
)

COMPANY = "_Test GmbH"
BANK = "_Test Import Bank"
PREFIX = "_Test Import"
GIRO_IBAN = "DE89370400440532013000"
SAVINGS_IBAN = "DE02120300000000202051"
UNKNOWN_IBAN = "DE12500105170648489890"


def sepa_account(iban):
    return SEPAAccount(iban=iban, bic="TESTDEFFXXX", accountnumber=iban[-10:], subaccount=None, blz=iban[4:12])


# A payment from Canada as the bank sends it: ?31 holds a Canadian account
# number, not an IBAN (names and numbers made up)
FOREIGN_PAYMENT = {
    "status": "D",
    "amount": {"amount": "-123.45", "currency": "EUR"},
    "id": "NTRF",
    "customer_reference": "NONREF",
    "bank_reference": "12345/001",
    "extra_details": "/OCMT/CAD180,/",
    "currency": "EUR",
    "date": "2026-11-20",
    "entry_date": "2026-11-20",
    "transaction_code": "210",
    "posting_text": "ZAHLUNG UEB. ELEKTR. MEDIEN",
    "purpose": "/VWZ:PAYMENT FOR INVOICE PINV-0001/FBB:CAD180,/",
    "applicant_bin": None,
    "applicant_iban": "00123456789",
    "applicant_name": "JANE DOE",
}


def mt940_transaction(status, amount, purpose="Rechnung RE-0001", name="MAX MUSTERMANN",
                      date="2026-12-01", applicant_iban=UNKNOWN_IBAN):
    return {
        "status": status,
        "amount": {"amount": amount, "currency": "EUR"},
        "date": date,
        "posting_text": "GUTSCHRIFT",
        "purpose": purpose,
        "applicant_iban": applicant_iban,
        "applicant_name": name,
    }


BOOKED_MT940 = """:20:STARTUMSE
:25:12030000/0000202051
:28C:00000/001
:60F:C261119EUR1000,00
:61:2611201120DR123,45NTRFNONREF//12345/001
/OCMT/CAD180,/
:86:210?00ZAHLUNG UEB. ELEKTR. MEDIEN?20/VWZ:PAYMENT FOR INVOICE?21 PINV-0001?3100123456789?32JANE DOE
:62F:C261120EUR876,55
-"""

PENDING_MT942 = """:20:STARTDISPE
:25:12030000/0000202051
:28C:00000/001
:34F:EUR0,
:13D:2612271200+0100
:61:2612271227CR100,00NTRFNONREF
:86:166?00GUTSCHRIFT?20Rechnung RE-0001?32MAX MUSTERMANN
:90D:0EUR0,
:90C:1EUR100,00
-"""


class TestBookedAndPending(FrappeTestCase):
    """get_booked_and_pending keeps today's pending transactions apart."""

    def fetch(self, booked, pending):
        segment = MagicMock(statement_booked=booked.encode("iso-8859-1"),
                            statement_pending=pending.encode("iso-8859-1") if pending else None)
        client = MagicMock()

        def fetch_with_touchdowns(dialog, segment_factory, response_processor, *args):
            segment_factory(None)
            return response_processor([segment])
        client._fetch_with_touchdowns.side_effect = fetch_with_touchdowns
        return fints_controller.get_booked_and_pending(client, sepa_account(SAVINGS_IBAN), None, None)

    def test_pending_transactions_are_kept_apart(self):
        booked, pending = self.fetch(BOOKED_MT940, PENDING_MT942)

        self.assertEqual(len(booked), 1)
        self.assertEqual(booked[0].data["applicant_name"], "JANE DOE")
        self.assertEqual(len(pending), 1)
        self.assertEqual(str(pending[0].data["amount"].amount), "100.00")

    def test_no_pending_transactions(self):
        booked, pending = self.fetch(BOOKED_MT940, None)
        self.assertEqual(len(booked), 1)
        self.assertEqual(pending, [])

    def test_tan_request_is_passed_on(self):
        client = MagicMock()
        tan_request = MagicMock(spec=fints_controller.NeedTANResponse)
        client._fetch_with_touchdowns.return_value = tan_request
        self.assertIs(
            fints_controller.get_booked_and_pending(client, sepa_account(SAVINGS_IBAN), None, None),
            tan_request,
        )


# A camt.052 report: a booked entry, and a pending one dated with date and
# time and without booking date (names and numbers made up)
CAMT_REPORT = """<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.052.001.08">
 <BkToCstmrAcctRpt>
  <GrpHdr><MsgId>1</MsgId><CreDtTm>2026-12-27T10:00:00</CreDtTm></GrpHdr>
  <Rpt>
   <Id>1</Id>
   <Acct><Id><IBAN>{savings}</IBAN></Id><Ccy>EUR</Ccy></Acct>
   <Ntry>
    <Amt Ccy="EUR">500.00</Amt>
    <CdtDbtInd>CRDT</CdtDbtInd>
    <Sts><Cd>BOOK</Cd></Sts>
    <BookgDt><Dt>2026-12-04</Dt></BookgDt>
    <ValDt><Dt>2026-12-04</Dt></ValDt>
    <BkTxCd><Prtry><Cd>NTRF+166</Cd></Prtry></BkTxCd>
    <NtryDtls><TxDtls><RltdPties>
     <Dbtr><Pty><Nm>JANE DOE</Nm></Pty></Dbtr>
     <DbtrAcct><Id><IBAN>{giro}</IBAN></Id></DbtrAcct>
    </RltdPties><RmtInf><Ustrd>Umbuchung</Ustrd></RmtInf></TxDtls></NtryDtls>
    <AddtlNtryInf>GUTSCHRIFT</AddtlNtryInf>
   </Ntry>
   <Ntry>
    <Amt Ccy="EUR">1000.00</Amt>
    <CdtDbtInd>DBIT</CdtDbtInd>
    <Sts><Cd>PDNG</Cd></Sts>
    <ValDt><DtTm>2026-12-19T00:00:00</DtTm></ValDt>
    <BkTxCd><Prtry><Cd>NTRF+116</Cd></Prtry></BkTxCd>
    <NtryDtls><TxDtls><RltdPties>
     <Cdtr><Pty><Nm>JANE DOE</Nm></Pty></Cdtr>
     <CdtrAcct><Id><IBAN>{giro}</IBAN></Id></CdtrAcct>
    </RltdPties><RmtInf><Ustrd>Rueckbuchung</Ustrd></RmtInf></TxDtls></NtryDtls>
   </Ntry>
  </Rpt>
 </BkToCstmrAcctRpt>
</Document>""".format(savings=SAVINGS_IBAN, giro=GIRO_IBAN).encode()


def bank_lists(iban, *transactions):
    """User parameter data (UPD) of an account that allows these transactions."""
    return MagicMock(
        iban=iban,
        account_information=None,
        allowed_transactions=[MagicMock(transaction=t) for t in transactions],
    )


class TestCamt(FrappeTestCase):
    """CAMT: read entries fints can't, and ask in CAMT when MT940 brings nothing."""

    def client(self, booked_mt940="", camt=None, upd=()):
        segment = MagicMock(statement_booked=booked_mt940.encode("iso-8859-1"), statement_pending=None)
        client = MagicMock()

        def fetch_with_touchdowns(dialog, segment_factory, response_processor, *args):
            return response_processor([segment])
        client._fetch_with_touchdowns.side_effect = fetch_with_touchdowns
        client._get_transactions_xml.return_value = camt
        client.upd.find_segments.return_value = list(upd)
        return client

    def fetch(self, client):
        return fints_controller.get_booked_and_pending(client, sepa_account(SAVINGS_IBAN), None, None)

    def test_reads_entries_without_plain_dates(self):
        # as the import gets them: as json, from the file attached to the import
        stored = fints_controller._to_json(fints_controller.camt_transactions(CAMT_REPORT))
        transactions = [read_transaction(t) for t in flatten_transactions(stored)]

        self.assertEqual(
            [(t.date, t.status, t.amount, t.applicant_name, t.applicant_iban) for t in transactions],
            [("2026-12-04", "c", 500.0, "JANE DOE", GIRO_IBAN),
             ("2026-12-19", "d", 1000.0, "JANE DOE", GIRO_IBAN)],
        )
        self.assertEqual(transactions[0].posting_text, "GUTSCHRIFT")

    def test_asks_in_camt_if_mt940_brings_nothing(self):
        client = self.client(
            camt=([CAMT_REPORT], [None]),
            upd=[bank_lists(GIRO_IBAN, "HKKAZ"), bank_lists(SAVINGS_IBAN, "HKKAZ", "HKCAZ")],
        )

        booked, pending = self.fetch(client)

        self.assertEqual(len(booked), 2)
        self.assertEqual(pending, [])
        self.assertEqual(client._get_transactions_xml.call_args.args[2], sepa_account(SAVINGS_IBAN))

    def test_not_in_camt_if_the_account_does_not_allow_it(self):
        client = self.client(
            camt=([CAMT_REPORT], [None]),
            upd=[bank_lists(GIRO_IBAN, "HKKAZ", "HKCAZ"), bank_lists(SAVINGS_IBAN, "HKKAZ")],
        )
        self.assertEqual(self.fetch(client), ([], []))
        client._get_transactions_xml.assert_not_called()

    def test_not_in_camt_if_mt940_brings_transactions(self):
        client = self.client(
            booked_mt940=BOOKED_MT940,
            camt=([CAMT_REPORT], [None]),
            upd=[bank_lists(SAVINGS_IBAN, "HKKAZ", "HKCAZ")],
        )
        booked, pending = self.fetch(client)
        self.assertEqual(booked[0].data["applicant_name"], "JANE DOE")
        client._get_transactions_xml.assert_not_called()

    def test_no_tan_for_camt(self):
        client = self.client(
            camt=MagicMock(spec=fints_controller.NeedTANResponse),
            upd=[bank_lists(SAVINGS_IBAN, "HKKAZ", "HKCAZ")],
        )
        self.assertEqual(self.fetch(client), ([], []))

    def test_no_camt_in_the_bank_parameters(self):
        client = self.client(upd=[bank_lists(SAVINGS_IBAN, "HKKAZ", "HKCAZ")])
        client._find_highest_supported_command.side_effect = [
            MagicMock(), fints_controller.FinTSUnsupportedOperation(),
        ]
        self.assertEqual(self.fetch(client), ([], []))


class TestReadTransaction(FrappeTestCase):
    def test_reversals_keep_their_direction(self):
        # a reversed credit takes the money out again, a reversed debit brings it back
        self.assertEqual(read_transaction(mt940_transaction("RC", "100.00")).status, "d")
        self.assertEqual(read_transaction(mt940_transaction("RD", "100.00")).status, "c")
        self.assertEqual(read_transaction(mt940_transaction("C", "100.00")).status, "c")
        self.assertEqual(read_transaction(mt940_transaction("D", "-100.00")).status, "d")

    def test_counterparty_account_is_an_iban_only_if_valid(self):
        self.assertEqual(split_counterparty_account("DE89 3704 0044 0532 0130 00"), (GIRO_IBAN, None))
        self.assertEqual(split_counterparty_account("00123456789"), (None, "00123456789"))
        self.assertEqual(split_counterparty_account("DE89370400440532013001"), (None, "DE89370400440532013001"))
        self.assertEqual(split_counterparty_account(None), (None, None))


class BankAccountsTestCase(FrappeTestCase):
    """Two company Bank Accounts with IBANs, as a current and a savings account."""

    def setUp(self):
        self.addCleanup(frappe.db.rollback)
        if not frappe.db.exists("Bank", BANK):
            frappe.get_doc({"doctype": "Bank", "bank_name": BANK}).insert()
        self.giro = self.make_bank_account("Giro", GIRO_IBAN)
        self.savings = self.make_bank_account("Savings", SAVINGS_IBAN)

    def make_bank_account(self, name, iban, disabled=0):
        # ERPNext lets a ledger account back one Bank Account only
        group = frappe.db.get_value(
            "Account",
            {"company": COMPANY, "account_type": "Bank", "is_group": 1, "root_type": "Asset"},
        )
        ledger = frappe.get_doc({
            "doctype": "Account",
            "account_name": f"{PREFIX} {name}",
            "parent_account": group,
            "company": COMPANY,
            "account_type": "Bank",
            "is_group": 0,
        }).insert()
        return frappe.get_doc({
            "doctype": "Bank Account",
            "account_name": f"{PREFIX} {name}",
            "bank": BANK,
            "company": COMPANY,
            "is_company_account": 1,
            "account": ledger.name,
            "iban": iban,
            "disabled": disabled,
        }).insert().name

    def login(self, **values):
        return frappe._dict({
            "name": f"{PREFIX} Login",
            "company": COMPANY,
            "account_iban": GIRO_IBAN,
            "bank_account": self.giro,
            "iban_list": json.dumps([GIRO_IBAN, SAVINGS_IBAN, UNKNOWN_IBAN]),
            "import_all_accounts": 0,
            **values,
        })

    def bank_transactions(self, bank_account):
        return frappe.get_all(
            "Bank Transaction",
            filters={"bank_account": bank_account},
            fields=["deposit", "withdrawal", "bank_party_iban", "bank_party_account_number", "bank_party_name"],
            order_by="creation asc",
        )


class TestImportAccounts(BankAccountsTestCase):
    def test_only_the_main_account_by_default(self):
        accounts = fints_import.get_import_accounts(self.login())
        self.assertEqual(
            accounts, [frappe._dict(iban=GIRO_IBAN, bank_account=self.giro, main=True)]
        )

    def test_other_accounts_go_to_the_bank_account_with_their_iban(self):
        accounts = fints_import.get_import_accounts(self.login(import_all_accounts=1))
        self.assertEqual(accounts, [
            frappe._dict(iban=GIRO_IBAN, bank_account=self.giro, main=True),
            frappe._dict(iban=SAVINGS_IBAN, bank_account=self.savings, main=False),
            frappe._dict(iban=UNKNOWN_IBAN, bank_account=None, main=False),
        ])

    def test_iban_list_of_older_versions(self):
        login = self.login(
            import_all_accounts=1,
            iban_list=json.dumps([{"iban": GIRO_IBAN}, {"iban": SAVINGS_IBAN}]),
        )
        self.assertEqual(
            [a.bank_account for a in fints_import.get_import_accounts(login)],
            [self.giro, self.savings],
        )

    def test_disabled_bank_account_is_not_used(self):
        frappe.db.set_value("Bank Account", self.savings, "disabled", 1)
        accounts = fints_import.get_import_accounts(self.login(import_all_accounts=1))
        self.assertIsNone(accounts[1].bank_account)

    def test_no_account_chosen(self):
        self.assertEqual(fints_import.get_import_accounts(self.login(account_iban=None)), [])


class TestImportTransactions(BankAccountsTestCase):
    def import_into(self, bank_account, transactions):
        importer = ImportBankTransaction(self.login(), MagicMock(), bank_account=bank_account)
        importer.import_transactions(transactions)
        return importer

    def test_counterparty_without_iban_is_imported(self):
        importer = self.import_into(self.giro, [FOREIGN_PAYMENT])

        self.assertEqual(importer.failed, 0)
        self.assertEqual(self.bank_transactions(self.giro), [frappe._dict(
            deposit=0, withdrawal=123.45, bank_party_iban=None,
            bank_party_account_number="00123456789", bank_party_name="JANE DOE",
        )])

    def test_reversals_are_imported(self):
        self.import_into(self.giro, [
            mt940_transaction("RC", "100.00", purpose="Storno Gutschrift"),
            mt940_transaction("RD", "-25.00", purpose="Storno Lastschrift"),
        ])
        self.assertEqual(
            [(t.deposit, t.withdrawal) for t in self.bank_transactions(self.giro)],
            [(0, 100.0), (25.0, 0)],
        )

    def test_transfer_between_own_accounts_lands_on_both(self):
        # Same date, amount, name and purpose on both sides: the same id
        self.import_into(self.giro, [mt940_transaction("D", "-500.00", purpose="Umbuchung")])
        self.import_into(self.savings, [mt940_transaction("C", "500.00", purpose="Umbuchung")])

        self.assertEqual(len(self.bank_transactions(self.giro)), 1)
        self.assertEqual(len(self.bank_transactions(self.savings)), 1)

    def test_identical_transactions_on_one_day_are_all_imported_once(self):
        fee = mt940_transaction("D", "-2.50", purpose="Entgelt")
        self.import_into(self.giro, [fee, dict(fee)])
        self.assertEqual(len(self.bank_transactions(self.giro)), 2)

        # the next import with an overlapping date range adds nothing
        importer = self.import_into(self.giro, [fee, dict(fee)])
        self.assertEqual(importer.bank_transactions, [])
        self.assertEqual(len(self.bank_transactions(self.giro)), 2)

    def test_failed_transaction_is_summed_up_once(self):
        booked = [
            mt940_transaction("C", "1.00", purpose="eins"),
            mt940_transaction("C", "2.00", purpose="zwei"),
        ]
        with patch("frappe.log_error") as log_error, \
                patch.object(ImportBankTransaction, "get_bank_account_data", side_effect=ValueError):
            importer = self.import_into(self.giro, booked)
        self.assertEqual(importer.failed, 2)
        self.assertEqual(log_error.call_count, 2)

        with patch("frappe.msgprint") as msgprint:
            fints_import.report([importer], booked, [], True)
        failures = [c for c in msgprint.call_args_list if "could not be imported" in c.args[0]]
        self.assertEqual(len(failures), 1)


class TestPendingTransactions(BankAccountsTestCase):
    """Pending transactions are imported marked, and their booking takes them over."""

    # as Commerzbank words a pending transfer, and then the booked one
    PENDING = mt940_transaction(
        "C", "250.00", purpose="INSTANT TRANSFEREnd-to-End-Ref.: 1234567890123456",
        name="EXAMPLE PAYMENTS", date="2026-12-14", applicant_iban=UNKNOWN_IBAN,
    )
    BOOKED = mt940_transaction(
        "C", "250.00", purpose="INSTANT TRANSFER",
        name="EXAMPLE PAYMENTS", date="2026-12-14", applicant_iban=UNKNOWN_IBAN,
    )

    def import_statement(self, booked=(), pending=(), bank_account=None):
        importer = ImportBankTransaction(self.login(), MagicMock(), bank_account=bank_account or self.giro)
        importer.import_statement(list(booked), list(pending), "2026-12-01", "2026-12-27")
        return importer

    def giro_transactions(self):
        return frappe.get_all(
            "Bank Transaction",
            filters={"bank_account": self.giro, "docstatus": 1},
            fields=["name", "kefiya_pending", "description", "deposit"],
        )

    def test_pending_transaction_is_imported_marked(self):
        importer = self.import_statement(pending=[self.PENDING])
        self.assertEqual(len(importer.new_pending), 1)
        [bt] = self.giro_transactions()
        self.assertEqual(bt.kefiya_pending, 1)
        self.assertEqual(bt.deposit, 250)

    def test_pending_transaction_is_not_imported_twice(self):
        self.import_statement(pending=[self.PENDING])
        importer = self.import_statement(pending=[self.PENDING])
        self.assertEqual(importer.bank_transactions, [])
        self.assertEqual(len(self.giro_transactions()), 1)

    def test_booking_takes_over_the_pending_transaction(self):
        self.import_statement(pending=[self.PENDING])
        [pending] = self.giro_transactions()

        importer = self.import_statement(booked=[self.BOOKED])

        self.assertEqual(importer.bank_transactions, [])
        self.assertEqual(importer.booked_pending, [pending.name])
        [bt] = self.giro_transactions()
        self.assertEqual(bt.name, pending.name)
        self.assertEqual(bt.kefiya_pending, 0)
        self.assertEqual(bt.description, "INSTANT TRANSFER")

        # and the booking is known from then on
        again = self.import_statement(booked=[self.BOOKED])
        self.assertEqual(again.bank_transactions, [])
        self.assertEqual(len(self.giro_transactions()), 1)

    def test_booking_with_another_counterparty_is_not_taken_over(self):
        self.import_statement(pending=[self.PENDING])
        other = dict(self.BOOKED, applicant_iban=GIRO_IBAN)
        importer = self.import_statement(booked=[other], pending=[self.PENDING])
        self.assertEqual(len(importer.bank_transactions), 1)
        self.assertEqual(sorted(bt.kefiya_pending for bt in self.giro_transactions()), [0, 1])

    def test_dropped_pending_transaction_is_removed(self):
        self.import_statement(pending=[self.PENDING])
        importer = self.import_statement()
        self.assertEqual(len(importer.dropped_pending), 1)
        self.assertEqual(self.giro_transactions(), [])

    def test_reconciled_pending_transaction_is_kept(self):
        self.import_statement(pending=[self.PENDING])
        [bt] = self.giro_transactions()
        frappe.db.set_value("Bank Transaction", bt.name, "allocated_amount", 250)
        importer = self.import_statement()
        self.assertEqual(importer.kept_pending, [bt.name])
        self.assertEqual(len(self.giro_transactions()), 1)

    def test_pending_outside_the_fetched_dates_is_left_alone(self):
        self.import_statement(pending=[dict(self.PENDING, date="2026-11-20")])
        importer = self.import_statement()
        self.assertEqual(importer.dropped_pending, [])
        self.assertEqual(len(self.giro_transactions()), 1)


class TestRunImport(BankAccountsTestCase):
    def setUp(self):
        super().setUp()
        # run_import commits the Bank Transactions; keep them in the test's transaction
        commit = patch.object(frappe.db, "commit")
        commit.start()
        self.addCleanup(commit.stop)
        with patch.object(KefiyaLogin, "fetch_bank_logo"):
            self.kefiya_login = frappe.get_doc({
                "doctype": "Kefiya Login",
                "login_name": f"{PREFIX} Login",
                "fints_url": "https://fints.example.com/fints",
                "blz": "12030000",
                "fints_login": "test",
                "fints_password": "test",
                "company": COMPANY,
                "erpnext_account": frappe.db.get_value("Bank Account", self.giro, "account"),
                "bank_account": self.giro,
                "account_iban": GIRO_IBAN,
                "iban_list": json.dumps([GIRO_IBAN, SAVINGS_IBAN, UNKNOWN_IBAN]),
                "import_all_accounts": 1,
            }).insert()
        self.kefiya_import = frappe.get_doc({
            "doctype": "Kefiya Import",
            "kefiya_login": self.kefiya_login.name,
            "from_date": "2026-11-01",
            "to_date": "2026-12-01",
        }).insert()

    def controller(self, sent):
        """A logged in controller; the bank sends sent[iban] per account."""
        controller = MagicMock()
        controller.kefiya_login = self.kefiya_login
        controller.get_fints_account_by_iban.side_effect = sepa_account
        self.fetched = []

        def fetch(client, account, start_date, end_date):
            self.fetched.append(account.iban)
            return sent[account.iban]
        return controller, patch.object(fints_import, "fetch_fints_statement", side_effect=fetch)

    def test_all_accounts_in_one_go(self):
        controller, bank = self.controller({
            GIRO_IBAN: frappe._dict(booked=[mt940_transaction("D", "-500.00", purpose="Umbuchung")], pending=[]),
            SAVINGS_IBAN: frappe._dict(
                booked=[mt940_transaction("C", "500.00", purpose="Umbuchung", date="2026-11-15")],
                pending=[mt940_transaction("C", "1.00", date="2026-12-01")],
            ),
        })
        with bank, patch("frappe.msgprint") as msgprint, patch.object(fints_import, "save_file") as save_file:
            result = fints_import.run_import(controller, self.kefiya_import.name)

        # the account without a company Bank Account is not fetched
        self.assertEqual(self.fetched, [GIRO_IBAN, SAVINGS_IBAN])
        self.assertEqual(len(self.bank_transactions(self.giro)), 1)
        # one booked, one pending
        self.assertEqual(len(self.bank_transactions(self.savings)), 2)
        self.assertEqual(len(result["payments"]), 3)
        self.assertEqual(len(result["pending"]), 1)

        doc = frappe.get_doc("Kefiya Import", self.kefiya_import.name)
        self.assertEqual(doc.docstatus, 1)
        self.assertEqual(str(doc.start_date), "2026-11-15")
        # booked up to 2026-12-01 on the Girokonto, but only up to 2026-11-15
        # on the savings account: the next import has to start there
        self.assertEqual(str(doc.end_date), "2026-11-15")

        attached = json.loads(save_file.call_args.args[1])
        self.assertEqual([a["iban"] for a in attached["accounts"]], [GIRO_IBAN, SAVINGS_IBAN])
        messages = " ".join(str(c.args[0]) for c in msgprint.call_args_list)
        self.assertIn(UNKNOWN_IBAN, messages)
        self.assertIn("pending", messages)

    def test_period_ends_before_the_oldest_pending_transaction(self):
        statements = [
            (None, frappe._dict(
                booked=[mt940_transaction("C", "1.00", date="2026-11-11"),
                        mt940_transaction("C", "1.00", date="2026-12-09")],
                pending=[mt940_transaction("C", "1.00", date="2026-12-24"),
                         mt940_transaction("C", "1.00", date="2026-12-17")],
            )),
            (None, frappe._dict(booked=[[mt940_transaction("C", "1.00", date="2026-12-19")]], pending=[])),
        ]
        self.assertEqual(
            [str(d) for d in fints_import.imported_period(statements, with_pending=True)],
            ["2026-11-11", "2026-12-09"],
        )
        statements[0][1].booked = [mt940_transaction("C", "1.00", date="2026-12-20")]
        self.assertEqual(
            [str(d) for d in fints_import.imported_period(statements, with_pending=True)],
            ["2026-12-19", "2026-12-17"],
        )
        self.assertEqual(
            [str(d) for d in fints_import.imported_period(statements, with_pending=False)],
            ["2026-12-19", "2026-12-19"],
        )
        self.assertEqual(
            fints_import.imported_period([(None, frappe._dict(booked=[], pending=[]))], True),
            (None, None),
        )

    def test_refused_other_account_does_not_stop_the_main_account(self):
        controller, _bank = self.controller({})

        def fetch(client, account, start_date, end_date):
            if account.iban == SAVINGS_IBAN:
                raise RuntimeError("Bank says no")
            return frappe._dict(booked=[mt940_transaction("C", "10.00")], pending=[])

        with patch.object(fints_import, "fetch_fints_statement", side_effect=fetch), \
                patch("frappe.msgprint"), patch("frappe.log_error"), \
                patch.object(fints_import, "save_file"):
            result = fints_import.run_import(controller, self.kefiya_import.name)

        self.assertEqual(len(result["payments"]), 1)
        self.assertEqual(len(self.bank_transactions(self.giro)), 1)

    def test_pending_transactions_can_be_switched_off(self):
        self.kefiya_login.import_pending_transactions = 0
        controller, bank = self.controller({
            GIRO_IBAN: frappe._dict(booked=[], pending=[mt940_transaction("C", "1.00")]),
            SAVINGS_IBAN: frappe._dict(booked=[], pending=[]),
        })
        with bank, patch("frappe.msgprint") as msgprint, patch.object(fints_import, "save_file"):
            result = fints_import.run_import(controller, self.kefiya_import.name)

        self.assertEqual(result["payments"], [])
        self.assertEqual(self.bank_transactions(self.giro), [])
        messages = " ".join(str(c.args[0]) for c in msgprint.call_args_list)
        self.assertIn("does not import pending", messages)

    def test_refused_main_account_stops_the_import(self):
        controller, _bank = self.controller({})
        with patch.object(fints_import, "fetch_fints_statement",
                          side_effect=fints_controller.FetchRefused("refused")), \
                self.assertRaises(fints_controller.FetchRefused):
            fints_import.run_import(controller, self.kefiya_import.name)

    def test_without_account_the_import_explains(self):
        self.kefiya_login.account_iban = None
        controller, _bank = self.controller({})
        with self.assertRaises(fints_import.NoAccountChosen):
            fints_import.run_import(controller, self.kefiya_import.name)


class TestSameBankLogin(BankAccountsTestCase):
    def make_login(self, name):
        with patch.object(KefiyaLogin, "fetch_bank_logo"):
            return frappe.get_doc({
                "doctype": "Kefiya Login",
                "login_name": f"{PREFIX} {name}",
                "fints_url": "https://fints.example.com/fints",
                "blz": "12030000",
                "fints_login": "same-login",
                "fints_password": "test",
                "company": COMPANY,
                "erpnext_account": frappe.db.get_value("Bank Account", self.giro, "account"),
                "bank_account": self.giro,
            }).insert()

    def test_second_login_with_the_same_bank_login_points_to_import_all_accounts(self):
        self.make_login("Giro")
        with patch("frappe.msgprint") as msgprint:
            self.make_login("Savings")
        msgprint.assert_called_once()
        self.assertIn("Import All", msgprint.call_args.args[0])

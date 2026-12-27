# -*- coding: utf-8 -*-
# Copyright (c) 2019, jHetzer and contributors
# For license information, please see license.txt

from __future__ import unicode_literals

import base64
import contextlib
import frappe
import json
import logging
import mt940
import threading

from dateutil.relativedelta import relativedelta
from fints.camt_parser import _add_backwards_compat_keys, _parse_element
from fints.client import FinTS3PinTanClient, FinTSClientMode, NeedTANResponse, NeedRetryResponse
from fints.exceptions import (
    FinTSClientPINError,
    FinTSClientTemporaryAuthError,
    FinTSSCARequiredError,
    FinTSUnsupportedOperation,
)
from fints.models import Transaction as CamtTransaction
from fints.segments.statement import HKCAZ1, HKKAZ5, HKKAZ6, HKKAZ7
from fints.utils import mt940_to_array
from lxml import etree

from frappe import _
from frappe.utils import now_datetime
from frappe.utils.file_manager import (
    save_file,
    get_file,
    get_content_hash,
)
from .import_bank_transaction import ImportBankTransaction
from .assign_payment_controller import AssignmentController

class InitFailedException(Exception):
    pass

class TanInteractionRequired(InitFailedException):
    pass

class FetchFailed(frappe.ValidationError):
    """The transaction fetch failed with a message that is already clear for the user."""


class FetchTanRequired(FetchFailed):
    """The bank asked for a TAN on the transaction fetch, which isn't supported yet."""


class FetchRefused(FetchFailed):
    """The bank refused the transaction fetch with a 9xxx response."""


class LoginRejected(frappe.ValidationError):
    """The bank did not accept the login name and PIN, or has locked the access."""


# fints raises these when the bank rejects the login; it then also blocks the
# PIN for the rest of the request. Inside a dialog, fints also raises
# FinTSClientPINError for codes that some banks send for a wrong or expired TAN.
LOGIN_ERRORS = (FinTSClientPINError, FinTSClientTemporaryAuthError)


def forget_pending_tan(kefiya_login_name):
    """Drop the stored TAN request and its paused dialog after the bank rejected the login.

    The bank has ended that dialog, so answering it again only gets the next
    rejection. Committed on its own, because frappe.throw rolls back the request.
    """
    if not frappe.db.get_value("Kefiya Login", kefiya_login_name, "stored_tan_state"):
        return

    frappe.db.set_value(
        "Kefiya Login",
        kefiya_login_name,
        {
            "stored_tan_state": None,
            "tan_state_updated": None,
            "stored_tan_state_decoupled": 0,
            "stored_dialog_state": None,
            "dialog_state_updated": None,
        },
        update_modified=False,
    )
    frappe.db.commit()  # nosemgrep


def throw_login_rejected(kefiya_login_name, error, error_log=None):
    """Explain a wrong PIN or a locked access instead of showing fints' exception.

    :param kefiya_login_name: Name of the Kefiya Login that was used
    :param error: The FinTSClientPINError or FinTSClientTemporaryAuthError
    :param error_log: What log_bank_traffic_on_error yielded, if anything
    """
    forget_pending_tan(kefiya_login_name)

    if isinstance(error, FinTSClientTemporaryAuthError):
        intro = _(
            "Your bank has temporarily locked the online banking access of Kefiya"
            " Login {0}, usually after several wrong PINs. Unlock it in your bank's"
            " online banking or ask your bank, then try again."
        ).format(frappe.bold(kefiya_login_name))
    else:
        intro = _(
            "Your bank did not accept the login of Kefiya Login {0}. Check the"
            " FinTS login name and the PIN. If you had entered a TAN, the bank may"
            " also have rejected the TAN, for example because it had expired. Then"
            " try again. Careful: after several wrong PINs in a row the bank locks"
            " the online banking access."
        ).format(frappe.bold(kefiya_login_name))

    if error_log and error_log.bank_errors:
        message = bank_refusal_message(intro + "<br><br>" + _("The bank's answer:"), error_log)
    else:
        message = intro
        if error_log and error_log.name:
            message += error_log_link(error_log.name)

    frappe.throw(message, exc=LoginRejected, title=_("Login Failed"))


@contextlib.contextmanager
def explain_login_rejection(kefiya_login_name, client=None):
    """Turn a rejected login anywhere in the block into a clear message.

    :param client: The fints client. Given, the message shows the bank's own
        answer, and the bank traffic goes to the Error Log.
    """
    if client is None:
        recording = contextlib.nullcontext(frappe._dict())
    else:
        recording = log_bank_traffic_on_error(
            client, _("Kefiya: Login rejected"), log_only=LOGIN_ERRORS
        )

    try:
        with recording as error_log:
            yield
    except LOGIN_ERRORS as e:
        throw_login_rejected(kefiya_login_name, e, error_log)


def throw_fetch_tan_required():
    """Stop the import because the bank wants a TAN for the fetch itself.

    fints signals this either by returning a NeedTANResponse or, on bank
    code 9075, by raising FinTSSCARequiredError. It happens mostly for
    history older than 90 days (PSD2). Asking for the TAN is phamos/kefiya#45.
    """
    frappe.throw(
        _(
            "Your bank requires a TAN to fetch transactions from this date"
            " range. Choose a From Date within the last 90 days."
        ),
        exc=FetchTanRequired,
        title=_("TAN Required"),
    )

class _BankTrafficRecorder(logging.Handler):
    """Keep the messages fints logs while talking to the bank (fints masks the PIN),
    and the bank's 9xxx error responses on their own.

    Only records from the thread that created it: a threaded web worker can
    talk to other banks for other users at the same time.
    """

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.thread = threading.get_ident()
        self.messages = []
        self.bank_errors = []
        # every response code of the bank, e.g. 3010 "no transactions"
        self.responses = []

    def emit(self, record):
        if record.thread != self.thread:
            return
        self.messages.append(record.getMessage())
        code = getattr(record, "fints_response_code", None)
        if code:
            response = (code, getattr(record, "fints_response_text", ""))
            if response not in self.responses:
                self.responses.append(response)
        if code and code.startswith("9"):
            error = (code, getattr(record, "fints_response_text", ""))
            if error not in self.bank_errors:
                self.bank_errors.append(error)


_fints_debug = {"lock": threading.Lock(), "users": 0, "previous_level": logging.NOTSET}


@contextlib.contextmanager
def _fints_debug_logging():
    """Let fints log at DEBUG while at least one recorder listens.

    Counted, so overlapping requests in one process don't restore the level
    while another still records, or leave it at DEBUG for good.
    """
    fints_logger = logging.getLogger("fints")
    with _fints_debug["lock"]:
        if _fints_debug["users"] == 0:
            _fints_debug["previous_level"] = fints_logger.level
            fints_logger.setLevel(logging.DEBUG)
        _fints_debug["users"] += 1
    try:
        yield fints_logger
    finally:
        with _fints_debug["lock"]:
            _fints_debug["users"] -= 1
            if _fints_debug["users"] == 0:
                fints_logger.setLevel(_fints_debug["previous_level"])


@contextlib.contextmanager
def log_bank_traffic_on_error(client, title, log_only=Exception):
    """On an error, write the bank traffic and any HTTP error answer to the Error Log.

    fints only raises e.g. "Bad status code 400". Finding out why needs what
    was sent and what the bank's server answered, so record both.

    Yields a dict whose "name" is set to the Error Log once one was written,
    whose "bank_errors" holds the bank's 9xxx responses as (code, text), and
    whose "responses" holds all the bank's response codes once the block ends.

    :param log_only: Exception class or tuple to log; other errors pass unlogged
    """
    error_log = frappe._dict()
    recorder = _BankTrafficRecorder()
    http_errors = []

    def keep_http_error(response, *args, **kwargs):
        if not response.ok:
            http_errors.append("HTTP {0} from {1}:\n{2}".format(
                response.status_code, response.url, response.text[:5000]
            ))

    response_hooks = client.connection.session.hooks["response"]
    response_hooks.append(keep_http_error)
    try:
        with _fints_debug_logging() as fints_logger:
            fints_logger.addHandler(recorder)
            try:
                yield error_log
            finally:
                fints_logger.removeHandler(recorder)
                error_log.responses = recorder.responses
    except (TanInteractionRequired, FetchFailed):
        raise
    except log_only:
        error_log.bank_errors = recorder.bank_errors
        # Error Log is a MyISAM table, so the entry stays even when Frappe
        # rolls back the request after frappe.throw
        error_log.name = frappe.log_error(
            title=title,
            message="\n\n".join([frappe.get_traceback(), *http_errors, *recorder.messages]),
        ).name
        raise
    finally:
        response_hooks.remove(keep_http_error)


def bank_refusal_message(intro, error_log, extra_hints=None):
    """The bank's 9xxx reasons, what the user can do about them and a link to the Error Log.

    :param intro: Translated sentence the reasons follow
    :param error_log: What log_bank_traffic_on_error yielded
    :param extra_hints: Hints for codes that depend on the request, by code
    """
    message = intro + "<br>" + "<br>".join(
        "{0}: {1}".format(code, frappe.utils.escape_html(text))
        for code, text in error_log.bank_errors
    )
    hints = {**bank_error_hints(), **(extra_hints or {})}
    for hint in dict.fromkeys(hints[code] for code, _text in error_log.bank_errors if code in hints):
        message += "<br><br>" + hint
    if error_log.name:
        message += error_log_link(error_log.name)
    return message


def error_log_link(error_log_name):
    # relative link: get_link_to_form uses the site's host_name, which
    # can differ from the address the user opened the site with
    return "<br><br>" + _("The bank traffic was saved in the {0}.").format(
        '<a href="/desk/error-log/{0}">{1}</a>'.format(error_log_name, _("Error Log"))
    )


def open_dialog(client):
    """The client's open dialog, or else a new one.

    A dialog the login or a TAN has unlocked must be used: a new dialog
    starts with another HKTAN, and the bank asks for the next TAN.
    """
    if client._standing_dialog:
        return contextlib.nullcontext(client)
    return client


def get_booked_and_pending(client, account, start_date, end_date):
    """The booked and the pending transactions of one account.

    Does what fints' get_transactions does, but keeps the pending
    transactions apart: get_transactions drops them, or with
    include_pending mixes them in with the booked ones. Pending means the
    bank has not booked them yet, which is usually the case for today's
    transactions. Asks in MT940 and, if that brings nothing, in CAMT. Uses
    fints internals; pyproject.toml pins fints.

    :return: (booked, pending), or the NeedTANResponse if the bank wants a TAN
    """
    with client._get_dialog() as dialog:
        try:
            hkkaz = client._find_highest_supported_command(HKKAZ5, HKKAZ6, HKKAZ7)
        except FinTSUnsupportedOperation:
            # no MT940, so CAMT
            return get_camt_booked_and_pending(client, dialog, account, start_date, end_date)

        result = get_mt940_booked_and_pending(client, dialog, hkkaz, account, start_date, end_date)
        if isinstance(result, NeedTANResponse):
            return result
        booked, pending = result
        if booked or pending or not account_allows(client, account, "HKCAZ"):
            return result

        # Nothing in MT940, so ask once more in CAMT: Commerzbank moves FinTS
        # to CAMT and answers 3010 "no entries" in MT940 for a Tagesgeld
        # account. Only for an account that the bank lists with HKCAZ.
        try:
            camt = get_camt_booked_and_pending(client, dialog, account, start_date, end_date)
        except FinTSUnsupportedOperation:
            return result  # the bank parameters don't offer HKCAZ
        if isinstance(camt, NeedTANResponse):
            # not worth a TAN for an account that may just have no transactions
            return result
        return camt


def get_mt940_booked_and_pending(client, dialog, hkkaz, account, start_date, end_date):
    """Fetch with HKKAZ; see get_booked_and_pending."""

    def split_booked_and_pending(responses):
        # As in fints: some banks split the data arbitrarily, so join
        # before parsing; MT940 uses a subset of ISO 8859.
        booked = "".join(seg.statement_booked.decode("iso-8859-1") for seg in responses)
        pending = "".join(
            seg.statement_pending.decode("iso-8859-1") for seg in responses if seg.statement_pending
        )
        return (
            mt940_to_array(booked) if booked.strip() else [],
            mt940_to_array(pending) if pending.strip() else [],
        )

    return client._fetch_with_touchdowns(
        dialog,
        lambda touchdown: hkkaz(
            account=hkkaz._fields["account"].type.from_sepa_account(account),
            all_accounts=False,
            date_start=start_date,
            date_end=end_date,
            touchdown_point=touchdown,
        ),
        split_booked_and_pending,
        "HIKAZ",
    )


def get_camt_booked_and_pending(client, dialog, account, start_date, end_date):
    """Fetch with HKCAZ; see get_booked_and_pending."""
    hkcaz = client._find_highest_supported_command(HKCAZ1)
    result = client._get_transactions_xml(dialog, hkcaz, account, start_date, end_date)
    if isinstance(result, NeedTANResponse):
        return result
    booked_streams, pending_streams = result
    return (
        [t for s in booked_streams if s for t in camt_transactions(s)],
        [t for s in pending_streams if s for t in camt_transactions(s)],
    )


def account_allows(client, account, transaction):
    """Whether the bank lists the transaction, e.g. HKCAZ, as allowed for the account.

    False if the bank does not say: the user parameter data (UPD) list what
    each account allows.
    """
    for upd in client.upd.find_segments("HIUPD"):
        account_information = getattr(upd, "account_information", None)
        if upd.iban != account.iban and not (
            account_information and account.accountnumber
            and account_information.account_number == account.accountnumber
            and account_information.subaccount_number == account.subaccount
        ):
            continue
        return any(
            allowed.transaction == transaction for allowed in upd.allowed_transactions or []
        )
    return False


def _camt_date(record, prefix):
    """The date of a camt date element, which holds either a date or a date and time."""
    return record.get(prefix + ".Date") or (record.get(prefix + ".DateTime") or "")[:10] or None


def camt_transactions(xml_data):
    """The entries of a camt.052 (or camt.053) document as fints' camt053_to_dict reads them.

    fints' reader fails on an entry without a booking date and a value date
    as plain dates, e.g. a pending entry or one dated with date and time.
    The keys stay as fints makes them: the import builds its transaction ids
    from them.
    """
    if isinstance(xml_data, str):
        xml_data = xml_data.encode("utf-8")
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.fromstring(xml_data, parser)
    for elem in root.iter():
        if isinstance(elem.tag, str) and "}" in elem.tag:
            elem.tag = elem.tag.split("}", 1)[1]

    account_currency = root.xpath("//Rpt/Acct/Ccy/text() | //Stmt/Acct/Ccy/text()")
    account_currency = account_currency[0] if account_currency else None

    transactions = []
    for entry in root.xpath("//Ntry"):
        record = _parse_element(entry)
        amount = entry.find("Amt")
        currency = (amount.get("Ccy") if amount is not None else None) or account_currency
        booking_date = _camt_date(record, "BookingDate")
        value_date = _camt_date(record, "ValueDate")
        if not (booking_date or value_date):
            raise ValueError(_("A CAMT entry of the bank has no date: {0}").format(record))
        record["BookingDate.Date"] = booking_date or value_date
        record["ValueDate.Date"] = value_date or booking_date
        _add_backwards_compat_keys(record, currency)
        transactions.append(CamtTransaction(record))
    return transactions


def _to_json(transactions):
    return json.loads(json.dumps(transactions, cls=mt940.JSONEncoder))


def fetch_fints_transactions(client, account, start_date, end_date):
    """Fetch the booked transactions; see fetch_fints_statement.

    :return: Transactions as json object list
    """
    return fetch_fints_statement(client, account, start_date, end_date).booked


def fetch_fints_statement(client, account, start_date, end_date):
    """Fetch booked and pending transactions and turn the bank's refusals into clear messages.

    Used by both controllers.

    :return: frappe._dict with "booked" and "pending", each as json object list
    """
    error_log = frappe._dict()
    try:
        with log_bank_traffic_on_error(client, _("Kefiya: Could not fetch transactions")) as error_log, \
                open_dialog(client):
            try:
                result = get_booked_and_pending(client, account, start_date, end_date)
            except FinTSSCARequiredError:
                throw_fetch_tan_required()
            if isinstance(result, NeedTANResponse):
                throw_fetch_tan_required()
            booked, pending = result
            statement = frappe._dict(booked=_to_json(booked), pending=_to_json(pending))
        # what the bank answered, e.g. why an account came back empty
        statement.bank_responses = [list(r) for r in error_log.get("responses") or []]
        return statement
    except FetchFailed:
        raise
    except Exception:
        if not error_log.bank_errors:
            raise
        # fints reports any 9010 as "could not fetch BPD ... bank identifier",
        # also when the login is fine and only this fetch is refused
        frappe.throw(
            bank_refusal_message(
                _("Your bank refused to send the transactions:"),
                error_log,
                {"9010": _(
                    "If the From Date is more than 90 days ago, choose a later one."
                )},
            ),
            exc=FetchRefused,
            title=_("Bank Refused Request"),
        )


def bank_error_hints():
    """What the user can do about a bank's 9xxx code, for the codes we know."""
    return {
        "9040": _(
            "Your chipTAN generator needs to be resynchronised. Do this in your"
            " bank's online banking or app, usually in the TAN or security"
            " settings, then try again."
        ),
    }


# Image types a bank may send as TAN challenge (chipTAN QR, photoTAN). The type
# ends up in the prompt's <img src>, so only these exact values pass.
TAN_CHALLENGE_IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif")


def tan_challenge(response):
    """What the user needs to produce the TAN: the bank's text and, for chipTAN QR or photoTAN, the image.

    :param response: The NeedTANResponse from the bank
    :return: dict with HTML-safe "text" and an "image" data URI, or None
    """
    challenge = {}

    if response.challenge_html:
        challenge["text"] = response.challenge_html
    elif response.challenge:
        challenge["text"] = frappe.utils.escape_html(response.challenge)

    if response.challenge_matrix:
        mime_type, data = response.challenge_matrix
        if mime_type in TAN_CHALLENGE_IMAGE_TYPES:
            challenge["image"] = "data:{0};base64,{1}".format(
                mime_type, base64.b64encode(data).decode("ascii")
            )

    return challenge or None


class FinTSController:
    def __init__(self, kefiya_login_docname:str, interactive:bool=False, tan_mode:str=None, tan_medium:str=None, tan:str=...):
        self.kefiya_login = frappe.get_doc("Kefiya Login", kefiya_login_docname)

        # If this is load during a user interaction, verify its permissions (ignore for scheduled background tasks)
        if interactive and interactive["enabled"]:
            frappe.has_permission(ptype="write", doc=self.kefiya_login, throw=True)

        self.name = self.kefiya_login.name
        self.interactive = FinTSInteractive(interactive, kefiya_login=self.name)

        self.__init_fints_connection()

        # The dialog stays open until the controller is closed (use it in a
        # with block), so an import runs in the dialog the login or the TAN
        # unlocked: a new dialog would start with another HKTAN, and the bank
        # would ask for the next TAN.
        with explain_login_rejection(self.name, self.fints_connection), \
                contextlib.ExitStack() as dialog:
            # If state is new and did not setup tan requirements, init tan mode (and probably ask user for mode and medium).
            if self.__init_tan_mode(tan_mode, tan_medium, tan) is False:
                raise TanInteractionRequired()

            # Only the answer to the TAN prompt resumes a stored TAN request.
            # Any other call (loading the accounts, an import, the schedule)
            # means the prompt was left unanswered, or never shown, as in a
            # background job: resuming it would send the bank a TAN nobody
            # entered, and the bank rejects that as a failed login. Drop it, so
            # the next dialog asks for a new TAN.
            if self.kefiya_login.stored_tan_blob and tan is ...:
                self.__persist_fints_state()

            # If there is an open TAN request, try to fulfill it
            if self.kefiya_login.stored_tan_blob:
                dialog.enter_context(
                    self.fints_connection.resume_dialog(self.kefiya_login.stored_dialog_blob)
                )
                tan_request = NeedRetryResponse.from_data(self.kefiya_login.stored_tan_blob)

                # this decoupled setting is missing everywhere, so decoupled requests (like pushTAN 2.0) cannot be handled without this
                tan_request.decoupled = self.kefiya_login.stored_tan_state_decoupled
                response = self.fints_connection.send_tan(tan_request, tan)

                # on failure update status and skip
                if self.is_tan_required_and_requested(response):
                    raise TanInteractionRequired()

                # The bank accepted the TAN, so no TAN is pending any more
                self.fints_connection.init_tan_response = None

                # The TAN was for loading the accounts: this is the bank's answer
                if tan_request.resume_method == "_get_sepa_accounts":
                    self.__accept_fints_accounts(response)

                # on success clear stored tan state
                self.__persist_fints_state()
            else:
                dialog.enter_context(self.trusted_client_context())

            # After successful login/tan verification fetch available accounts if not already present
            if self.__fetch_fints_accounts() is False:
                raise InitFailedException()

            # Afterwards the controller/connection is ready to go for further operations
            if self.kefiya_login.failed_connection:
                self.kefiya_login.failed_connection = 0
                self.kefiya_login.save()

            self.interactive.show_progress_realtime(
               _("Connection established"), 100, reload=False
            )

            self.__dialog = dialog.pop_all()

    # set once the controller is logged in
    __dialog = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close(exc_type, exc_value, traceback)

    def close(self, exc_type=None, exc_value=None, traceback=None):
        """End the bank dialog, unless a TAN request has paused it."""
        if self.__dialog:
            dialog, self.__dialog = self.__dialog, None
            dialog.__exit__(exc_type, exc_value, traceback)

    def __init_fints_connection(self):
        """Private: Initialise new fints connection.

        :return: None
        """
        if hasattr(self, "fints_connection"):
            return

        self.interactive.show_progress_realtime(
            _("Initialise connection"), 10, reload=False
        )

        try:
            self.fints_connection = FinTS3PinTanClient(
                self.kefiya_login.blz,
                self.kefiya_login.fints_login,
                self.kefiya_login.get_password("fints_password"),
                self.kefiya_login.fints_url,
                product_id=self.kefiya_login.get_password("product_id"),
                mode=FinTSClientMode.INTERACTIVE,
                from_data=self.kefiya_login.stored_client_blob,
            )
        except Exception as e:
            frappe.throw(
                _("Could not conntect to fints server with error<br>{0}").format(
                    frappe.utils.escape_html(str(e))
                )
            )

    @contextlib.contextmanager
    def trusted_client_context(self):
        """
        Opens the fints client context (will most likely generate a new fints dialog) and checks if a TAN is requested.
        If so, it will be requested from the user and the context body will be skipped.

        Inside an open dialog, e.g. the one a TAN has just unlocked, the body
        runs in that dialog: a new one would ask for a new TAN.
        """
        if self.fints_connection._standing_dialog:
            yield self.fints_connection
            return

        with self.fints_connection:
            if self.is_tan_required_and_requested(self.fints_connection.init_tan_response):
                raise TanInteractionRequired()

            yield self.fints_connection

    def is_tan_required_and_requested(self, response) -> bool:
        """Checks the given response, if a TAN is required. If so, it is requested from the user.
        :param response: The response object from the FinTS server
        :return: True if a TAN is required (and requested), False otherwise
        """
        if isinstance(response, NeedTANResponse):
            self.ask_for_tan(response)
            return True

        return False

    def __persist_fints_state(self, tan_state=None, clear:bool=False):
        """Persist the current client/dialog state to the database.
        :param tan_state: An additional TAN state to persist if given.
        :param clear: Reset all the stored states
        :return: None
        """
        self.kefiya_login.stored_client_blob = self.fints_connection.deconstruct(including_private=True)

        if tan_state and isinstance(tan_state, NeedTANResponse):
            self.kefiya_login.stored_tan_blob = tan_state.get_data()
            self.kefiya_login.stored_tan_state_decoupled = tan_state.decoupled
            self.kefiya_login.stored_dialog_blob = self.fints_connection.pause_dialog()
        else:
            self.kefiya_login.stored_tan_blob = None
            self.kefiya_login.stored_tan_state_decoupled = None
            self.kefiya_login.stored_dialog_blob = None

        self.kefiya_login.save()

    def __init_tan_mode(self, tan_mode:str=None, tan_medium:str=None, tan:str=...) -> bool:
        """
        Initializes the TAN mode to use. If there are multiple TAN mechanisms available, the user is asked to choose one (if no choise is permitted).

        :param tan_mode: The name of the TAN mechanism to use (choice was already made, if permitted)
        :param tan_medium: The name of the TAN medium (on several devices, ...) to use (choice was already made, if permitted)
        :return bool: Indicates if initialization was complete or should be stopped (because user interaction is required)
        """
        if not self.fints_connection.get_current_tan_mechanism():
            self.interactive.show_progress_realtime(
                _("Initialise TAN settings"), 20, reload=False
            )

            self.fints_connection.fetch_tan_mechanisms()

            mechanisms = self.fints_connection.get_tan_mechanisms().items()

            if len(mechanisms) == 0:
                frappe.throw(_("No TAN mechanisms available"))

            mechanism_names = ["{p.security_function}: {p.name}".format(p=m[1]) for m in mechanisms]

            # If there is only one tan mechanism available, use it without asking
            if len(mechanisms) == 1:
                tan_mode = mechanism_names[0]

            if tan_mode and tan_mode in mechanism_names:
                # set tan mechanism
                selected_mode = list(mechanisms)[mechanism_names.index(tan_mode)]
                self.fints_connection.set_tan_mechanism(selected_mode[0])
            else:
                # request tan mechanism from user
                self.interactive.request_tan_mechanism(mechanism_names)
                return False

        # discover tan medium handling
        if self.fints_connection.selected_tan_medium is None and self.fints_connection.is_tan_media_required():
            m = self.fints_connection.get_tan_media() # this request can already trigger another TAN request, which is not cool, but for other banks this makes more sense hopefully
            medium_names = None

            if len(m[1]) == 1:
                self.fints_connection.set_tan_medium(m[1][0])
            elif len(m[1]) == 0:
                # This is a workaround for when the dialog already contains return code 3955.
                # This occurs with e.g. Sparkasse Heidelberg, which apparently does not require us to choose a
                # medium for pushTAN but is totally fine with keeping "" as a TAN medium.
                self.fints_connection.selected_tan_medium = ""
            elif tan_medium and tan_medium in [mm.tan_medium_name for mm in m[1]]:
                self.fints_connection.set_tan_medium(next(mm for mm in m[1] if mm.tan_medium_name == tan_medium))
            else:
                # Multiple tan media available. Prompt user
                medium_names = []
                for mm in m[1]:
                    medium_names.append("Medium {p.tan_medium_name}: Phone no. {p.mobile_number_masked}, Last used {p.last_use}".format(p=mm))

                self.interactive.request_tan_mechanism([tan_mode], medium_names)
                return False

            # if the request already claimed a tan, persist state and ask for tan
            if self.fints_connection.init_tan_response and self.fints_connection._standing_dialog:
                # (Only!) If the tan request opened a dialog, which can be paused for later (continue after user-interaction)
                # If not, it needs to be skipped (leads to multiple requests on the phone, but there is now option to persist the state, and it works)
                self.ask_for_tan(self.fints_connection.init_tan_response, possible_tan_modes=[tan_mode], possible_tan_mediums=medium_names)
                return False

        return True

    def ask_for_tan(self, response, *, decoupled=None, possible_tan_modes=None, possible_tan_mediums=None):
        if response:
            self.__persist_fints_state(response)

        challenge = tan_challenge(response)

        if response.decoupled if decoupled is None else decoupled:
            self.interactive.request_mfa_confirmation(possible_tan_modes=possible_tan_modes, possible_tan_mediums=possible_tan_mediums, challenge=challenge)
        else:
            self.interactive.request_tan(possible_tan_modes=possible_tan_modes, possible_tan_mediums=possible_tan_mediums, challenge=challenge)

    def __fetch_fints_accounts(self) -> bool:
        """Fetch FinTS Accounts.

        :return: True on success. False or an exception otherwise.
        """
        if hasattr(self, 'fints_accounts'):
            return True

        if self.kefiya_login.iban_list:
            cached_accounts = json.loads(self.kefiya_login.iban_list)
            if cached_accounts and isinstance(cached_accounts[0], dict):
                self.fints_accounts = [frappe._dict(acc) for acc in cached_accounts]
                return True

        error_log = frappe._dict()
        try:
            with log_bank_traffic_on_error(self.fints_connection, _("Kefiya: Could not load accounts")) as error_log, \
                    self.trusted_client_context() as client:
                self.interactive.show_progress_realtime(
                    _("Loading accounts"), 30, reload=False
                )

                accounts_response = client.get_sepa_accounts()
                if self.is_tan_required_and_requested(accounts_response):
                    return False

                self.__accept_fints_accounts(accounts_response)

                # Reading the accounts is part of the first initialization. So after this was successful, the
                # client state can be persisted for future use.
                self.__persist_fints_state()

                self.interactive.show_progress_realtime(
                    _("Loading accounts completed"), 100, reload=True
                )
                return True

        except TanInteractionRequired:
            raise
        except LOGIN_ERRORS as e:
            throw_login_rejected(self.name, e, error_log)
        except Exception as e:
            if error_log.bank_errors:
                # e.g. DKB ends the dialog with 9800 and says why (9040: chipTAN
                # resync needed); fints goes on anyway and only gets HTTP 400 back
                message = bank_refusal_message(_("Your bank refused to load the accounts:"), error_log)
            else:
                message = _("Could not load sepa accounts with error:<br>{0}").format(
                    frappe.utils.escape_html(str(e))
                )
                if error_log.name:
                    message += error_log_link(error_log.name)
            frappe.throw(message)

        return False

    def __accept_fints_accounts(self, accounts):
        """Keep the accounts the bank sent, and their IBANs on the login."""
        self.fints_accounts = accounts
        self.kefiya_login.iban_list = json.dumps(
            [a.iban for a in accounts if getattr(a, "iban", None)]
        )

    def __get_fints_account_by_key(self, key, value):
        if not value:
            return None

        for acc in self.fints_accounts:
            if isinstance(acc, dict):
                if acc.get(key) == value:
                    return acc
            else:
                try:
                    if getattr(acc, key) == value:
                        return acc
                except AttributeError:
                    frappe.throw(_(
                        "SEPA account object has no key '{0}'"
                    ).format(key))

        # Account can be None
        return None


    @staticmethod
    def get_kefiya_import_file_content(kefiya_import):
        """Get Kefiya Import json file content as json.

        :param kefiya_import: kefiya_import doc
        :type kefiya_import: kefiya_import doc
        :return: Transaction from file as json object list
        """
        if kefiya_import.file_url:
            content = get_file(kefiya_import.file_url)[1]
            # Check content hash for file manipulations
            if kefiya_import.file_hash == get_content_hash(content):
                return json.loads(
                    content,
                    strict=False
                )
            else:
                raise ValueError('File hash does not match')
        else:
            return []

    def get_fints_connection(self):
        """Get the FinTS Connection object.

        :return: FinTS3PinTanClient
        """
        return self.fints_connection

    def get_fints_accounts(self):
        """Get FinTS Accounts.

        :return: List of SEPAAccount objects.
        """
        return self.fints_accounts

    def get_fints_account_by_iban(self, iban):
        """Get FinTS account by iban number.

        :param iban: bank iban number
        :type iban: str
        :return: SEPAAccount
        """
        return self.__get_fints_account_by_key("iban", iban)

    def get_fints_account_by_nr(self, account_nr):
        """Get FinTS account by account number.

        :param account_nr: bank account number
        :type account_nr: str
        :return: SEPAAccount
        """
        return self.__get_fints_account_by_key(
            "accountnumber",
            account_nr
        )

    def get_fints_transactions(self, start_date=None, end_date=None):
        """Get FinTS transactions.

        Defaults to the last 90 days up to yesterday. Older history can be
        requested; whether the bank serves it is up to the bank (PSD2).

        :param start_date: Date to start the fetch
        :param end_date: Date to end the fetch
        :type start_date: date
        :type end_date: date
        :return: Transaction as json object list
        """
        if start_date is None:
            start_date = now_datetime().date() - relativedelta(days=90)

        if end_date is None:
            end_date = now_datetime().date() - relativedelta(days=1)

        account = self.get_fints_account_by_iban(
            self.kefiya_login.account_iban)
        return fetch_fints_transactions(
            self.fints_connection, account, start_date, end_date
        )

    def import_fints_transactions(self, kefiya_import):
        """Create Bank Transactions from the FinTS transactions of the login's accounts.

        :param kefiya_import: kefiya_import doc name
        :type kefiya_import: str
        :return: The booked and pending transactions and the new Bank Transactions
        """
        from .fints_import import import_or_explain

        return import_or_explain(self, kefiya_import)


class FinTSInteractive:
    def __init__(self, configuration, kefiya_login=None):
        # the TAN prompt names it, as the answer goes to the login, also
        # when the prompt came from an import or the schedule
        self.kefiya_login = kefiya_login
        if not configuration:
            self.docname = None
            self.enabled = False
            self.kefiya_import = None
        else:
            self.docname = configuration["docname"]
            self.enabled = configuration["enabled"]
            self.kefiya_import = configuration.get("kefiya_import")
        self.progress = 0

    def set_interactive_mode(self, enable):
        """Turn on/off interactive mode.

        :param enable: Turn on/off interactive mode
        :type enable: bool
        :return: None
        """
        self.enabled = enable

    def get_interactive_mode(self):
        """Get interactive mode.

        :return: bool
        """
        return self.enabled

    def show_progress_realtime(self, message, progress, reload=False):
        """Show a progressbar on client side.

        :param message: Message to display under the bar
        :param progress: 0 - 100
        :param reload: Reload the doc form, , defaults to False
        :type message: str
        :type progress: int
        :type reload: bool, optional
        :return: None
        """
        if self.enabled:
            frappe.publish_realtime(
                "fints_progressbar", {
                    "progress": progress,
                    "docname": self.docname,
                    "message": message,
                    "reload": reload
                }, user=frappe.session.user)

    def request_tan_mechanism(self, possible_tan_modes=None, possible_tan_mediums=None):
        """Request tan mechanism from user.

        :param possible_tan_modes: List of tan mechanisms
        :type mechanisms: list
        :return: None
        """
        self.request_tan_prompt(possible_tan_modes, possible_tan_mediums)

    def request_tan(self, possible_tan_modes=None, possible_tan_mediums=None, challenge=None):
        """Request a TAN from user

        :param challenge: The bank's challenge text and image, see tan_challenge()
        :return: None
        """
        self.request_tan_prompt(possible_tan_modes, possible_tan_mediums, request_tan=True, challenge=challenge)

    def request_mfa_confirmation(self, possible_tan_modes=None, possible_tan_mediums=None, challenge=None):
        """Request a solved MFA challenge from the user

        :param challenge: The bank's challenge text and image, see tan_challenge()
        :return: None
        """
        self.request_tan_prompt(possible_tan_modes, possible_tan_mediums, request_mfa_confirmation=True, challenge=challenge)

    def request_tan_prompt(self, possible_tan_modes, possible_tan_mediums=None, *, request_tan=False, request_mfa_confirmation=False, challenge=None):
        """Request tan mechanism from user.

        :param possible_tan_modes: List of tan mechanisms
        :type mechanisms: list
        :param challenge: The bank's challenge text and image, see tan_challenge()
        :return: None
        """
        if self.enabled:
            params = {
                        "docname": self.docname,
                        "kefiya_login": self.kefiya_login,
                        "kefiya_import": self.kefiya_import,
                        "possible_tan_modes": possible_tan_modes,
                        "possible_tan_mediums": possible_tan_mediums,
                        "challenge": challenge,
                    }

            if request_tan:
                params["tan_required"] = True

            elif request_mfa_confirmation:
                params["mfa_required"] = True

            frappe.publish_realtime("fints_tan_interaction_required", params, user=frappe.session.user)

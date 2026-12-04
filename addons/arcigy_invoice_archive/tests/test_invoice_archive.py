import hashlib
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import AccessError
from odoo.tests import tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.addons.arcigy_invoice_archive.models.invoice_archive import ACTIVITY_SUMMARY, ArcigyInvoiceArchive
from odoo.addons.arcigy_invoice_archive.models.storage import RemoteFileExists, StorageError, StorageNotConfigured


class FakeStorage:
    """Write-once folder in memory, like SftpStorage."""

    def __init__(self):
        self.files = {}
        self.down = False
        self.configured = True
        self.connections = 0
        self.root = ""

    def location(self, path):
        return "%s/%s" % (self.root, path) if self.root else path

    def __call__(self):
        if not self.configured:
            raise StorageNotConfigured("Storage Box nie je nastavený, chýba ARCIGY_INVOICE_ARCHIVE_SFTP_HOST.")
        return self

    def __enter__(self):
        if self.down:
            raise StorageError("Storage Box storagebox.example:23 nedostupný: timed out")
        self.connections += 1
        return self

    def __exit__(self, *exc):
        return False

    def read(self, path):
        return self.files.get(path)

    def put_new(self, path, data):
        if path in self.files:
            raise RemoteFileExists(path)
        self.files[path] = bytes(data)

    def replace(self, path, data, expected_sha256):
        current = self.files.get(path)
        if current is None or hashlib.sha256(current).hexdigest() != expected_sha256:
            raise StorageError("Súbor %s na Storage Boxe sa zmenil, nenahradil som ho." % path)
        self.files[path] = bytes(data)


@tagged("post_install", "-at_install")
class TestInvoiceArchive(AccountTestInvoicingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.company_data["company"]
        cls.company.arcigy_invoice_archive = True
        cls.Archive = cls.env["arcigy.invoice.archive"]

    def setUp(self):
        super().setUp()
        self.storage = FakeStorage()
        patcher = patch.object(ArcigyInvoiceArchive, "_arcigy_storage", lambda model: self.storage())
        patcher.start()
        self.addCleanup(patcher.stop)

    def _invoice(self, move_type="out_invoice", price=100.0, post=True):
        return self._create_invoice(
            move_type=move_type,
            invoice_date=fields.Date.from_string("2026-12-04"),
            partner_id=self.partner_a.id,
            invoice_line_ids=[Command.create({"name": "Arcigy", "quantity": 1, "price_unit": price, "tax_ids": []})],
            post=post,
        )

    def _run_cron(self):
        self.Archive._cron_archive_invoices()

    def _file_of(self, invoice):
        return "2026/%s.pdf" % invoice.name.replace("/", "-")

    def test_posted_invoice_is_stored_as_the_pdf_sent_to_the_client(self):
        invoice = self._invoice()

        self._run_cron()

        record = invoice.arcigy_archive_ids
        self.assertEqual(record.state, "done")
        self.assertEqual(record.remote_path, self._file_of(invoice))
        self.assertEqual(self.storage.files[record.remote_path], invoice.invoice_pdf_report_id.raw,
                         "The archive holds the invoice's official PDF, the one the Send wizard attaches.")
        self.assertFalse(invoice.is_move_sent, "Creating the PDF for the archive does not mark the invoice as sent.")
        self.assertTrue(invoice.highlight_send_button, "Send stays the main button until the invoice is sent.")
        self.assertEqual(invoice.arcigy_archive_state, "done")

    def test_sending_reuses_the_archived_pdf_and_marks_the_invoice_sent(self):
        invoice = self._invoice()
        self._run_cron()
        archived = self.storage.files[self._file_of(invoice)]

        self.env["account.move.send"]._generate_and_send_invoices(invoice, sending_methods=["manual"])

        self.assertEqual(invoice.invoice_pdf_report_id.raw, archived)
        self.assertTrue(invoice.is_move_sent)
        self.assertFalse(invoice.highlight_send_button)
        self._run_cron()
        self.assertEqual(len(self.storage.files), 1, "Sending does not create a second archived file.")

    def test_credit_note_is_stored_and_vendor_bill_is_not(self):
        credit_note = self._invoice(move_type="out_refund")
        bill = self._invoice(move_type="in_invoice")

        self._run_cron()

        self.assertEqual(credit_note.arcigy_archive_ids.state, "done")
        self.assertIn(self._file_of(credit_note), self.storage.files)
        self.assertFalse(bill.arcigy_archive_ids)

    def test_unreachable_storage_box_does_not_block_posting_and_is_retried(self):
        self.storage.down = True
        invoice = self._invoice()

        self.assertEqual(invoice.state, "posted")
        self._run_cron()

        record = invoice.arcigy_archive_ids
        self.assertEqual(record.state, "error")
        self.assertIn("nedostupný", record.last_error)
        self.assertTrue(record.next_attempt > fields.Datetime.now())
        self.assertTrue(invoice.invoice_pdf_report_id, "The PDF is kept although the upload failed.")
        self.assertEqual(invoice.arcigy_archive_state, "error")
        self.assertIn("nedostupný", invoice.arcigy_archive_message)

        self._run_cron()
        self.assertEqual(record.attempts, 1, "Before the pause ends nothing is tried again.")

        self.storage.down = False
        invoice.action_arcigy_archive_retry()  # "Skúsiť znova" on the invoice, as the accountant
        self._run_cron()
        self.assertEqual(record.state, "done")
        self.assertEqual(self.storage.files[record.remote_path], invoice.invoice_pdf_report_id.raw)

    def test_repeated_failures_raise_an_activity_that_closes_after_upload(self):
        self.storage.down = True
        invoice = self._invoice()
        record = None
        for _attempt in range(3):
            self._run_cron()
            record = invoice.arcigy_archive_ids
            record.sudo().next_attempt = fields.Datetime.now()

        self.assertEqual(record.attempts, 3)
        self.assertEqual(len(invoice.activity_ids.filtered(lambda a: a.summary == ACTIVITY_SUMMARY)), 1)

        self.storage.down = False
        self._run_cron()
        self.assertEqual(record.state, "done")
        self.assertFalse(invoice.activity_ids.filtered(lambda a: a.summary == ACTIVITY_SUMMARY))

    def test_invoice_shows_where_its_pdf_is_in_the_odoo_folder(self):
        self.storage.root = "faktury/vydane"
        invoice = self._invoice()

        self._run_cron()

        record = invoice.arcigy_archive_ids
        self.assertEqual(record.remote_path, "faktury/vydane/" + self._file_of(invoice))
        self.assertIn(self._file_of(invoice), self.storage.files)
        self.assertIn(record.remote_path, invoice.arcigy_archive_message)

    def _correct(self, invoice, price):
        invoice.button_draft()
        invoice.invoice_line_ids.price_unit = price
        invoice.action_post()
        self._run_cron()

    def test_invoice_corrected_before_the_client_got_it_keeps_only_the_issued_pdf(self):
        invoice = self._invoice(price=100.0)
        self._run_cron()

        self._correct(invoice, 120.0)

        self.assertEqual(list(self.storage.files), [self._file_of(invoice)], "No _v2 file for a PDF nobody got.")
        self.assertEqual(self.storage.files[self._file_of(invoice)], invoice.invoice_pdf_report_id.raw)
        current = invoice.arcigy_archive_ids.filtered(lambda r: r.state == "done")
        self.assertEqual(current.remote_path, self._file_of(invoice))
        self.assertEqual(sorted(invoice.arcigy_archive_ids.mapped("state")), ["done", "replaced"])
        self.assertEqual(invoice.arcigy_archive_state, "done")

        self.env["account.move.send"]._generate_and_send_invoices(invoice, sending_methods=["manual"])
        self.assertEqual(self.storage.files[self._file_of(invoice)], invoice.invoice_pdf_report_id.raw,
                         "The archived file is the PDF the client gets.")

    def test_invoice_corrected_after_it_was_emailed_keeps_the_sent_pdf_and_adds_a_version(self):
        invoice = self._invoice(price=100.0)
        self._run_cron()
        first_path = self._file_of(invoice)
        first = self.storage.files[first_path]
        self.partner_a.email = "client@example.com"
        self.env["account.move.send"]._generate_and_send_invoices(invoice, sending_methods=["email"])

        self._correct(invoice, 120.0)

        self.assertEqual(self.storage.files[first_path], first, "The PDF the client got is never overwritten.")
        second_path = "2026/%s_v2.pdf" % invoice.name.replace("/", "-")
        self.assertEqual(self.storage.files[second_path], invoice.invoice_pdf_report_id.raw)
        self.assertEqual(sorted(invoice.arcigy_archive_ids.mapped("remote_path")), [first_path, second_path])

    def test_replacement_interrupted_after_the_swap_is_finished_on_retry(self):
        invoice = self._invoice(price=100.0)
        self._run_cron()
        original_write = ArcigyInvoiceArchive.write
        calls = {"failed": False}

        def write_fails_once_after_swap(records, vals):
            if vals.get("state") == "replaced" and not calls["failed"]:
                calls["failed"] = True
                raise StorageError("connection lost")
            return original_write(records, vals)

        with patch.object(ArcigyInvoiceArchive, "write", write_fails_once_after_swap):
            self._correct(invoice, 120.0)
        self.assertTrue(calls["failed"])
        new = invoice.arcigy_archive_ids.filtered(lambda r: r.state == "error")
        self.assertTrue(new, "The interrupted record waits for a retry.")
        new.sudo().next_attempt = fields.Datetime.now()

        self._run_cron()

        self.assertEqual(list(self.storage.files), [self._file_of(invoice)])
        self.assertEqual(self.storage.files[self._file_of(invoice)], invoice.invoice_pdf_report_id.raw)
        self.assertEqual(sorted(invoice.arcigy_archive_ids.mapped("state")), ["done", "replaced"])

    def test_invoice_marked_sent_without_email_keeps_every_version(self):
        invoice = self._invoice(price=100.0)
        self._run_cron()
        first = self.storage.files[self._file_of(invoice)]
        self.env["account.move.send"]._generate_and_send_invoices(invoice, sending_methods=["manual"])

        self._correct(invoice, 120.0)

        self.assertEqual(self.storage.files[self._file_of(invoice)], first,
                         "Printed or downloaded: the client may have it, so it stays.")
        self.assertEqual(len(self.storage.files), 2)

    def test_an_existing_foreign_file_is_never_overwritten(self):
        invoice = self._invoice()
        foreign = b"%PDF uploaded by hand"
        self.storage.files[self._file_of(invoice)] = foreign

        self._run_cron()

        self.assertEqual(self.storage.files[self._file_of(invoice)], foreign)
        record = invoice.arcigy_archive_ids
        self.assertEqual(record.remote_path, "2026/%s_v2.pdf" % invoice.name.replace("/", "-"))
        self.assertTrue(record.note)

    def test_a_file_already_uploaded_before_a_crash_is_accepted(self):
        invoice = self._invoice()
        self._run_cron()
        record = invoice.arcigy_archive_ids
        # The upload succeeded but the transaction that recorded it was lost.
        record.sudo().write({"state": "pending", "remote_path": False, "version": 0, "next_attempt": fields.Datetime.now()})

        self._run_cron()

        self.assertEqual(record.state, "done")
        self.assertEqual(len(self.storage.files), 1)

    def test_invoices_posted_before_the_archive_was_enabled_are_backfilled(self):
        self.company.arcigy_invoice_archive = False
        older = self._invoice() + self._invoice(move_type="out_refund")
        self._run_cron()
        self.assertFalse(self.storage.files, "A company without the archive stores nothing.")

        self.company.arcigy_invoice_archive = True
        self._run_cron()

        self.assertEqual(set(older.arcigy_archive_ids.mapped("state")), {"done"})
        self.assertEqual(len(self.storage.files), 2)

    def test_invoice_reset_to_draft_before_upload_is_skipped(self):
        invoice = self._invoice()
        self.Archive._queue_new_pdfs(50)
        invoice.button_draft()

        self.Archive._upload_due(50)

        self.assertEqual(invoice.arcigy_archive_ids.state, "skipped")
        self.assertFalse(self.storage.files)

    def test_missing_configuration_is_a_visible_error(self):
        self.storage.configured = False
        invoice = self._invoice()

        self._run_cron()

        self.assertEqual(invoice.arcigy_archive_ids.state, "error")
        self.assertIn("nie je nastavený", invoice.arcigy_archive_ids.last_error)
        self.assertEqual(hashlib.sha256(invoice.invoice_pdf_report_id.raw).hexdigest(), invoice.arcigy_archive_ids.sha256)

    def test_archive_records_cannot_be_edited_by_accountants(self):
        invoice = self._invoice()
        self._run_cron()

        with self.assertRaises(AccessError):
            invoice.arcigy_archive_ids.write({"remote_path": "2026/other.pdf"})
        with self.assertRaises(AccessError):
            invoice.arcigy_archive_ids.unlink()

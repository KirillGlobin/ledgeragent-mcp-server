"""Verify that different document types use the same MCP and HTTP methods."""
import asyncio
from base64 import encodebytes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

from mcp import ClientSession
from mcp.client.stdio import stdio_client, StdioServerParameters
from pypdf import PdfReader, PdfWriter

ORG = "11111111-1111-4111-8111-111111111111"
DOC = "22222222-2222-4222-8222-222222222222"
ERROR_ID = "33333333-3333-4333-8333-333333333333"
PDF = b"%PDF-1.4\nfixture\n%%EOF"
VAT_XML = '<?xml version="1.0" encoding="windows-1251"?><Файл ИдФайл="NO_NDS_test" />'.encode("cp1251")
RECONCILIATION = "АктСверкиВзаиморасчетов"
DEBT_OFFSET = "КорректировкаДолга"
OFFSET = {
    "mode": "mutual_offset", "date": "2026-12-01", "counterparty_id": ERROR_ID, "amount": 25.65,
    "debit": {"document_type": "РеализацияТоваровУслуг", "document_id": DOC,
              "contract_id": ERROR_ID, "expected_balance": 40.12},
    "credit": {"document_type": "ПоступлениеТоваровУслуг", "document_id": ERROR_ID,
               "contract_id": DOC, "expected_balance": 30.34},
}
TYPES = (
    ("СчетНаОплатуПокупателю", "invoice"),
    ("РеализацияТоваровУслуг", "service_act"),
    (RECONCILIATION, "reconciliation_act"),
)
ACCRUAL_TYPE = "ПланВидовРасчета.Начисления"
ACT_FIELDS = {
    "Контрагент": {"type": "Справочник.Контрагенты", "id": ERROR_ID},
    "ДатаНачала": "2026-12-01",
    "ДатаОкончания": "2026-12-31",
}
REVISION = "{version1}"
TOOLS = {"find_documents", "find_references", "get_print_form", "get_print_pack", "list_print_forms", "list_document_types", "create_document",
         "update_document", "change_document_state", "list_catalog_types", "create_reference", "update_reference",
         "change_reference_state", "list_accounting_entries", "generate_account_report", "check_month_close",
         "get_month_close_plan", "close_month", "get_reposting_plan", "repost_documents",
         "print_document_register",
         "preview_bank_statement", "import_bank_statement", "get_overdue_settlements", "import_primary_documents",
         "check_primary_documents", "get_inventory_balance", "get_fixed_asset_location"}
CONNECTOR = Path(__file__).resolve().parents[1] / "connector/server.py"


def single_page_pdf(width):
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=800)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


class FixtureServer(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def respond(self, payload, mime_type="application/json", status=200):
        self.send_response(status)
        self.send_header("Content-Type", mime_type)
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode() if mime_type == "application/json" else payload)

    def path_and_query(self):
        url = urlsplit(self.path)
        assert url.path.startswith("/bp/hs/ledger-agent/v2/")
        assert self.headers["Authorization"] == "Basic cWE6ZmFrZQ=="
        return url.path, {key: values[0] for key, values in parse_qs(url.query).items()}

    def do_GET(self):
        path, query = self.path_and_query()
        if path.endswith("/document-types"):
            self.respond({"document_types": [
                dict(document_type=kind, title=kind, print_forms=[dict(id=form, title=form)],
                     create_fields=[], create_table_parts=[], update_fields=[])
                for kind, form in TYPES
            ]})
        elif path.endswith("/references"):
            if query.get("catalog_type") == ACCRUAL_TYPE:
                assert query == dict(catalog_type=ACCRUAL_TYPE, reference_id=DOC, limit="20", offset="0")
                self.respond(dict(catalog_type=ACCRUAL_TYPE, next_offset=None,
                                  items=[dict(id=DOC, name="Оплата по окладу", code="01")]))
                return
            assert "%20" in self.path and "+" not in self.path
            assert query == dict(catalog_type="Организации", query="Лаборатория Б", reference_id=ORG,
                                 limit="1", offset="0")
            self.respond(dict(catalog_type="Организации", next_offset=None,
                              items=[dict(id=ORG, name="Лаборатория Б", code="01", has_default_bank_account=True)]))
        elif path.endswith("/print"):
            form = dict(TYPES)[query["document_type"]]
            if "form" in query:
                if query["form"] in ("delivery_note", "upd"):
                    assert set(query) == {"document_type", "organization_id", "form"}
                    self.respond(single_page_pdf({"delivery_note": 400, "upd": 500}[query["form"]]), "application/pdf")
                    return
                if query["form"] == "contract_text":
                    assert query["document_type"] == TYPES[0][0] and query["template_id"] == ERROR_ID
                    assert self.headers["Accept"] == "text/html"
                    self.respond({"error": "contract_template_required"}, status=422)
                    return
                if query["form"] == "unavailable":
                    self.respond({"error": "print_unavailable"}, status=422)
                    return
                assert query["form"] == form
                self.respond(PDF, "application/pdf")
            else:
                assert query == dict(document_type=RECONCILIATION, organization_id=ORG)
                self.respond(dict(
                    id=DOC, document_type=RECONCILIATION, organization_id=ORG,
                    print_forms=[dict(id=form, title="Акт сверки", can_request=True)],
                ))
        elif path.endswith("/document-register"):
            assert query == dict(document_type="ПоступлениеНаРасчетныйСчет", organization_id=ORG,
                                 date_from="2026-12-01", date_to="2026-12-31")
            self.respond(PDF, "application/pdf")
        elif path.endswith("/month-close-readiness"):
            assert query == dict(organization_id=ORG, month="2026-12-01", limit="1", offset="0")
            self.respond(dict(
                organization_id=ORG, month="2026-12-01", date_to="2026-12-31",
                accounting_policy_configured=True, tax_system_configured=False,
                changes_blocked_on_month_start=None, changes_blocked_on_month_end=None,
                sequence=None,
                last_saved_close_result=dict(month="2026-11-01", recorded_at="2026-12-01T10:00:00", completed=True),
                close_result_readable=True,
                scanned_document_types=["РеализацияТоваровУслуг"], restricted_document_types=[],
                unposted_documents=[dict(document_type="РеализацияТоваровУслуг", document_id=DOC,
                                         date="2026-12-01T12:00:00", number="123")],
                next_offset=1, scan_limit_reached=False,
            ))
        elif path.endswith("/accounting-entries") or path.endswith("/account-report"):
            scope = dict(organization_id=ORG, account="62.01", date_from="2026-12-01",
                         date_to="2026-12-31", counterparty_id=DOC)
            report = query.pop("report", None)
            if report == "vat_return_draft":
                correction = query.pop("vat_return_correction_number", None)
                selector = {"report_document_id": DOC} if correction is None else {}
                assert query == dict(organization_id=ORG, date_from="2026-10-01", date_to="2026-12-31",
                                     vat_return_section="xml", offset="0", limit="30", **selector)
                if correction == "2":
                    self.respond({"error": "vat_return_ambiguous"}, status=409)
                    return
                assert correction in (None, "1")
                metadata = {} if correction is None else dict(
                    correction_number=1, section_relevance=[{"section": "8.1", "code": 0}],
                )
                self.respond(dict(
                    organization_id=ORG, date_from=query["date_from"], date_to=query["date_to"], account=None,
                    counterparty_id=None, report=report, report_name="РегламентированныйОтчетНДС",
                    row_count=0, column_count=0, next_offset=None, rows=[],
                    vat_return=dict(id=DOC, number="", form="ФормаОтчета2026Кв1", section="xml", accrued=60,
                                    deductions=201, payable=0, refundable=141, export_error_count=0, **metadata),
                    xml_files=[dict(name="NO_NDS_test.xml",
                                    content=encodebytes(VAT_XML).decode("ascii").replace("\n", "\r\n"))],
                ))
                return
            assert query == {**scope, "offset": "0", "limit": "30"}
            if report:
                assert report == "trial_balance"
                self.respond(dict(**scope, next_offset=None, report=report,
                                  report_name="ОборотноСальдоваяВедомостьПоСчету", row_count=1, column_count=1,
                                  rows=[{"row": 1, "cells": [{"column": 1, "text": "25,65", "number": 25.65}]}]))
            else:
                self.respond(dict(**scope, next_offset=None, register_name="Хозрасчетный",
                                  entries=[dict(period="2026-12-01T10:00:00", registrar=None, line_number=1,
                                                debit_account="62.01", credit_account="90.01", amount=25.65,
                                                description="Тест", debit_analytics=[None], credit_analytics=[None])]))
        else:
            assert path.endswith("/documents") and query["limit"] == "1"
            doc = dict(id=DOC, organization_id=ORG, document_type=query["document_type"], number="123",
                       date="2026-12-01T12:00:00", amount=2468.5, currency="руб.", posted=False, comment="draft")
            if query.get("include_details"):
                assert query["include_details"] == "true" and query["document_id"] == DOC
                doc.update(revision=REVISION, fields={"Дата": "2026-12-01T12:00:00", "СуммаДокумента": 2468.5},
                           table_parts={"items": [{"line_number": 1, "fields": {"Цена": 1234.25}}]})
            self.respond({"documents": [doc], "next_offset": 1})

    def do_POST(self):
        path, query = self.path_and_query()
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if query["document_type"] == "РегламентированныйОтчет":
            assert path.endswith("/documents") and query["organization_id"] == ORG
            assert payload == dict(document_id=DOC, fill_from_accounting=True, vat_return_correction_number=2,
                                   fields={"ДатаНачала": "2026-07-01", "ДатаОкончания": "2026-09-30"})
            self.respond(dict(id=DOC, organization_id=ORG, document_type=query["document_type"],
                              number="123", posted=False, correction_number=2), status=201)
            return
        if query["document_type"] == DEBT_OFFSET:
            assert query["organization_id"] == ORG
            if path.endswith("/documents"):
                assert payload == dict(document_id=DOC, debt_offset=OFFSET)
                self.respond(dict(id=DOC, organization_id=ORG, document_type=DEBT_OFFSET,
                                  number="123", posted=False), status=201)
            else:
                assert path.endswith(f"/documents/{DOC}/state")
                assert payload == dict(action="post", expected_revision=REVISION,
                                       expected_offset_balances={"debit": 40.12, "credit": 30.34})
                self.respond({"error": "debt_offset_balances_changed"}, status=409)
            return
        if "fill_from_accounting" in payload:
            assert path.endswith("/documents") and query == {"document_type": RECONCILIATION, "organization_id": ORG}
            assert payload == dict(document_id=DOC, fields=ACT_FIELDS, fill_from_accounting=True)
            self.respond(dict(id=DOC, organization_id=ORG, document_type=RECONCILIATION,
                              number="123", posted=False), status=201)
            return
        if "base_document" in payload:
            assert path.endswith("/documents") and query["document_type"] == TYPES[0][0]
            assert payload == {"document_id": DOC, "base_document": {"document_type": TYPES[1][0], "document_id": ERROR_ID}}
            self.respond(dict(id=DOC, organization_id=ORG, document_type=query["document_type"],
                              number="123", posted=False), status=201)
            return
        if path.endswith("/state"):
            assert payload == dict(action="mark_for_deletion", expected_revision=REVISION)
            self.respond(dict(id=DOC, organization_id=ORG, document_type=query["document_type"],
                              number="123", posted=False, marked_for_deletion=True))
            return
        if path.endswith("/update"):
            if "expected_revision" in payload:
                assert payload == dict(expected_revision=REVISION, fields={"Дата": "2026-12-01T13:00:00"},
                                       table_parts={"items": [
                                           {"action": "update", "line_number": 1, "fields": {"Цена": 15}},
                                       ]})
            else:
                assert payload == dict(expected_fields={"comment": "draft"}, fields={"comment": "changed"})
            document_id = path.split("/")[-2]
        else:
            assert payload["table_parts"]["items"][0]["quantity"] == 2
            document_id = payload["document_id"]
            comment = payload["fields"].get("comment")
            if comment == "blocked":
                self.respond(dict(error="invoice_sbp_read_required", error_id=ERROR_ID,
                                  message="private backend string", stack="private backend stack"), status=403)
                return
            if comment == "unexpected":
                self.respond(dict(error="internal_error", error_id=ERROR_ID, message="private backend string",
                                  messages=[{"text": "private backend exception"}]),
                             status=500)
                return
            if comment == "validation":
                self.respond(dict(error="validation_failed", message="private backend string", fields=["Организация"],
                                  messages=[{"text": "Укажите ИНН плательщика.\nЗаполните реквизиты.",
                                             "field": "Организация"}]), status=422)
                return
            if comment == "number conflict":
                self.respond(dict(error="document_number_conflict", error_id=ERROR_ID, fields=["Номер"]),
                             status=409)
                return
            if comment == "unknown":
                self.respond(dict(error="private backend code", error_id=ERROR_ID, message="private backend string"),
                             status=500)
                return
            if comment == "publication":
                self.respond(b"private backend page", "text/plain", status=403)
                return
        self.respond(dict(id=document_id, organization_id=ORG, document_type=query["document_type"],
                          number="123", posted=False))


class ToolContract(unittest.TestCase):
    def test_generic_document_tools(self):
        async def exercise(env):
            params = StdioServerParameters(command=sys.executable, args=[str(CONNECTOR)], env=env)
            async with asyncio.timeout(30), stdio_client(params) as (read, write), ClientSession(read, write) as mcp:
                await mcp.initialize()
                tools = {tool.name: tool for tool in (await mcp.list_tools()).tools}
                self.assertEqual(set(tools), TOOLS)
                self.assertTrue(tools["find_documents"].annotations.read_only_hint)
                self.assertTrue(tools["find_references"].annotations.read_only_hint)
                self.assertTrue(tools["create_document"].annotations.idempotent_hint)
                self.assertTrue(tools["update_document"].annotations.destructive_hint)
                catalogue = await mcp.call_tool("list_document_types", {})
                self.assertFalse(catalogue.is_error, catalogue.content)
                advertised_forms = [
                    (item["document_type"], item["print_forms"][0]["id"])
                    for item in catalogue.structured_content["document_types"]
                ]
                self.assertEqual(advertised_forms, list(TYPES))
                self.assertTrue(tools["list_print_forms"].annotations.read_only_hint)
                report_schema = tools["generate_account_report"].input_schema
                self.assertIn("express_check", report_schema["properties"]["report"]["enum"])
                self.assertIn("month_close_calculation", report_schema["properties"]["report"]["enum"])
                self.assertIn("calculation", report_schema["properties"])
                self.assertNotIn("calculation", report_schema["required"])
                self.assertIn("vat_purchase_book", report_schema["properties"]["report"]["enum"])
                self.assertIn("vat_sales_book", report_schema["properties"]["report"]["enum"])
                self.assertIn("vat_reconciliation", report_schema["properties"]["report"]["enum"])
                self.assertIn("vat_return_draft", report_schema["properties"]["report"]["enum"])
                self.assertIn("report_document_id", report_schema["properties"])
                self.assertIn("vat_return_section", report_schema["properties"])
                self.assertIn("vat_book_section", report_schema["properties"])
                self.assertNotIn("vat_book_section", report_schema["required"])
                close_schema = tools["close_month"].input_schema
                self.assertIn("operations", close_schema["properties"])
                self.assertNotIn("operations", close_schema["required"])
                per_document = await mcp.call_tool("list_print_forms", {
                    "document_type": RECONCILIATION, "organization_id": ORG, "document_id": DOC,
                })
                self.assertFalse(per_document.is_error, per_document.content)
                self.assertTrue(per_document.structured_content["print_forms"][0]["can_request"])
                self.assertEqual(per_document.structured_content["print_forms"][0]["id"], "reconciliation_act")
                references = await mcp.call_tool("find_references", {
                    "catalog_type": "Организации", "query": "Лаборатория Б", "reference_id": ORG, "limit": 1,
                })
                self.assertFalse(references.is_error, references.content)
                item, = references.structured_content["items"]
                self.assertEqual(item["id"], ORG)
                self.assertIs(item["has_default_bank_account"], True)
                accruals = await mcp.call_tool("find_references", {"catalog_type": ACCRUAL_TYPE, "reference_id": DOC})
                self.assertFalse(accruals.is_error, accruals.content)
                self.assertEqual(accruals.structured_content["catalog_type"], ACCRUAL_TYPE)
                self.assertEqual(accruals.structured_content["items"][0]["id"], DOC)
                scope = dict(organization_id=ORG, account="62.01", date_from="2026-12-01",
                             date_to="2026-12-31", counterparty_id=DOC)
                entries = await mcp.call_tool("list_accounting_entries", scope)
                self.assertFalse(entries.is_error, entries.content)
                self.assertEqual(entries.structured_content["entries"][0]["amount"], "25.65")
                report = await mcp.call_tool("generate_account_report", {**scope, "report": "trial_balance"})
                self.assertFalse(report.is_error, report.content)
                self.assertEqual(report.structured_content["rows"][0]["cells"][0]["number"], "25.65")
                vat_args = {
                    "organization_id": ORG, "date_from": "2026-10-01", "date_to": "2026-12-31",
                    "report": "vat_return_draft", "vat_return_section": "xml",
                }
                vat_export = await mcp.call_tool("generate_account_report", {**vat_args, "report_document_id": DOC})
                self.assertFalse(vat_export.is_error, vat_export.content)
                self.assertNotIn("xml_files", vat_export.structured_content)
                saved_package = vat_export.structured_content["xml_package"]
                self.assertEqual(saved_package["files"], ["NO_NDS_test.xml"])
                with ZipFile(saved_package["path"]) as archive:
                    self.assertEqual(archive.read("NO_NDS_test.xml"), VAT_XML)
                correction = await mcp.call_tool(
                    "generate_account_report", {**vat_args, "vat_return_correction_number": 1},
                )
                self.assertFalse(correction.is_error, correction.content)
                self.assertEqual(correction.structured_content["vat_return"]["correction_number"], 1)
                self.assertEqual(correction.structured_content["vat_return"]["section_relevance"],
                                 [{"section": "8.1", "code": 0}])
                with ZipFile(correction.structured_content["xml_package"]["path"]) as archive:
                    self.assertEqual(archive.read("NO_NDS_test.xml"), VAT_XML)
                ambiguous = await mcp.call_tool(
                    "generate_account_report", {**vat_args, "vat_return_correction_number": 2},
                )
                self.assertTrue(ambiguous.is_error, ambiguous.content)
                self.assertIn("vat_return_ambiguous", str(ambiguous.content))
                for selectors in ({}, {"report_document_id": DOC, "vat_return_correction_number": 0}):
                    bad_selection = await mcp.call_tool("generate_account_report", {**vat_args, **selectors})
                    self.assertTrue(bad_selection.is_error, bad_selection.content)
                create_vat = await mcp.call_tool("create_document", {
                    "document_type": "РегламентированныйОтчет", "organization_id": ORG, "document_id": DOC,
                    "fill_from_accounting": True, "vat_return_correction_number": 2,
                    "fields": {"ДатаНачала": "2026-07-01", "ДатаОкончания": "2026-09-30"},
                })
                self.assertFalse(create_vat.is_error, create_vat.content)
                self.assertEqual(create_vat.structured_content["correction_number"], 2)
                readiness = await mcp.call_tool("check_month_close", {
                    "organization_id": ORG, "month": "2026-12-01", "limit": 1,
                })
                self.assertFalse(readiness.is_error, readiness.content)
                self.assertIsNone(readiness.structured_content["changes_blocked_on_month_start"])
                self.assertIs(readiness.structured_content["tax_system_configured"], False)
                self.assertEqual(readiness.structured_content["unposted_documents"][0]["document_id"], DOC)
                self.assertEqual(readiness.structured_content["next_offset"], 1)
                self.assertEqual(readiness.structured_content["last_saved_close_result"]["month"], "2026-11-01")
                for kind, form in TYPES:
                    args = dict(organization_id=ORG, document_type=kind)
                    result = await mcp.call_tool("find_documents", {**args, "limit": 1})
                    self.assertFalse(result.is_error, result.content)
                    self.assertEqual(result.structured_content["documents"][0]["document_type"], kind)
                    self.assertEqual(result.structured_content["next_offset"], 1)
                    exported = await mcp.call_tool("get_print_form", {**args, "document_id": DOC, "form": form})
                    self.assertFalse(exported.is_error, exported.content)
                    self.assertEqual(Path(exported.structured_content["path"]).read_bytes(), PDF)
                pack_args = dict(organization_id=ORG, document_type=TYPES[1][0], document_id=DOC)
                selected = ["delivery_note", "upd", "delivery_note"]
                pack = await mcp.call_tool("get_print_pack", {**pack_args, "forms": selected})
                self.assertFalse(pack.is_error, pack.content)
                self.assertEqual(pack.structured_content["forms"], selected)
                paths = Path(env["LEDGER_OUTPUT_DIR"])
                pages = PdfReader(pack.structured_content["path"]).pages
                self.assertEqual([int(page.mediabox.width) for page in pages], [400, 500, 400])
                previous_files = set(paths.iterdir())
                pack = await mcp.call_tool("get_print_pack", {**pack_args, "forms": ["delivery_note", "unavailable"]})
                self.assertTrue(pack.is_error)
                self.assertIn("HTTP 422 [print_unavailable]", pack.content[0].text)
                self.assertEqual(set(paths.iterdir()), previous_files)
                register = await mcp.call_tool("print_document_register", {
                    "document_type": "ПоступлениеНаРасчетныйСчет", "organization_id": ORG,
                    "date_from": "2026-12-01", "date_to": "2026-12-31",
                })
                self.assertFalse(register.is_error, register.content)
                self.assertEqual(register.structured_content["organization_id"], ORG)
                self.assertEqual(Path(register.structured_content["path"]).read_bytes(), PDF)
                args = dict(organization_id=ORG, document_type=TYPES[0][0], document_id=DOC)
                contract = await mcp.call_tool("get_print_form", {
                    **args, "form": "contract_text", "template_id": ERROR_ID,
                })
                self.assertTrue(contract.is_error, contract.content)
                self.assertIn("HTTP 422 [contract_template_required]", contract.content[0].text)
                draft_args = {
                    **args, "fields": {"tax_mode": "no_vat"},
                    "table_parts": {"items": [{"item_id": DOC, "quantity": 2, "unit_price": 1234}]},
                }
                created = await mcp.call_tool("create_document", draft_args)
                self.assertFalse(created.is_error, created.content)
                base_document = {"document_type": TYPES[1][0], "document_id": ERROR_ID}
                based = await mcp.call_tool("create_document", {**args, "base_document": base_document})
                self.assertFalse(based.is_error, based.content)
                self.assertFalse(based.structured_content["posted"])
                mixed = await mcp.call_tool("create_document", {**draft_args, "base_document": base_document})
                self.assertTrue(mixed.is_error)
                act_args = {**args, "document_type": RECONCILIATION, "fields": ACT_FIELDS, "fill_from_accounting": True}
                filled = await mcp.call_tool("create_document", act_args)
                self.assertFalse(filled.is_error, filled.content)
                self.assertEqual(filled.structured_content["document_type"], RECONCILIATION)
                self.assertFalse(filled.structured_content["posted"])
                for override in (
                    {"document_type": TYPES[0][0]},
                    {"table_parts": {"ПоДаннымОрганизации": [{"Дебет": 15}]}},
                    {"base_document": base_document},
                ):
                    rejected = await mcp.call_tool("create_document", {**act_args, **override})
                    self.assertTrue(rejected.is_error)
                    self.assertIn("Автозаполнение доступно для акта сверки", rejected.content[0].text)
                for comment, status, code in (
                    ("blocked", 403, "invoice_sbp_read_required"),
                    ("unexpected", 500, "internal_error"),
                    ("unknown", 500, None),
                    ("publication", 403, None),
                    ("validation", 422, "validation_failed"),
                    ("number conflict", 409, "document_number_conflict"),
                ):
                    result = await mcp.call_tool("create_document", {
                        **draft_args, "fields": {"tax_mode": "no_vat", "comment": comment},
                    })
                    self.assertTrue(result.is_error)
                    message = result.content[0].text
                    self.assertIn(f"HTTP {status}", message)
                    self.assertNotIn("private backend", message)
                    if code:
                        self.assertIn(code, message)
                        if comment != "validation":
                            self.assertIn(ERROR_ID, message)
                    else:
                        self.assertNotIn(ERROR_ID, message)
                    if comment == "blocked":
                        self.assertIn("чтение настроек подключения к СБП", message)
                    if comment == "publication":
                        self.assertIn("права учётной записи на метод HTTP-сервиса", message)
                    if comment == "validation":
                        self.assertIn("Укажите ИНН плательщика. Заполните реквизиты.", message)
                        self.assertIn("Организация", message)
                    if comment == "number conflict":
                        self.assertIn("Номер", message)
                changed = await mcp.call_tool("update_document", {
                    **args, "expected_fields": {"comment": "draft"}, "fields": {"comment": "changed"},
                })
                self.assertFalse(changed.is_error, changed.content)
                details = await mcp.call_tool("find_documents", {**args, "limit": 1, "include_details": True})
                self.assertFalse(details.is_error, details.content)
                self.assertEqual(details.structured_content["documents"][0]["amount"], "2468.5")
                self.assertEqual(details.structured_content["documents"][0]["fields"]["СуммаДокумента"], 2468.5)
                self.assertEqual(details.structured_content["documents"][0]["table_parts"]["items"][0]["fields"]["Цена"], 1234.25)
                detail, = details.structured_content["documents"]
                edited = await mcp.call_tool("update_document", {
                    **args, "expected_revision": detail["revision"], "fields": {"Дата": "2026-12-01T13:00:00"},
                    "table_parts": {"items": [{"action": "update", "line_number": 1, "fields": {"Цена": 15}}]},
                })
                self.assertFalse(edited.is_error, edited.content)
                state = await mcp.call_tool("change_document_state", {
                    **args, "expected_revision": detail["revision"], "action": "mark_for_deletion",
                })
                self.assertFalse(state.is_error, state.content)
                self.assertIs(state.structured_content["marked_for_deletion"], True)
                offset_scope = {**args, "document_type": DEBT_OFFSET}
                offset_request = {**offset_scope, "debt_offset": OFFSET}
                offset = await mcp.call_tool("create_document", offset_request)
                self.assertFalse(offset.is_error, offset.content)
                self.assertIs(offset.structured_content["posted"], False)
                rejected = await mcp.call_tool("create_document", {**offset_request, "fields": {}})
                self.assertTrue(rejected.is_error)
                stale = await mcp.call_tool("change_document_state", {
                    **offset_scope, "action": "post", "expected_revision": REVISION,
                    "expected_offset_balances": {"debit": "40.12", "credit": "30.34"},
                })
                self.assertTrue(stale.is_error)
                self.assertIn("HTTP 409 [debt_offset_balances_changed]", stale.content[0].text)

        with ThreadingHTTPServer(("127.0.0.1", 0), FixtureServer) as server, tempfile.TemporaryDirectory() as output:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                asyncio.run(exercise(dict(LEDGER_BASE_URL=f"http://127.0.0.1:{server.server_port}/bp",
                                          LEDGER_USER="qa", LEDGER_PASSWORD="fake", LEDGER_OUTPUT_DIR=output)))
            finally:
                server.shutdown()
                worker.join()

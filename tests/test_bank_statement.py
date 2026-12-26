from datetime import date
from decimal import Decimal
from unittest import TestCase
from uuid import UUID

from connector.bank_statement import parse_statement


ORG = UUID("11111111-1111-4111-8111-111111111111")
ACCOUNT = UUID("22222222-2222-4222-8222-222222222222")
FIXTURE = """1CClientBankExchange
ВерсияФормата=1.03
Кодировка=Windows
СекцияРасчСчет
РасчСчет=40702810000000000001
ДатаНачала=02.12.2026
ДатаКонца=04.12.2026
НачальныйОстаток=100.00
ВсегоПоступило=12.34
ВсегоСписано=0.00
КонечныйОстаток=112.34
КонецРасчСчет
СекцияДокумент=Платежное поручение
Номер=00012
Дата=02.12.2026
Сумма=12.34
ПлательщикСчет=40702810000000000002
ПлательщикИНН=4600000000
ПолучательСчет=40702810000000000001
ДатаПоступило=03.12.2026
НазначениеПлатежа=Оплата по счёту. Без НДС
КонецДокумента
КонецФайла
"""


class BankStatementTests(TestCase):
    def test_reads_all_supported_encodings_and_balances(self):
        for encoding, label in (("cp1251", "Windows"), ("cp866", "DOS"), ("utf-8-sig", "Windows")):
            with self.subTest(encoding=encoding):
                result = parse_statement(FIXTURE.replace("Windows", label).encode(encoding))
                self.assertTrue(result.verified_totals)
                self.assertEqual(result.closing, Decimal("112.34"))
                payment, = result.rows
                self.assertEqual(payment.booking_date, date(2026, 12, 3))
                self.assertTrue(payment.purpose.startswith("Оплата"))

    def test_rejects_amounts_that_do_not_balance(self):
        bad = FIXTURE.replace("КонечныйОстаток=112.34", "КонечныйОстаток=112.30")
        with self.assertRaisesRegex(ValueError, "итогами выписки"):
            parse_statement(bad.encode("cp1251"))

    def test_reads_more_than_one_hundred_rows(self):
        body, _, document = FIXTURE.partition("СекцияДокумент=")
        document = "СекцияДокумент=" + document.removesuffix("КонецФайла\n")
        body = body.replace("ВсегоПоступило=12.34", "ВсегоПоступило=1480.80").replace("112.34", "1580.80")
        rows = [document.replace("Номер=00012", f"Номер={number}") for number in range(1, 121)]
        result = parse_statement((body + "".join(rows) + "КонецФайла\n").encode("cp1251"))
        self.assertTrue(result.verified_totals)
        self.assertEqual(len(result.rows), 120)

    def test_bank_identity_stays_stable_after_renumbering_format_or_booking_date(self):
        original, = parse_statement(FIXTURE.encode("cp1251")).rows
        reformatted, = parse_statement(FIXTURE.replace("Номер=00012", "Номер=12").encode("cp1251")).rows
        rebooked, = parse_statement(FIXTURE.replace("ДатаПоступило=03.12.2026",
                                                    "ДатаПоступило=04.12.2026").encode("cp1251")).rows
        self.assertEqual(original.document_id(ORG, ACCOUNT), reformatted.document_id(ORG, ACCOUNT))
        self.assertEqual(original.fingerprint, reformatted.fingerprint)
        self.assertEqual(original.document_id(ORG, ACCOUNT), rebooked.document_id(ORG, ACCOUNT))
        self.assertNotEqual(original.fingerprint, rebooked.fingerprint)

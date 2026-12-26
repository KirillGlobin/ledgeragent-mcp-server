"""Reconcile booked 1C ЕНС movements with an FNS certificate or a JSON statement."""

import os
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID
from xml.etree.ElementTree import Element, ParseError, TreeBuilder, XMLParser, fromstring

from pydantic import BaseModel, ConfigDict, Field, model_validator


MAX_ROWS = 2_000
MAX_FILE_BYTES = 2 * 1024 * 1024
Money = Annotated[Decimal, Field(max_digits=17, decimal_places=2, allow_inf_nan=False)]
Taxpayer = Annotated[str, Field(pattern=r"^(?:[0-9]{10}|[0-9]{12})$")]
FNS_DATE = date(2024, 1, 1)


class Movement(BaseModel):
    date: date
    amount: Money


class FnsMovement(Movement):
    model_config = ConfigDict(extra="forbid")

    id: Annotated[str, Field(pattern=r"^[\w./-]{1,80}$")]


class BookDocument(BaseModel):
    type: str
    id: UUID
    name: str | None = None


class BookMovement(Movement):
    organization_id: UUID
    document: BookDocument | None
    line: int


class Statement(BaseModel):
    inn: Taxpayer
    date_from: date
    date_to: date
    opening: Money
    closing: Money

    def check_totals(self, operations: list[Movement]):
        if not FNS_DATE <= self.date_from <= self.date_to or (self.date_to - self.date_from).days > 365:
            raise ValueError("Invalid statement period")
        if any(not self.date_from <= row.date <= self.date_to or not row.amount for row in operations):
            raise ValueError("Invalid statement movement")
        if self.opening + sum(row.amount for row in operations) != self.closing:
            raise ValueError("Statement totals do not balance")


class FnsStatement(Statement):
    model_config = ConfigDict(extra="forbid")

    format: Literal["fns_ens_v1"]
    operations: list[FnsMovement] = Field(max_length=MAX_ROWS)

    @model_validator(mode="after")
    def verify_statement(self):
        self.check_totals(self.operations)
        if len({row.id for row in self.operations}) != len(self.operations):
            raise ValueError("Duplicate FNS operation ID")
        return self


class FnsCertificateMovement(FnsMovement):
    basis: Annotated[str, Field(min_length=1, max_length=255)]


class FnsCertificate(FnsStatement):
    number: Annotated[str, Field(min_length=1, max_length=50)]
    operations: list[FnsCertificateMovement] = Field(max_length=MAX_ROWS)


class BookStatement(Statement):
    organization_id: UUID
    operations: list[BookMovement] = Field(max_length=MAX_ROWS)

    @model_validator(mode="after")
    def verify_statement(self):
        self.check_totals(self.operations)
        return self


class BookSource(BaseModel):
    organization_id: UUID
    document: BookDocument
    line: int


class FnsSource(BaseModel):
    id: str
    amount: Decimal
    basis: str


class EnsDifference(BaseModel):
    date: date
    direction: Literal["increase", "decrease"]
    book_amount: Decimal
    fns_amount: Decimal
    difference: Decimal
    book_count: int
    fns_count: int
    book_sources: list[BookSource]
    fns_ids: list[str]
    fns_sources: list[FnsSource] | None = Field(default=None, exclude_if=lambda value: value is None)


class EnsBalance(BaseModel):
    opening: Decimal
    increase: Decimal
    decrease: Decimal
    closing: Decimal


class EnsReconciliation(BaseModel):
    organization_id: UUID
    date_from: date
    date_to: date
    book: EnsBalance
    fns: EnsBalance
    opening_difference: Decimal
    closing_difference: Decimal
    difference_count: int
    differences: list[EnsDifference]
    next_offset: int | None
    fns_certificate_number: str | None = Field(default=None, exclude_if=lambda value: value is None)


class CertificateTreeBuilder(TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("XML справки ФНС не должен содержать DTD.")


def required_element(parent: Element, tag: str) -> Element:
    children = parent.findall(tag)
    if len(children) != 1:
        raise ValueError(f"В XML справки ФНС ожидается один элемент {tag}.")
    return children[0]


def certificate_money(element: Element, attribute: str) -> Decimal:
    value = element.get(attribute, "").strip()
    if not re.fullmatch(r"[+-]?[0-9]{1,15}(?:\.[0-9]{1,2})?", value):
        raise ValueError(f"Проверьте сумму {attribute} в XML справки ФНС.")
    return Decimal(value)


def certificate_date(element: Element, attribute: str) -> date:
    value = element.get(attribute, "")
    if not re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}", value):
        raise ValueError(f"Проверьте дату {attribute} в XML справки ФНС.")
    try:
        return datetime.strptime(value, "%d.%m.%Y").date()
    except ValueError:
        raise ValueError(f"Проверьте дату {attribute} в XML справки ФНС.") from None


# Tables 4.12–4.17 of the exchange format for КНД 1120502, version 5.01.
RECEIPT_GROUPS = {
    "Платежи": ("ПлатежИтог", None),
    "ЗачетИнЛиц": ("ЗачетИтог", None),
    "УчетПереплИтог": ("СумОбязИтог", "УчетПерепл"),
}
WITHDRAWAL_GROUPS = {
    "ЗачетИнЛиц": ("ЗачетИтог", None),
    "ВозвратДенСр": ("ВозвратИтог", None),
    "СписанСчОбязИтог": ("СписаниеИтог", "СписанСчОбяз"),
}


def certificate_section(section, groups, date_attr, amount_attr, period, limit):
    totals = dict.fromkeys(groups, Decimal(0))
    operations = []
    for item in section:
        if item.tag not in groups:
            raise ValueError(f"В разделе «{section.tag}» справки ФНС обнаружен неизвестный вид операции.")
        _, row_tag = groups[item.tag]
        rows = [item] if row_tag is None else list(item)
        if row_tag is not None and (not rows or any(row.tag != row_tag for row in rows)):
            raise ValueError("В XML справки ФНС не найдена детализация по обязательству.")
        subtotal = Decimal(0)
        for row in rows:
            if len(operations) >= limit:
                raise ValueError("В справке ФНС больше 2000 операций. Сократите период.")
            if len(row):
                raise ValueError(f"Проверьте строки раздела «{section.tag}» в XML справки ФНС.")
            day = certificate_date(row, date_attr)
            if not period[0] <= day <= period[1]:
                raise ValueError(f"В разделе «{section.tag}» есть операция вне периода справки ФНС.")
            amount = certificate_money(row, amount_attr)
            operations.append((day, amount, row.get("ДокОснов", "").strip()))
            subtotal += amount
        if row_tag is not None and subtotal != certificate_money(item, "ИтогОбяз"):
            raise ValueError(f"Расшифровка по обязательству в разделе «{section.tag}» не сходится с итогом.")
        totals[item.tag] += subtotal
    for tag, (total_attr, _) in groups.items():
        if totals[tag] != certificate_money(section, total_attr):
            raise ValueError(f"Строки раздела «{section.tag}» справки ФНС не сходятся с итогами.")
    return operations, sum(totals.values())


def read_fns_certificate(data: bytes) -> FnsCertificate:
    try:
        root = fromstring(data, parser=XMLParser(target=CertificateTreeBuilder()))
    except (ParseError, LookupError):
        raise ValueError("Не удалось прочитать XML справки ФНС. Проверьте файл и его кодировку.") from None
    if root.tag != "Файл":
        raise ValueError("Для сверки ЕНС нужен XML справки ФНС по КНД 1120502.")
    document = required_element(root, "Документ")
    if document.get("КНД") != "1120502" or root.get("ВерсФорм") != "5.01":
        raise ValueError("Для сверки ЕНС нужен XML справки ФНС по КНД 1120502 версии 5.01.")
    taxpayer = required_element(document, "СвНП")
    inn_attributes = {"НПЮЛ": "ИННЮЛ", "НПФЛ": "ИННФЛ"}
    if len(taxpayer) != 1 or taxpayer[0].tag not in inn_attributes:
        raise ValueError("Проверьте сведения о налогоплательщике в XML справки ФНС.")
    inn = taxpayer[0].get(inn_attributes[taxpayer[0].tag], "")
    if not any(char != "0" for char in inn):
        raise ValueError("В XML справки ФНС отсутствует ИНН налогоплательщика.")
    certificate = required_element(document, "СпрПринДенСрЕНП")
    period = (certificate_date(certificate, "ДатаНачПериод"), certificate_date(certificate, "ДатаКонПериод"))
    incoming, receipts = certificate_section(required_element(certificate, "Поступления"), RECEIPT_GROUPS,
                                             "ДатаПоступл", "СумПоступл", period, MAX_ROWS)
    outgoing, withdrawals = certificate_section(required_element(certificate, "Списания"), WITHDRAWAL_GROUPS,
                                                "ДатаСписан", "СумСписан", period, MAX_ROWS - len(incoming))
    if receipts != certificate_money(certificate, "ПоступПериод") or withdrawals != certificate_money(certificate, "СписанПериод"):
        raise ValueError("Итоги поступлений или списаний в XML справки ФНС не сходятся с итогом периода.")
    operations = [
        {"date": day, "amount": amount * sign, "id": f"{section}.{number}", "basis": basis}
        for section, rows, sign in (("I", incoming, 1), ("II", outgoing, -1))
        for number, (day, amount, basis) in enumerate(rows, start=1)
        if amount
    ]
    try:
        return FnsCertificate(
            format="fns_ens_v1", inn=inn, number=document.get("НомСправ", ""),
            date_from=period[0], date_to=period[1], opening=certificate_money(certificate, "ОстНачПериод"),
            closing=certificate_money(certificate, "ОстКонПериод"), operations=operations,
        )
    except ValueError:
        raise ValueError("Проверьте ИНН, номер, даты, основания операций и остатки в XML справки ФНС.") from None


def read_fns_statement(filename: str) -> FnsStatement:
    directory = Path(os.environ.get("LEDGER_ENS_INPUT_DIR", ""))
    if not directory.is_absolute():
        raise ValueError("Укажите абсолютный локальный каталог LEDGER_ENS_INPUT_DIR.")
    suffix = Path(filename).suffix.lower()
    if not filename or len(filename) > 255 or any(char in filename for char in "\\/:\0") or suffix not in (".xml", ".json"):
        raise ValueError("Укажите имя XML- или JSON-файла из каталога сверки ЕНС.")
    try:
        directory = directory.resolve(strict=True)
        path = (directory / filename).resolve(strict=True)
        if path.parent != directory or not path.is_file():
            raise ValueError("Файл должен находиться в настроенном каталоге ЕНС.")
        with path.open("rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
    except OSError:
        raise ValueError("Файл сверки ЕНС недоступен в настроенном каталоге.") from None
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("Файл сверки ЕНС превышает 2 МБ.")
    if suffix == ".xml":
        return read_fns_certificate(data)
    try:
        return FnsStatement.model_validate_json(data.decode("utf-8-sig"))
    except ValueError:
        raise ValueError("Проверьте формат fns_ens_v1, период, суммы и уникальные ID операций в выгрузке ФНС.") from None


def by_day_and_direction(operations):
    groups = defaultdict(list)
    for row in operations:
        groups[row.date, "increase" if row.amount > 0 else "decrease"].append(row)
    return groups


def balance(statement):
    return EnsBalance(opening=statement.opening, closing=statement.closing,
                      increase=sum(row.amount for row in statement.operations if row.amount > 0),
                      decrease=-sum(row.amount for row in statement.operations if row.amount < 0))


def reconcile_ens(book: BookStatement, fns: FnsStatement, limit: int, offset: int) -> EnsReconciliation:
    book_groups = by_day_and_direction(book.operations)
    fns_groups = by_day_and_direction(fns.operations)
    differences = []
    for day, direction in sorted(book_groups.keys() | fns_groups.keys()):
        book_rows = book_groups.get((day, direction), [])
        fns_rows = fns_groups.get((day, direction), [])
        book_amount = sum(row.amount for row in book_rows)
        fns_amount = sum(row.amount for row in fns_rows)
        if book_amount != fns_amount:
            sources = [BookSource(organization_id=row.organization_id, document=row.document, line=row.line)
                       for row in book_rows if row.document is not None]
            differences.append(EnsDifference(
                date=day, direction=direction, book_amount=book_amount, fns_amount=fns_amount,
                difference=book_amount - fns_amount, book_count=len(book_rows), fns_count=len(fns_rows),
                book_sources=sources[:3], fns_ids=[row.id for row in fns_rows[:3]],
                fns_sources=[FnsSource(id=row.id, amount=row.amount, basis=row.basis)
                             for row in fns_rows[:3]] if isinstance(fns, FnsCertificate) else None,
            ))
    return EnsReconciliation(
        organization_id=book.organization_id, date_from=book.date_from, date_to=book.date_to,
        book=balance(book), fns=balance(fns), opening_difference=book.opening - fns.opening,
        closing_difference=book.closing - fns.closing, difference_count=len(differences),
        differences=differences[offset:offset + limit],
        next_offset=offset + limit if offset + limit < len(differences) else None,
        fns_certificate_number=fns.number if isinstance(fns, FnsCertificate) else None,
    )

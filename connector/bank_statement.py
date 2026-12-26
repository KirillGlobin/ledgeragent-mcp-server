"""Parse local files in the 1C Client Bank exchange format."""

import hashlib
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid5


MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_ROWS = 1000
NAMESPACE = UUID("1175cd17-11dc-4da7-a99f-6a83184713a9")


@dataclass(frozen=True)
class BankRow:
    document_kind: str
    direction: str
    booking_date: date
    document_date: date
    number: str
    amount: Decimal
    peer_account: str
    inn: str
    kpp: str
    purpose: str

    def document_id(self, organization_id: UUID, account_id: UUID) -> UUID:
        payer = self.peer_account if self.direction == "incoming" else account_id
        identity = "|".join(map(str, (organization_id, account_id, self.direction, self.document_kind.casefold(),
                                      self.document_date, normalize_number(self.number), payer)))
        return uuid5(NAMESPACE, identity)

    @property
    def fingerprint(self) -> str:
        fields = (self.booking_date.isoformat(), self.peer_account, format(self.amount, ".2f"), self.inn, self.kpp, self.purpose)
        return hashlib.sha256("\x00".join(fields).encode()).hexdigest()


@dataclass(frozen=True)
class Statement:
    account: str
    start: date
    end: date
    opening: Decimal
    closing: Decimal
    incoming: Decimal
    outgoing: Decimal
    verified_totals: bool
    sha256: str
    rows: list[BankRow]


def normalize_number(value: str) -> str:
    value = value.strip()
    return (value.lstrip("0") or "0") if value.isascii() and value.isdecimal() else value


def local_file(filename: str) -> bytes:
    configured = os.environ.get("LEDGER_BANK_INPUT_DIR")
    if not configured or not Path(configured).is_absolute():
        raise ValueError("Укажите абсолютный локальный каталог LEDGER_BANK_INPUT_DIR.")
    if not filename or len(filename) > 160 or any(char in filename for char in "\\/:") or not filename.lower().endswith(".txt"):
        raise ValueError("Передайте имя TXT-файла из настроенного каталога выписок.")
    try:
        directory = Path(configured).resolve(strict=True)
        path = (directory / filename).resolve(strict=True)
        if path.parent != directory or not path.is_file():
            raise ValueError("Файл выписки должен находиться в настроенном каталоге.")
        with path.open("rb") as source:
            data = source.read(MAX_FILE_BYTES + 1)
    except OSError:
        raise ValueError("Файл выписки недоступен в настроенном каталоге.") from None
    if not data or len(data) > MAX_FILE_BYTES:
        raise ValueError("Размер выписки должен быть от 1 байта до 2 МБ.")
    return data


def decode_statement(data: bytes) -> list[str]:
    try:
        value = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Header field names also use the declared Windows or DOS character set.
        dos_header = "Кодировка=DOS".encode("cp866")
        value = data.decode("cp866" if dos_header in data[:1024] else "cp1251", errors="strict")
    if "\x00" in value:
        raise ValueError("Выписка содержит недопустимые символы.")
    return [line.strip() for line in value.splitlines() if line.strip()]


def sections(lines: list[str]):
    if len(lines) < 3 or lines[0] != "1CClientBankExchange" or lines[-1] != "КонецФайла":
        raise ValueError("Нет начала или завершающей строки 1CClientBankExchange.")
    header = {}
    accounts = []
    documents = []
    fields = header
    expected_end = None
    for line in lines[1:-1]:
        if line == expected_end:
            expected_end, fields = None, header
            continue
        key, sep, value = line.partition("=")
        if key in ("СекцияРасчСчет", "СекцияДокумент"):
            if expected_end:
                raise ValueError("Секции выписки вложены или не закрыты.")
            fields = {}
            if key == "СекцияРасчСчет":
                expected_end = "КонецРасчСчет"
                accounts.append(fields)
            else:
                expected_end = "КонецДокумента"
                documents.append((value.strip(), fields))
            continue
        if fields is header and key in ("Документ", "РасчСчет") and sep and key in fields:
            continue
        if not sep or not key or key in fields:
            raise ValueError("В выписке есть повтор реквизита или строка неверного формата.")
        fields[key] = value.strip()
    if expected_end or not accounts or len(accounts) > 366 or len(documents) > MAX_ROWS:
        raise ValueError(f"Поддерживается выписка до 366 секций счёта и до {MAX_ROWS} операций.")
    if header.get("ВерсияФормата") not in {"1.01", "1.02", "1.03"}:
        raise ValueError("Версия формата выписки должна быть 1.01, 1.02 или 1.03.")
    return header, accounts, documents


def money(text: str) -> Decimal:
    if not re.fullmatch(r"-?\d{1,12}([.,]\d{1,2})?", text, flags=re.ASCII):
        raise ValueError("В выписке есть неверная денежная сумма.")
    return Decimal(text.replace(",", "."))


def bank_date(text: str) -> date:
    try:
        return datetime.strptime(text, "%d.%m.%Y").date()
    except ValueError:
        raise ValueError("В выписке есть неверная дата.") from None


def account_number(fields: dict, prefix: str) -> str:
    numbers = {fields[key] for key in (prefix + "Счет", prefix + "РасчСчет") if fields.get(key)}
    if len(numbers) != 1:
        raise ValueError("У участника платежа нет однозначного номера счёта.")
    return next(iter(numbers))


def parse_row(document_kind: str, fields: dict, account: str) -> BankRow:
    payer, recipient = account_number(fields, "Плательщик"), account_number(fields, "Получатель")
    if payer == recipient or account not in (payer, recipient):
        raise ValueError("Банковская операция не относится к единственному счёту выписки.")
    incoming = recipient == account
    posted = bank_date(fields.get("ДатаПоступило" if incoming else "ДатаСписано", ""))
    number = fields.get("Номер", "")
    amount = money(fields.get("Сумма", ""))
    peer = "Плательщик" if incoming else "Получатель"
    peer_account = payer if incoming else recipient
    purpose = fields.get("НазначениеПлатежа", "")
    if amount <= 0 or not re.fullmatch(r"[\w./-]{1,20}", number) or len(purpose) > 255:
        raise ValueError("Номер, дата, сумма или назначение банковской операции выходят за допустимые пределы.")
    if not re.fullmatch(r"[0-9]{20}", peer_account):
        raise ValueError("Счёт контрагента должен содержать 20 цифр.")
    document_date = bank_date(fields.get("Дата", ""))
    if document_date > posted:
        raise ValueError("Дата банковского документа позже даты его исполнения.")
    return BankRow(document_kind, "incoming" if incoming else "outgoing", posted, document_date, number, amount,
                   peer_account, fields.get(peer + "ИНН", ""), fields.get(peer + "КПП", ""), purpose)


def parse_statement(data: bytes) -> Statement:
    header, accounts, documents = sections(decode_statement(data))
    number = accounts[0].get("РасчСчет", "")
    if not re.fullmatch(r"[0-9]{20}", number) or any(account.get("РасчСчет") != number for account in accounts):
        raise ValueError("Передайте выписку по одному расчётному счёту.")
    rows = [parse_row(kind, fields, number) for kind, fields in documents]
    periods = sorted((bank_date(account.get("ДатаНачала", "")), index, account) for index, account in enumerate(accounts))
    opening = money(periods[0][2].get("НачальныйОстаток", ""))
    closing = opening
    total_incoming = total_outgoing = Decimal(0)
    fully_checked = True
    remaining = list(rows)
    previous_end = None
    for index, (start, _, account) in enumerate(periods):
        if account.get("ДатаКонца"):
            end = bank_date(account["ДатаКонца"])
        elif index + 1 < len(periods):
            end = periods[index + 1][0] - timedelta(days=1)
        elif header.get("ДатаКонца"):
            end = bank_date(header["ДатаКонца"])
        else:
            end = max((row.booking_date for row in remaining), default=start)
        if end < start or (previous_end is not None and start <= previous_end):
            raise ValueError("В выписке неверный или пересекающийся интервал остатков.")
        if money(account.get("НачальныйОстаток", "")) != closing:
            raise ValueError("Остатки смежных секций выписки расходятся.")
        matched = [row for row in remaining if start <= row.booking_date <= end]
        remaining = [row for row in remaining if not start <= row.booking_date <= end]
        incoming = sum((row.amount for row in matched if row.direction == "incoming"), Decimal(0))
        outgoing = sum((row.amount for row in matched if row.direction == "outgoing"), Decimal(0))
        closing += incoming - outgoing
        for field, expected in (("ВсегоПоступило", incoming), ("ВсегоСписано", outgoing), ("КонечныйОстаток", closing)):
            if not account.get(field):
                fully_checked = False
            elif money(account[field]) != expected:
                raise ValueError("Обороты строк или конечный остаток не совпадают с итогами выписки.")
        total_incoming += incoming
        total_outgoing += outgoing
        previous_end = end
    start = periods[0][0]
    if remaining or (previous_end - start).days > 365:
        raise ValueError("Операции выходят за покрытый выпиской период до 366 дней.")
    return Statement(number, start, previous_end, opening, closing, total_incoming, total_outgoing, fully_checked,
                     hashlib.sha256(data).hexdigest(), rows)

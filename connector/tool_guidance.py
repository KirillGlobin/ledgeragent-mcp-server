"""Operation-specific guidance returned only for the selected type or report."""

from pydantic import BaseModel, Field, JsonValue

from ens_reconciliation import FnsStatement


class Workflow(BaseModel):
    tool: str
    title: str
    notes: str
    example: dict[str, JsonValue] | None = None


class ReportRequirements(BaseModel):
    report: str
    notes: str
    example: dict[str, JsonValue]
    source_schema: dict[str, JsonValue] | None = Field(default=None, exclude_if=lambda value: value is None)


def reference(kind, id_field):
    return {"type": kind, "id": f"<{id_field}-uuid>"}


def workflow(kind, title, notes, *, tool="create_document", **example):
    return Workflow(
        tool=tool, title=title, notes=notes,
        example={"document_type": kind, "organization_id": "<organization-uuid>", "document_id": "<document-uuid>", **example},
    )


def filled(kind, notes, **fields):
    return workflow(kind, "Штатное заполнение", notes, fill_from_accounting=True, fields=fields)


def based_on(kind, basis, notes, **options):
    return workflow(kind, "Создание на основании", notes, **options,
                    base_document={"document_type": basis, "document_id": "<source-uuid>"})


EMPLOYEE = reference("Справочник.Сотрудники", "employee")
PAY_DATE = "2026-07-28"
PURCHASE = "ПоступлениеТоваровУслуг"
SALE = "РеализацияТоваровУслуг"
RECEIPT = "ПоступлениеНаРасчетныйСчет"
DEBIT = "СписаниеСРасчетногоСчета"
INVENTORY = "ИнвентаризацияТоваровНаСкладе"
PAYMENT = "ПлатежноеПоручение"
REGULATED = "РегламентированныйОтчет"
BANK_PAYROLL = "ВедомостьНаВыплатуЗарплатыВБанк"
CASH_PAYROLL = "ВедомостьНаВыплатуЗарплатыВКассу"
EDIT_REVISION = "Прочитайте документ с include_details=true и подставьте его revision. Номера строк относятся к исходному документу."


NATIVE_FILL = {
    PAYMENT: filled(PAYMENT, "ЕНП. Укажите согласованные обязательства вне сальдо 1С. С нулём будет предложено погасить учтённый дефицит.",
                    Дата=PAY_DATE, СчетОрганизации=reference("Справочник.БанковскиеСчета", "bank-account"),
                    СуммаПредстоящихОбязательств=5250),
    "УведомлениеОбИсчисленныхСуммахНалогов": filled(
        "УведомлениеОбИсчисленныхСуммахНалогов", "Первичное уведомление по обычной УСН. Период с начала года до конца марта, июня или сентября.",
        ДатаНачала="2026-01-01", ДатаОкончания="2026-06-30"),
    "СведенияОТрудовойДеятельностиРаботниковСЗВ_ТД": filled(
        "СведенияОТрудовойДеятельностиРаботниковСЗВ_ТД", "Подраздел 1.1 ЕФС-1. После создания вызовите find_documents с UUID документа и validate=true.",
        Дата=PAY_DATE, Сотрудник=EMPLOYEE),
    "СведенияОСтраховомСтажеЗастрахованныхЛицСЗВ_СТАЖ": filled(
        "СведенияОСтраховомСтажеЗастрахованныхЛицСЗВ_СТАЖ", "Исходный подраздел 1.2 ЕФС-1. После создания вызовите find_documents с UUID документа и validate=true.",
        Год=2026, Сотрудник=EMPLOYEE),
    "АктСверкиВзаиморасчетов": filled(
        "АктСверкиВзаиморасчетов", "БП заполняет начальное сальдо и ПоДаннымОрганизации. ДоговорКонтрагента можно указать дополнительно.",
        Контрагент=reference("Справочник.Контрагенты", "counterparty"), ДатаНачала="2026-07-01", ДатаОкончания="2026-07-31"),
    INVENTORY: filled(INVENTORY, "БП подставляет остатки по 41.01. Фактическое количество введите после подсчёта через update_document.",
                      Дата="2026-07-31T12:00:00", Склад=reference("Справочник.Склады", "warehouse")),
    "НачислениеЗарплаты": filled(
        "НачислениеЗарплаты", "Подставляет начисления, НДФЛ и взносы. Дополнительные поля Дата, Подразделение и ПерваяПоловинаМесяца.",
        МесяцНачисления="2026-07-01"),
    BANK_PAYROLL: filled(BANK_PAYROLL, "Ведомость по неоплаченным начислениям зарплатного проекта. Дополнительно можно указать Дата, ДатаВыплаты, Подразделение.",
                         ПериодРегистрации="2026-07-01", ЗарплатныйПроект=reference("Справочник.ЗарплатныеПроекты", "payroll-project")),
    CASH_PAYROLL: filled(CASH_PAYROLL, "БП заполняет сумму к выдаче и НДФЛ. Дополнительные поля Дата, ДатаВыплаты и Подразделение.",
                         ПериодРегистрации="2026-07-01"),
    "Отпуск": filled("Отпуск", "БП рассчитывает средний заработок, отпускные и НДФЛ. Дополнительные поля Дата, ПериодРегистрации и ПланируемаяДатаВыплаты.",
                     Сотрудник=EMPLOYEE, ДатаНачалаОсновногоОтпуска="2026-07-20", ДатаОкончанияОсновногоОтпуска="2026-07-26"),
    "БольничныйЛист": filled("БольничныйЛист", "Первичный больничный по болезни сотрудника. Укажите подтверждённый страховой стаж и проверьте Начисления и НДФЛ.",
                             Сотрудник=EMPLOYEE, ДатаНачала="2026-07-20", ДатаОкончания="2026-07-23", СтажЛет=4, СтажМесяцев=0),
    "Увольнение": filled("Увольнение", "Окончательный расчёт. Проверьте зарплату, компенсацию, НДФЛ и взносы. Для приказа без расчёта задайте РассчитатьКомпенсациюНачислитьЗарплату=false и table_parts={}.",
                         Сотрудник=EMPLOYEE, ДатаУвольнения=PAY_DATE,
                         СтатьяТКРФ=reference("Справочник.ОснованияУвольнения", "dismissal-reason"),
                         ОснованиеУвольнения="Заявление сотрудника"),
}

BASE_NOTES = {
    PAYMENT: "БП берёт сумму, НДС, назначение и сохранённый счёт получателя из счёта поставщика.",
    "РасходныйКассовыйОрдер": "Основание — проведённая кассовая ведомость. БП заполняет остаток к выдаче.",
    DEBIT: "Основание — проведённая банковская ведомость. БП заполняет остаток к перечислению.",
    "ВозвратТоваровОтПокупателя": "Укажите проведённую реализацию. Для частичного возврата поправьте количество в черновике.",
    "ВозвратТоваровПоставщику": "Укажите проведённое поступление. Для частичного возврата поправьте количество в черновике.",
    "КорректировкаРеализации": "Укажите проведённый оригинал. Для исправления ошибки используйте adjustment_mode=error_correction.",
    "КорректировкаПоступления": "Укажите проведённый оригинал. Для исправления ошибки используйте adjustment_mode=error_correction.",
    "ОприходованиеТоваров": "БП переносит ещё не отражённые излишки. Согласуйте цену перед проведением, если она отсутствует.",
    "СписаниеТоваров": "БП переносит ещё не отражённые недостачи из проведённой инвентаризации.",
    "СчетФактураВыданный": "Основание должно быть проведено. Для аванса БП определяет облагаемую сумму по банковскому поступлению.",
    "СчетФактураПолученный": "Основание должно быть проведено. Проверьте входящий номер, дату и признак НДСПредъявленКВычету.",
}

MANUAL_NOTES = {
    PURCHASE: "Для двухэтапного принятия ОС выберите Оборудование, заполните одноимённую табличную часть и счёт 08.04.1.",
    "ПринятиеКУчетуОС": "Укажите проведённое поступление оборудования, тот же склад и карточку в части ОС. БП читает стоимость со счёта 08 при проведении.",
    "ПеремещениеОС": "Проверьте подразделение и МОЛ через get_fixed_asset_location. Укажите отправителя, получателя и карточки ОС.",
    "СписаниеОС": "Укажите согласованный СчетСписания, Субконто, подразделение и карточки ОС. БП рассчитывает стоимость при проведении.",
    "ПередачаОС": "Укажите покупателя, договор, расчёты и состав ОС. В каждой строке задайте сумму, НДС и счета доходов, расходов и НДС.",
    "ПеремещениеТоваров": "Выберите ПередачаМеждуСкладами, склады и строки Товары с номенклатурой, количеством и счетами учёта.",
    "ПриемНаРаботу": "Укажите сотрудника, подразделение, должность, дату приёма, настройки аванса и строки Начисления.",
    "КадровыйПеревод": "Укажите сотрудника и дату. Передайте новое подразделение и должность, начисления и размеры или оба изменения.",
    "АвансовыйОтчет": "Укажите ФизЛицо, строки Товары или Прочее и основания в ВыданныеАвансы. Счета передаются типизированной ссылкой либо кодом.",
    "СчетНаОплатуПокупателю": "Для счёта без НДС используйте counterparty_id, currency_id, tax_mode=no_vat и items с item_id, quantity и unit_price.",
}


MANUAL_EXAMPLES = {
    "СчетНаОплатуПокупателю": {
        "fields": {"counterparty_id": "<counterparty-uuid>", "currency_id": "<currency-uuid>", "tax_mode": "no_vat"},
        "table_parts": {"items": [{"item_id": "<item-uuid>", "quantity": 2, "unit_price": 1234.50}]},
    },
    "ПеремещениеТоваров": {
        "fields": {
            "Дата": PAY_DATE,
            "ВидОперации": {"type": "Перечисление.ВидыОперацийПеремещениеТоваров", "value": "ПередачаМеждуСкладами"},
            "СкладОтправитель": reference("Справочник.Склады", "source-warehouse"),
            "СкладПолучатель": reference("Справочник.Склады", "destination-warehouse"),
        },
        "table_parts": {"Товары": [{
            "Номенклатура": reference("Справочник.Номенклатура", "item"), "Количество": 2,
            "СчетУчета": {"type": "ПланСчетов.Хозрасчетный", "code": "41.01"},
            "НовыйСчетУчета": {"type": "ПланСчетов.Хозрасчетный", "code": "41.01"},
        }]},
    },
    "КадровыйПеревод": {
        "fields": {"ДатаНачала": PAY_DATE, "Сотрудник": EMPLOYEE, "ОтразитьВТрудовойКнижке": False},
        "table_parts": {"Начисления": [{
            "Начисление": reference("ПланВидовРасчета.Начисления", "accrual"), "Размер": 65000,
        }]},
    },
}


def document_workflows(kind, can_create, can_update, can_fill, bases):
    result = []
    if can_create:
        if can_fill and kind in NATIVE_FILL:
            result.append(NATIVE_FILL[kind])
        for basis in bases or ():
            note = BASE_NOTES.get(kind, "БП переносит реквизиты и строки из доступного документа выбранной организации.")
            result.append(based_on(kind, basis, note))
        if kind in MANUAL_EXAMPLES:
            result.append(workflow(kind, "Заполнение по реквизитам", MANUAL_NOTES[kind], **MANUAL_EXAMPLES[kind]))
        elif kind in MANUAL_NOTES:
            result.append(Workflow(tool="create_document", title="Заполнение по реквизитам", notes=MANUAL_NOTES[kind]))
        if kind == "КорректировкаДолга":
            result.append(workflow(kind, "Зачёт задолженности", "Сначала получите остатки через get_overdue_settlements. Для зачёта передайте ссылки, суммы и договоры по обеим сторонам.",
                                   debt_offset={
                                       "mode": "mutual_offset", "date": PAY_DATE,
                                       "counterparty_id": "<counterparty-uuid>", "amount": 100,
                                       "debit": {"document_type": SALE, "document_id": "<debit-uuid>",
                                                 "contract_id": "<sales-contract-uuid>", "expected_balance": 100},
                                       "credit": {"document_type": PURCHASE, "document_id": "<credit-uuid>",
                                                  "contract_id": "<purchase-contract-uuid>", "expected_balance": 100},
                                   }))
    if can_update:
        note = EDIT_REVISION
        if kind == INVENTORY:
            note += " Для строки Товары укажите фактическое Количество, включая 0. Для нового товара задайте Номенклатура и количество."
            example = {"table_parts": {"Товары": [{"action": "update", "line_number": 1, "fields": {"Количество": 4}}]}}
        else:
            example = {"fields": {"comment": "Проверено бухгалтером"}}
        result.append(workflow(kind, "Изменение документа", note, tool="update_document",
                               expected_revision="<revision>", **example))
    return result


def regulated_workflows():
    return [
        workflow(REGULATED, title, note, fill_from_accounting=True, regulated_report=report,
                 fields={"ДатаНачала": start, "ДатаОкончания": end})
        for report, title, note, start, end in (
            ("vat_return", "НДС", "Полный квартал. Для уточнения задайте vat_return_correction_number.", "2026-04-01", "2026-06-30"),
            ("profit_tax_return", "Налог на прибыль", "Первичная декларация за период с начала года.", "2026-01-01", "2026-06-30"),
            ("income_tax_6ndfl", "6-НДФЛ", "Первичный расчёт за период с начала года.", "2026-01-01", "2026-06-30"),
            ("insurance_contributions_rsv", "РСВ", "Первичный расчёт за период с начала года.", "2026-01-01", "2026-06-30"),
            ("efs1_accidents", "ЕФС-1, раздел 2", "Первичный расчёт за период с начала года.", "2026-01-01", "2026-06-30"),
        )
    ]


def report_requirements(report):
    example = {"report": report, "organization_id": "<organization-uuid>", "date_from": "2026-04-01", "date_to": "2026-06-30"}
    if report in ("trial_balance", "account_card", "account_analysis"):
        example["account"] = "62.01"
        notes = "Укажите счёт 20, 26, 44, 50, 51, 60, 62, 76, 90, 91 или его субсчёт. Для 60 и 62 можно добавить counterparty_id."
    elif report == "ens_reconciliation":
        example.update(fns_filename="fns-1120502.xml", limit=10)
        notes = ("Сравнивает сальдо 1С и данные справки ФНС по дням и направлениям. Передайте XML КНД 1120502 "
                 "версии 5.01 или JSON fns_ens_v1 из LEDGER_ENS_INPUT_DIR. Период и ИНН должны совпадать.")
        return ReportRequirements(report=report, notes=notes, example=example, source_schema=FnsStatement.model_json_schema())
    elif report == "quarter_readiness":
        example["expected_receipts"] = [{
            "source_ref": "реестр/15", "supplier_id": "<supplier-uuid>", "incoming_number": "15",
            "incoming_date": "2026-04-15", "amount": "1250.00",
        }]
        notes = ("Укажите полный календарный квартал. Добавьте реестр ожидаемых поступлений и fns_filename, "
                 "если есть справка ФНС XML КНД 1120502 или JSON за тот же период. Отчёт читает статусы и суммы в 1С.")
    elif report in ("general_trial_balance", "cash_book", "express_check"):
        notes = "Требуются организация и период."
        if report == "express_check":
            example["only_issues"] = True
            notes += " only_issues=true оставляет проверки с ошибками."
    elif report == "month_close_calculation":
        example.update(date_from="2026-06-01", date_to="2026-06-30")
        notes = "Укажите полный месяц. Сначала получите список справок, затем добавьте calculation с ID выбранной справки."
    elif report in ("vat_purchase_book", "vat_sales_book"):
        example["vat_book_section"] = "main"
        notes = "Для квартальной книги укажите полный квартал. additional_for_period показывает поздние исправления периода, additional_recorded_in_period показывает исправления прошлых периодов, отражённые в выбранном."
    elif report == "vat_reconciliation":
        example["only_issues"] = True
        notes = "Полный квартал. Отчёт сопоставляет движения по 68.02 и книги НДС. only_issues=true оставляет расхождения и остатки предъявленного НДС."
    elif report == "vat_return_draft":
        example.update(report_document_id="<report-uuid>", vat_return_section="summary")
        notes = "Полный квартал. Выберите UUID либо номер корректировки. Доступны summary, validation, 8, 8.1, 9, 9.1, xml и control_ratios. Для control_ratios нужен настроенный тонкий клиент."
    elif report == "usn_advance":
        example["date_from"] = "2026-01-01"
        notes = "Укажите период с начала года до конца марта, июня или сентября. Итог содержит начисленные ранее авансы, сумму к уплате или к уменьшению."
    elif report in ("profit_tax_return_draft", "income_tax_6ndfl_draft", "insurance_contributions_rsv_draft", "efs1_accidents_draft"):
        example.update(date_from="2026-01-01", report_document_id="<report-uuid>", regulated_report_section="validation")
        notes = ("Укажите UUID сохранённого отчёта и период с начала года. summary показывает суммы, "
                 "validation возвращает штатную проверку заполнения перед выгрузкой, xml сохраняет ZIP с XML.")
    else:
        example.update(date_from="2026-01-01", report_document_id="<report-uuid>")
        notes = "Укажите UUID сохранённого черновика и его отчётный период с начала года. Числа и расшифровка берутся из сохранённой формы."
    return ReportRequirements(report=report, notes=notes, example=example)

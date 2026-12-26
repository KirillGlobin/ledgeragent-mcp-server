"""MCP stdio interface for the LedgerAgent document service."""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from calendar import monthrange
from collections import Counter
from datetime import date
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from typing import Annotated, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zipfile import ZIP_DEFLATED, ZipFile

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, JsonValue
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PyPdfError

from bank_statement import MAX_ROWS, BankRow, Statement, local_file, normalize_number, parse_statement
from ens_reconciliation import FNS_DATE, BookStatement, EnsReconciliation, read_fns_statement, reconcile_ens
from quarter_readiness import (
    QuarterCheck, QuarterFacts, QuarterIssue, QuarterMonth, QuarterReadiness, quarter_form,
    summarize_month, summarize_primary, summarize_saved_form, summarize_usn_notice, summarize_vat,
)
from tool_guidance import ReportRequirements, Workflow, document_workflows, regulated_workflows, report_requirements


mcp = MCPServer("ledger-agent", version="0.3.65")
PRIMARY_RECEIPT = "ПоступлениеТоваровУслуг"
STOCKTAKE = "ИнвентаризацияТоваровНаСкладе"
BANK_PAYROLL = "ВедомостьНаВыплатуЗарплатыВБанк"
CASH_PAYROLL = "ВедомостьНаВыплатуЗарплатыВКассу"
REQUIRED_ACCOUNTING_FILL = {
    STOCKTAKE: "stocktake_fill_required",
    "Отпуск": "vacation_fill_required",
    "БольничныйЛист": "sick_leave_fill_required",
    BANK_PAYROLL: "bank_payroll_fill_required",
    CASH_PAYROLL: "cash_payroll_fill_required",
    "СведенияОТрудовойДеятельностиРаботниковСЗВ_ТД": "efs1_employment_fill_required",
    "СведенияОСтраховомСтажеЗастрахованныхЛицСЗВ_СТАЖ": "efs1_service_fill_required",
    "УведомлениеОбИсчисленныхСуммахНалогов": "usn_notification_fill_required",
}
EFS1_EMPLOYMENT = "СведенияОТрудовойДеятельностиРаботниковСЗВ_ТД"
EFS1_SERVICE = "СведенияОСтраховомСтажеЗастрахованныхЛицСЗВ_СТАЖ"
STOCKTAKE_ADJUSTMENTS = {"ОприходованиеТоваров", "СписаниеТоваров"}
MAX_PDF = 16 * 1024 * 1024
MAX_JSON = 256 * 1024
MAX_CATALOG_JSON = 2 * 1024 * 1024
MAX_ACCOUNTING_JSON = 4 * 1024 * 1024
MAX_REPORT_XML = 16 * 1024 * 1024
MAX_ERROR_JSON = 16 * 1024

API_ERRORS = {
    (422, "invalid_warehouse_transfer"): "Для передачи между складами укажите два разных склада и товарные строки с положительным количеством.",
    (404, "fixed_asset_location_not_found"): "По этому ОС и организации на указанную дату нет доступной записи о местонахождении.",
    (422, "fixed_asset_transfer_departments_required"): "Укажите подразделения отправителя и получателя из выбранной организации.",
    (422, "inventory_warehouse_accounting_required"): "Для операции на выбранных счетах нужен количественный учёт по складам.",
    (400, "invalid_primary_document"): "Укажите поставщика, входящий номер и дату, строки товаров и положительную итоговую сумму.",
    (409, "duplicate_supplier_document"): "У этой организации уже есть поступление с таким поставщиком, входящим номером и датой.",
    (422, "primary_total_mismatch"): "Сумма, рассчитанная 1С, отличается от итога входящего документа. Проверьте строки и НДС.",
    (400, "unsupported_document_type"): "Выберите поддерживаемый тип документа из list_document_types.",
    (400, "unsupported_catalog_type"): "Выберите поддерживаемый тип ссылки для find_references.",
    (400, "catalog_not_editable"): "Выберите справочник из list_catalog_types.",
    (400, "invalid_catalog_payload"): "Проверьте UUID, реквизиты и их типы по схеме в list_catalog_types.",
    (400, "catalog_element_id_required"): "Укажите UUID одного элемента справочника.",
    (403, "catalog_write_access_required"): "Проверьте роль записи справочников и права 1С на запрошенную операцию.",
    (403, "account_report_format_access_required"): "Для штатного отчёта 1С требуется чтение настройки «НастройкиКолонтитулов».",
    (404, "catalog_element_not_found"): "Элемент недоступен по указанному справочнику и UUID.",
    (409, "catalog_element_exists"): "Элемент с таким UUID уже записан. Найдите его через find_references.",
    (409, "catalog_element_changed"): "Элемент изменился. Перечитайте его перед повторной записью.",
    (409, "catalog_element_protected"): "Группы и предопределённые элементы защищены от записи через этот инструмент.",
    (409, "catalog_element_marked"): "Перед редактированием снимите пометку удаления.",
    (422, "catalog_validation_failed"): "Элемент не прошёл обязательные проверки 1С. Проверьте его реквизиты.",
    (422, "catalog_state_not_changed"): "1С отклонила изменение пометки удаления.",
    (400, "unsupported_print_form"): "Выберите доступную печатную форму из list_document_types.",
    (400, "invalid_search_parameters"): "Проверьте фильтры, размер страницы и смещение.",
    (400, "invalid_document_register_period"): "Укажите даты начала и окончания в пределах 366 дней.",
    (400, "invalid_print_options"): "Передайте только те настройки, которые указаны у выбранной формы.",
    (400, "invalid_accounting_parameters"): "Проверьте счёт, отборы и период до 366 дней. Для отчёта по организации укажите организацию и период.",
    (400, "invalid_calculation_period"): "Для справок-расчётов укажите первое и последнее число одного месяца.",
    (400, "invalid_vat_reconciliation_period"): "Для сверки НДС укажите первый и последний день одного квартала.",
    (400, "invalid_vat_return_draft"): "Для черновика декларации по НДС укажите первый и последний день одного квартала, заполнение по учёту и UUID документа.",
    (400, "invalid_regulated_report"): "Выберите вид регламентированного отчёта, совместимый с запросом.",
    (400, "invalid_insurance_return_period"): "Для РСВ укажите период с 1 января по конец марта, июня, сентября или декабря.",
    (400, "invalid_insurance_return_selection"): "Для чтения РСВ укажите UUID черновика, организацию и его отчётный период.",
    (409, "insurance_return_exists"): "В 1С уже есть первичный РСВ за этот период.",
    (422, "insurance_return_unavailable"): "1С не смогла заполнить или прочитать РСВ за выбранный период.",
    (422, "insurance_return_form_unavailable"): "В этой версии БП нет поддерживаемой формы РСВ за выбранный период.",
    (422, "insurance_return_organization_required"): "Создание РСВ доступно для организации, которая отчитывается по взносам самостоятельно.",
    (400, "invalid_efs1_accidents_period"): "Для раздела 2 ЕФС-1 укажите период с 1 января по конец марта, июня, сентября или декабря.",
    (400, "invalid_efs1_accidents_selection"): "Для чтения раздела 2 ЕФС-1 укажите UUID черновика, организацию и его отчётный период.",
    (409, "efs1_accidents_exists"): "В 1С уже есть первичный раздел 2 ЕФС-1 за этот период.",
    (422, "efs1_accidents_unavailable"): "1С не смогла заполнить или прочитать раздел 2 ЕФС-1 за выбранный период.",
    (422, "efs1_accidents_form_unavailable"): "В этой версии БП нет поддерживаемой формы раздела 2 ЕФС-1 за выбранный период.",
    (422, "efs1_accidents_not_applicable"): "Раздел 2 ЕФС-1 доступен для самостоятельного страхователя без особых классификационных единиц и консолидации.",
    (400, "efs1_employment_fill_required"): "Для подраздела 1.1 ЕФС-1 передайте дату и ссылку на сотрудника в fields и установите fill_from_accounting=true.",
    (404, "efs1_employee_not_found"): "Сотрудник недоступен в выбранной организации.",
    (409, "efs1_employment_event_already_in_report"): "Некоторые мероприятия уже есть в другом документе ЕФС-1. Проверьте существующий черновик в 1С.",
    (409, "efs1_employment_locked"): "Подраздел 1.1 уже проведён, выгружен или принят. Измените его в штатной форме 1С.",
    (422, "efs1_employment_no_events"): "1С не нашла кадровых мероприятий сотрудника для заполнения на эту дату.",
    (422, "efs1_employment_missing_event_id"): "Одно из мероприятий не имеет идентификатора. Проверьте его кадровый документ в 1С.",
    (400, "efs1_service_fill_required"): "Для подраздела 1.2 ЕФС-1 передайте год и ссылку на сотрудника в fields и установите fill_from_accounting=true.",
    (409, "efs1_service_exists"): "На сотрудника уже есть исходный подраздел 1.2 ЕФС-1 за этот год.",
    (409, "efs1_service_locked"): "Подраздел 1.2 уже проведён, выгружен или принят. Измените его в штатной форме 1С.",
    (422, "efs1_service_no_periods"): "1С не нашла периодов стажа сотрудника за выбранный год.",
    (422, "efs1_service_organization_required"): "Черновик подраздела 1.2 доступен для самостоятельного страхователя без консолидации.",
    (400, "invalid_usn_advance_period"): "Для аванса УСН укажите период с 1 января по последний день марта, июня или сентября.",
    (422, "usn_advance_not_applicable"): "1С не предусматривает расчёт аванса УСН для организации в выбранном периоде.",
    (422, "usn_advance_unavailable"): "1С не смогла рассчитать аванс УСН. Проверьте налоговые настройки и учёт за период.",
    (400, "usn_notification_fill_required"): "Для уведомления по УСН передайте ДатаНачала и ДатаОкончания в fields и установите fill_from_accounting=true.",
    (409, "usn_notification_exists"): "В 1С уже есть уведомление по авансу УСН за этот период. Откройте его для проверки.",
    (409, "usn_notification_locked"): "Уведомление проведено, отправлено или изменено. Откройте его в 1С.",
    (422, "usn_notification_no_amount"): "За этот период аванс УСН равен нулю. Первичное уведомление не сформировано.",
    (422, "usn_notification_setup_required"): "Проверьте применение ЕНП, налоговую регистрацию, ОКТМО и настройку налога УСН в 1С.",
    (422, "usn_notification_draft_unavailable"): "1С не сохранила связанную форму уведомления. Черновик не создан.",
    (400, "invalid_enp_payment"): "Для черновика ЕНП передайте Дата, СчетОрганизации и СуммаПредстоящихОбязательств в fields с fill_from_accounting=true.",
    (404, "enp_payer_account_not_found"): "Выберите действующий рублёвый банковский счёт этой организации.",
    (409, "enp_payment_exists"): "На эту дату в 1С уже есть платёжное поручение на ЕНП. Проверьте существующий документ.",
    (409, "enp_payment_changed"): "UUID уже использован для другого платежа или черновик был изменён, проведён либо оплачен.",
    (422, "enp_setup_required"): "Для черновика ЕНП проверьте настройки ЕНП и реквизиты платежа в БП.",
    (422, "enp_payment_not_needed"): "Сальдо ЕНС по данным учёта 1С покрывает указанную сумму. Пополнять ЕНС по этому расчёту не требуется.",
    (422, "ens_ledger_too_large"): "Сократите период сверки ЕНС. За выбранный период больше 2000 движений.",
    (400, "invalid_income_tax_return_period"): "Для 6-НДФЛ укажите период с 1 января по конец марта, июня, сентября или декабря.",
    (400, "invalid_income_tax_return_selection"): "Для чтения 6-НДФЛ укажите UUID черновика, организацию и его отчётный период.",
    (409, "income_tax_return_exists"): "В 1С уже есть первичный расчёт 6-НДФЛ за этот период.",
    (422, "income_tax_return_unavailable"): "1С не смогла заполнить или прочитать расчёт 6-НДФЛ за выбранный период.",
    (422, "income_tax_return_form_unavailable"): "В этой версии БП нет поддерживаемой формы 6-НДФЛ за выбранный период.",
    (422, "income_tax_return_registration_required"): "Для расчёта 6-НДФЛ у организации должна быть одна действующая налоговая регистрация с ИФНС и ОКТМО.",
    (400, "invalid_profit_return_period"): "Для декларации по прибыли укажите период с 1 января по конец марта, июня, сентября или декабря.",
    (400, "invalid_profit_return_selection"): "Для чтения декларации по прибыли укажите UUID черновика, организацию и его отчётный период.",
    (422, "profit_return_exchange_format_unavailable"): "Для отчётных периодов с 2027 года формат 5.13 не применяется. Нужна поддержка действующего формата в БП и расширении.",
    (403, "regulated_report_output_required"): "Для сохранения XML нужно право вывода в 1С.",
    (422, "regulated_report_export_failed"): "Штатная проверка не разрешила выгрузку. Исправьте ошибки заполнения формы.",
    (422, "regulated_report_export_too_large"): "XML или протокол отчёта превышает допустимый размер.",
    (409, "profit_return_exists"): "В 1С уже есть первичная декларация по прибыли за этот период.",
    (422, "profit_return_unavailable"): "1С не смогла заполнить или прочитать декларацию по прибыли за выбранный период.",
    (422, "profit_return_form_unavailable"): "В этой версии БП нет формы декларации по прибыли за выбранный период.",
    (422, "profit_return_not_applicable"): "Для организации на конец периода 1С не определила применимость налога на прибыль.",
    (400, "invalid_vat_return_selection"): "Укажите полный квартал и один идентификатор декларации: UUID или номер корректировки от 0 до 999.",
    (409, "vat_return_exists"): "В 1С уже есть первичная декларация по НДС за этот квартал. Откройте ее в 1С.",
    (409, "vat_return_correction_exists"): "В 1С уже есть декларация с этим номером корректировки за квартал. Откройте сохранённый отчёт.",
    (400, "invalid_vat_return_correction"): "Укажите целый номер корректировки от 0 до 999. Для уточнённой декларации выберите завершённый квартал.",
    (409, "vat_return_ambiguous"): "Найдено несколько деклараций с этим номером корректировки за квартал. Укажите UUID нужного отчёта из 1С.",
    (422, "vat_return_unavailable"): "1С не смогла заполнить декларацию по НДС для выбранной организации, квартала или редакции формы.",
    (422, "vat_return_form_unavailable"): "В этой версии БП нет формы декларации по НДС для указанного квартала.",
    (422, "vat_return_not_applicable"): "Для организации на конец квартала 1С не определила статус плательщика НДС.",
    (422, "vat_return_export_failed"): "1С отклонила выгрузку. Откройте протокол проверки декларации.",
    (422, "vat_return_export_too_large"): "Комплект выгрузки декларации превышает допустимый размер 16 МБ.",
    (422, "vat_return_export_temp_denied"): "Профиль безопасности 1С запретил штатной выгрузке запись во временный каталог. Выполните выгрузку из формы отчёта в 1С.",
    (403, "vat_return_output_required"): "У учётной записи 1С нет права вывода файлов отчётности.",
    (422, "month_close_calculation_unavailable"): "Эта справка-расчёт недоступна для выбранного месяца. Получите список справок без параметра calculation.",
    (400, "invalid_month_close_parameters"): "Укажите первое число месяца, limit от 1 до 100 и offset от 0 до 10000.",
    (409, "bank_allocation_changed"): "Долг по документу изменился. Перечитайте взаиморасчёты перед проведением.",
    (422, "settlements_too_large"): "Более 500 строк расчётов. Сформируйте отчёт по отдельному контрагенту.",
    (400, "unsupported_account_report"): "Выберите оборотно-сальдовую ведомость по счёту или карточку счёта.",
    (400, "document_id_required"): "Для чтения реквизитов и строк передайте UUID одного документа.",
    (400, "unsupported_table_part"): "Выберите доступную табличную часть из list_document_types.",
    (400, "invalid_document_payload"): (
        "Проверьте поля и табличные части в list_document_types, а ссылки подберите через find_references."
    ),
    (400, "invalid_base_document"): "Передайте тип и UUID основания. Заполненный черновик можно изменить после создания.",
    (400, "unsupported_document_basis"): "Выберите основание из base_document_types в list_document_types.",
    (422, "supplier_payment_requisites_required"): "Проверьте банковский счёт в счёте поставщика и действующий счёт списания организации.",
    (409, "supplier_payment_nothing_due"): "1С определила нулевую сумму к оплате по счёту поставщика.",
    (400, "invalid_id"): "Передайте корректные UUID организации и документа.",
    (403, "forbidden"): "У учётной записи 1С недостаточно прав для этой операции.",
    (403, "currency_read_required"): "У учётной записи 1С нет права чтения справочника валют.",
    (403, "print_output_required"): "У учётной записи 1С нет права вывода печатных форм.",
    (403, "write_access_required"): "У учётной записи 1С нет права записи этого типа документа.",
    (403, "base_document_access_required"): "У учётной записи 1С нет права чтения типа документа-основания.",
    (403, "document_state_access_required"): "Проверьте роль управления документами и права на запрошенную операцию в 1С.",
    (403, "native_access_denied"): (
        "Штатная операция 1С требует дополнительных прав. Передайте код диагностики администратору 1С."
    ),
    (403, "invoice_sbp_read_required"): (
        "Для заполнения счёта учётной записи 1С требуется чтение настроек подключения к СБП. "
        "Передайте код диагностики администратору 1С."
    ),
    (404, "document_not_found"): "Документ недоступен по указанному типу, организации и UUID.",
    (404, "accounting_reference_not_found"): "Организация, счёт или контрагент недоступны.",
    (404, "document_register_organization_not_found"): "Организация не найдена или недоступна для чтения.",
    (404, "base_document_not_found"): "Основание недоступно по указанному типу, организации и UUID.",
    (409, "document_id_exists"): "Документ с таким UUID уже записан. Найдите его через find_documents.",
    (409, "document_number_conflict"): "Этот номер уже занят в 1С. Укажите свободный номер или используйте нумерацию 1С.",
    (409, "vat_invoice_exists_for_basis"): "По этому основанию 1С уже зарегистрировала счёт-фактуру. Используйте существующую запись.",
    (409, "vat_invoice_duplicates_for_basis"): "К реализации привязано несколько действующих первичных счетов-фактур. Снимите конфликт перед проведением.",
    (400, "month_close_confirmation_required"): "Подтвердите запуск и передайте plan_revision из get_month_close_plan.",
    (400, "invalid_repost_period"): "Укажите даты начала и окончания перепроведения в хронологическом порядке.",
    (400, "invalid_month_close_operations"): "Укажите неповторяющиеся коды нужных операций из текущего плана.",
    (409, "month_close_busy"): "Сейчас установлена блокировка редактирования организации. Проверьте план закрытия позже.",
    (409, "month_close_plan_changed"): "План закрытия изменился. Получите его заново и подтвердите запуск.",
    (409, "document_changed"): "Документ изменился. Перечитайте его перед повторной записью.",
    (409, "posted_document"): "Редактирование доступно для черновиков.",
    (409, "unpost_required"): "Перед пометкой удаления отмените проведение документа.",
    (409, "document_marked_for_deletion"): "Перед проведением снимите пометку удаления.",
    (422, "validation_failed"): "Документ не прошёл обязательные проверки 1С. Проверьте его реквизиты.",
    (422, "posting_rejected"): "1С отклонила проведение. Проверьте реквизиты и связанные документы. Подробности есть в журнале 1С.",
    (422, "accounting_policy_required"): "Для организации не заполнена учётная политика на дату документа. Настройте её в 1С.",
    (422, "tax_settings_required"): "Для организации не настроена система налогообложения на дату документа. Настройте её в 1С.",
    (400, "invalid_reconciliation_fill"): "Автозаполнение доступно для акта сверки и инвентаризации. Передайте только реквизиты.",
    (400, "stocktake_fill_required"): "Для инвентаризации передайте дату и оптовый склад с fill_from_accounting=true.",
    (422, "invalid_stocktake_count"): "В существующей строке меняйте только фактическое количество. Для новой позиции укажите товар и положительное количество.",
    (409, "stocktake_item_in_accounting"): "По товару уже есть строка или учётный остаток. Проверьте перечень товаров и актуальность инвентаризации.",
    (400, "stocktake_basis_required"): "Укажите проведённую инвентаризацию оптового склада в base_document.",
    (409, "stocktake_basis_not_posted"): "Перед оформлением расхождений проведите инвентаризацию.",
    (409, "stocktake_adjustment_empty"): "По инвентаризации нет оставшихся расхождений этого вида.",
    (409, "stocktake_adjustment_changed"): "Количество в черновике превышает остаток расхождения по инвентаризации.",
    (422, "stocktake_adjustment_changed"): "Проверьте склад, дату и счёт учёта по инвентаризации.",
    (422, "stocktake_surplus_price_required"): "Перед проведением укажите подтверждённую цену в строках оприходования, где она отсутствует.",
    (409, "stocktake_has_posted_adjustments"): "Сначала отмените проведение документов оприходования и списания по этой инвентаризации.",
    (422, "reconciliation_scope_required"): "Укажите контрагента и обе даты периода. Автозаполнение рассчитывает данные для выбранного контрагента без его обособленных подразделений.",
    (422, "reconciliation_invalid_period"): "Дата окончания сверки должна быть не раньше даты начала.",
    (422, "reconciliation_contract_mismatch"): "Выберите договор контрагента, доступный указанной организации.",
    (422, "reconciliation_fill_failed"): "1С не смогла заполнить акт по данным учёта. Проверьте расчёты по контрагенту.",
    (422, "base_document_fill_failed"): "1С не смогла заполнить документ. Проверьте вид операции и реквизиты основания.",
    (400, "return_basis_required"): "Для возврата укажите исходный документ в base_document.",
    (409, "return_basis_not_posted"): "Исходный документ возврата должен быть проведён.",
    (409, "return_quantity_exceeds_basis"): "Количество возврата превышает остаток по исходному документу.",
    (422, "return_basis_mismatch"): "Дата, организация и контрагент возврата должны соответствовать исходному документу. Укажите дату возврата не раньше даты основания.",
    (400, "adjustment_basis_required"): "Укажите проведённое основание корректировки в base_document.",
    (409, "adjustment_basis_not_posted"): "Основание корректировки или корректировочного счёта-фактуры должно быть проведено.",
    (422, "adjustment_basis_mismatch"): "Сверьте контрагента и дату с основанием. Дата документа должна быть не раньше даты основания.",
    (400, "invalid_adjustment_mode"): "Режим корректировки задаётся только для корректировки реализации или поступления с base_document.",
    (400, "invalid_debt_offset"): "Для корректировки долга передайте режим, дату, контрагента, две позиции расчётов и сумму зачёта.",
    (400, "debt_offset_confirmation_required"): "Для проведения передайте подтверждённые остатки обеих сторон в expected_offset_balances.",
    (422, "debt_offset_invalid_source"): "Проверьте проведённые документы, рублёвые договоры, организацию и контрагента обеих сторон зачёта.",
    (422, "debt_offset_exceeds_balance"): "Сумма зачёта превышает доступный остаток хотя бы по одной стороне.",
    (422, "debt_offset_unsupported_document"): "Для проведения через MCP поддержан зачёт по одному документу с каждой стороны.",
    (409, "debt_offset_balances_changed"): "Остатки изменились. Получите их заново и проверьте сумму зачёта.",
    (422, "invalid_expense_advance"): "Укажите проведённые документы выдачи на ту же дату или раньше, по той же организации и тому же подотчётному лицу. Каждый документ укажите один раз.",
    (422, "adjustment_operation_required"): "Укажите корректировку по согласованию сторон или исправление в первичных документах.",
    (422, "invoice_correction_details_required"): "Проверьте вид исправленного счёта-фактуры, номер и дату исправления.",
    (422, "adjustment_original_vat_required"): "Проведите исходный счёт-фактуру по реализации или поступлению.",
    (409, "advance_payment_not_posted"): "Проведите банковский платёж перед оформлением счёта-фактуры на аванс.",
    (422, "advance_payment_operation_required"): "Укажите платёж с видом операции «Оплата от покупателя» или «Оплата поставщику».",
    (422, "advance_vat_not_applicable"): "По платежу 1С не нашла сумму аванса с НДС для регистрации счёта-фактуры.",
    (409, "advance_settlements_not_current"): "Актуализируйте расчёты с контрагентом по платежу в 1С и повторите проверку.",
    (409, "advance_vat_changed"): "Сумма аванса или его НДС расходится с текущими данными платежа. Перечитайте основание и заполните черновик заново.",
    (422, "print_supplier_advance_original_required"): "Используйте оригинал авансового счёта-фактуры от поставщика. БП регистрирует его реквизиты.",
    (422, "payroll_period_required"): "Укажите месяц начисления в поле МесяцНачисления.",
    (400, "invalid_payroll_fill"): "Для штатного расчёта зарплаты передайте fields без table_parts и base_document.",
    (422, "payroll_advance_unavailable"): "Расчёт за первую половину месяца отключён в настройках зарплаты этой организации.",
    (422, "payroll_no_data"): "1С не нашла данных для начисления за выбранный месяц. Проверьте кадровые документы, плановые начисления и предыдущие расчёты.",
    (400, "bank_payroll_fill_required"): "Для ведомости в банк передайте месяц в поле ПериодРегистрации и зарплатный проект с fill_from_accounting=true.",
    (422, "bank_payroll_project_invalid"): "Выберите действующий зарплатный проект указанной организации.",
    (422, "bank_payroll_no_data"): "1С не нашла зарплату к выплате. Проверьте проведение начисления, месяц, зарплатный проект и уже оформленные ведомости.",
    (409, "bank_payroll_changed"): "Суммы к выплате или НДФЛ изменились. Сформируйте и проверьте новую ведомость.",
    (422, "personnel_transfer_fields_required"): "Укажите сотрудника, дату перевода, подразделение и должность.",
    (422, "personnel_transfer_employee_unavailable"): "На дату перевода сотрудник не работает в указанной организации или недоступен.",
    (422, "personnel_transfer_scope_mismatch"): "Подразделение перевода должно относиться к указанной организации.",
    (422, "personnel_transfer_invalid_accruals"): "Укажите плановые начисления с неотрицательными суммами. Каждый вид начисления укажите один раз.",
    (422, "personnel_transfer_no_changes"): "Укажите, какие кадровые условия или плановые начисления меняются.",
    (422, "dismissal_fields_required"): "Укажите сотрудника, дату увольнения, статью ТК РФ и документ-основание.",
    (422, "dismissal_employee_unavailable"): "На дату увольнения нет действующего приёма в указанной организации или увольнение уже зарегистрировано.",
    (400, "dismissal_payroll_mode_required"): "Для окончательного расчёта передайте fill_from_accounting=true и fields без ручных строк и base_document.",
    (422, "dismissal_payroll_mode_required"): "Для кадрового приказа явно укажите РассчитатьКомпенсациюНачислитьЗарплату=false. Для расчёта передайте fill_from_accounting=true без табличных частей.",
    (422, "dismissal_payroll_unavailable"): "Штатный расчёт доступен, когда зарплата и кадры ведутся в этой базе 1С.",
    (422, "dismissal_payroll_no_data"): "1С не нашла данные для окончательного расчёта. Проверьте начисления, остаток отпуска и настройки зарплаты.",
    (422, "dismissal_payroll_edit_requires_new_draft"): "Для изменения реквизитов окончательного расчёта сформируйте новый черновик. В текущем можно изменить комментарий.",
    (409, "dismissal_payroll_changed"): "Данные окончательного расчёта изменились. Сформируйте и проверьте новый черновик.",
    (409, "dismissal_payroll_has_payment"): "По окончательному расчёту зарегистрирована выплата. Сначала отмените зависимые документы выплаты.",
    (422, "hire_fields_required"): "Укажите сотрудника, подразделение, должность, дату приёма, ставки и плановые начисления.",
    (422, "hire_scope_mismatch"): "Сотрудник или подразделение не относится к указанной организации либо недоступно.",
    (400, "sick_leave_fill_required"): "Для больничного укажите сотрудника, даты и страховой стаж с fill_from_accounting=true.",
    (422, "sick_leave_period_required"): "Проверьте сотрудника, даты нетрудоспособности, месяц начисления и дату выплаты.",
    (422, "sick_leave_insurance_required"): "Укажите подтверждённый страховой стаж в полных годах и месяцах. Допустимо 0 лет.",
    (422, "sick_leave_external_payroll"): "По настройкам расчёт зарплаты ведётся во внешней программе. Рассчитайте больничный там.",
    (422, "sick_leave_employee_unavailable"): "На дату начала болезни сотрудник недоступен для этой организации или не оформлен по трудовому договору.",
    (422, "sick_leave_direct_payments_required"): "Этот сценарий поддерживает больничный в режиме прямых выплат СФР.",
    (422, "sick_leave_no_data"): "1С не рассчитала пособие за счёт работодателя. Проверьте период, стаж и данные для начисления.",
    (400, "vacation_fill_required"): "Для отпуска укажите сотрудника, даты начала и окончания с fill_from_accounting=true.",
    (422, "vacation_period_required"): "Проверьте сотрудника, даты отпуска, месяц начисления и дату выплаты.",
    (422, "vacation_external_payroll"): "По настройкам расчёт зарплаты ведётся во внешней программе. Рассчитайте отпуск там.",
    (422, "vacation_employee_unavailable"): "Сотрудник недоступен для этой организации на дату начала отпуска.",
    (422, "vacation_no_data"): "1С не рассчитала оплачиваемый отпуск. Проверьте виды начислений, базу среднего заработка и даты.",
    (400, "cash_payroll_fill_required"): "Для ведомости в кассу передайте месяц в поле ПериодРегистрации с fill_from_accounting=true.",
    (422, "cash_payroll_no_data"): "1С не нашла зарплату к выплате через кассу. Проверьте проведение начисления, месяц, способ выплаты сотрудников и уже оформленные ведомости.",
    (409, "cash_payroll_changed"): "Суммы к выплате или НДФЛ изменились. Сформируйте и проверьте новую ведомость.",
    (409, "bank_payroll_basis_not_posted"): "Сначала проведите ведомость в банк.",
    (409, "bank_payroll_already_paid"): "По ведомости в банк нет остатка к перечислению.",
    (409, "bank_payroll_debit_changed"): "Дата или сумма банковского списания не соответствует ведомости. Проверьте документ и остаток к перечислению.",
    (409, "bank_payroll_has_payment"): "Сначала отмените проведение документов оплаты по ведомости в банк.",
    (409, "cash_payroll_basis_not_posted"): "Сначала проведите кассовую ведомость.",
    (409, "cash_payroll_already_paid"): "По кассовой ведомости нет остатка к выдаче.",
    (409, "cash_payroll_order_changed"): "Дата или сумма РКО не соответствует кассовой ведомости. Проверьте документ и остаток к выдаче.",
    (409, "cash_payroll_has_payment"): "Сначала отмените проведение документов выдачи по кассовой ведомости.",
    (422, "document_state_not_changed"): "1С отклонила изменение состояния документа.",
    (422, "document_details_too_large"): "Табличная часть превышает допустимый объём выгрузки.",
    (422, "invalid_document_value"): "Проверьте типы и значения реквизитов и строк по схеме документа.",
    (422, "unsupported_document_calculation"): "Для этого вида расчёта сумм требуется редактирование в 1С.",
    (422, "print_construction_operation_required"): "Для этой формы выберите реализацию с видом операции «Строительные работы».",
    (422, "print_foreign_currency_required"): "Для этой формы выберите документ в иностранной валюте.",
    (422, "print_document_kind_required"): "Печатная форма доступна для другого вида счёта-фактуры. Выберите его через find_documents.",
    (422, "print_tax_operation_required"): "Для этой формы выберите кассовый или банковский документ с операцией уплаты налога.",
    (422, "print_vat_invoice_required"): "Для этой формы 1С требуется оформленный счёт-фактура. Создайте или проведите его отдельно.",
    (422, "print_linked_invoice_required"): "Укажите связанный счёт покупателю в реализации и повторите печать.",
    (422, "print_unavailable"): "1С не сформировала запрошенную печатную форму.",
    (422, "print_too_large"): "PDF превышает допустимый размер 16 МБ.",
    (422, "print_label_template_required"): "Укажите UUID доступного шаблона товарной этикетки из find_references.",
    (422, "print_goods_required"): "Для товарных этикеток в поступлении нужны строки товаров.",
    (422, "print_asset_required"): "Для этой формы нужно поступление с заполненными строками основных средств.",
    (422, "print_discrepancy_required"): "Для ТОРГ-2 нужен сохранённый акт о расхождениях по этому поступлению.",
    (422, "print_posted_document_required"): "Для этой справки нужен проведённый валютный документ.",
    (422, "print_labels_limit"): "Для одного PDF доступно до 200 этикеток.",
    (422, "contract_template_required"): "Укажите UUID доступного шаблона договора из find_references.",
    (422, "document_register_too_large"): "В реестре больше 500 документов. Укажите более короткий период.",
    (422, "account_report_unavailable"): "1С не вернула табличный документ отчёта.",
    (422, "account_report_too_wide"): "Ширина сформированного отчёта превышает предел выдачи. Уточните отбор.",
    (500, "invoice_fill_failed"): "Штатное заполнение счёта завершилось ошибкой 1С.",
    (500, "internal_error"): "Операция завершилась внутренней ошибкой 1С.",
    (503, "document_metadata_unavailable"): "1С ещё регистрирует метаданные документов. Повторите запрос позже.",
}


def json_detail_numbers(value):
    """Keep dynamic fields as JSON values and leave the typed document total as Decimal."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {key: json_detail_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_detail_numbers(item) for item in value]
    return value


JsonDetails = Annotated[dict[str, JsonValue], BeforeValidator(json_detail_numbers)]
JsonValueFrom1C = Annotated[JsonValue, BeforeValidator(json_detail_numbers)]


class InventoryDiscrepancy(BaseModel):
    line_number: int
    item: JsonDetails | None
    book_quantity: Decimal
    actual_quantity: Decimal
    difference: Decimal
    kind: Literal["surplus", "shortage"]


class FillValidationIssue(BaseModel):
    text: str
    section: str
    field: str


class FillValidationResult(BaseModel):
    passed: bool
    issue_count: int
    issues: list[FillValidationIssue]


class Document(BaseModel):
    id: UUID
    organization_id: UUID
    document_type: str
    number: str
    date: str
    amount: Decimal | None
    currency: str | None
    posted: bool
    comment: str
    marked_for_deletion: bool = False
    revision: str | None = None
    fields: JsonDetails | None = None
    table_parts: dict[str, list[JsonDetails]] | None = None
    inventory_discrepancies: list[InventoryDiscrepancy] | None = None
    validation: FillValidationResult | None = Field(default=None, exclude_if=lambda value: value is None)


class DocumentPage(BaseModel):
    documents: list[Document]
    next_offset: int | None


class Reference(BaseModel):
    id: UUID
    name: str
    code: str
    has_default_bank_account: bool | None = None
    fields: JsonDetails | None = None
    marked_for_deletion: bool | None = None
    revision: str | None = None


class ReferencePage(BaseModel):
    catalog_type: str
    items: list[Reference]
    next_offset: int | None


class CatalogType(BaseModel):
    catalog_type: str
    title: str
    fields: dict[str, JsonValue]
    can_create: bool
    can_update: bool
    state_actions: list[str]


class CatalogTypes(BaseModel):
    catalog_types: list[CatalogType]


class ReferenceWrite(Reference):
    catalog_type: str
    marked_for_deletion: bool
    revision: str


class PrintForm(BaseModel):
    id: str
    title: str


class DocumentPrintForm(PrintForm):
    can_request: bool
    reason: str | None = None
    message: str | None = None
    parameters: dict[str, JsonValue] | None = None


class DocumentPrintForms(BaseModel):
    id: UUID
    organization_id: UUID
    document_type: str
    print_forms: list[DocumentPrintForm]


class DocumentType(BaseModel):
    document_type: str
    title: str
    print_forms: list[PrintForm]
    create_fields: list[str]
    create_table_parts: list[str]
    update_fields: list[str]
    edit_schema: dict[str, JsonValue] | None = None
    can_create: bool = False
    can_update: bool = False
    state_actions: list[str] | None = None
    base_document_types: list[str] | None = None
    can_fill_from_accounting: bool = False
    workflows: list[Workflow] | None = Field(default=None, exclude_if=lambda value: value is None)


class DocumentTypes(BaseModel):
    document_types: list[DocumentType]
    workflows: list[Workflow] | None = Field(default=None, exclude_if=lambda value: value is None)


class BaseDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_type: str
    document_id: UUID


OffsetAmount = Annotated[Decimal, Field(gt=0, max_digits=15, decimal_places=2)]


class DebtOffsetSide(BaseDocument):
    contract_id: UUID
    expected_balance: OffsetAmount


class DebtOffset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["customer_advance", "supplier_advance", "mutual_offset"]
    date: date
    counterparty_id: UUID
    amount: OffsetAmount
    debit: DebtOffsetSide
    credit: DebtOffsetSide


class OffsetBalances(BaseModel):
    model_config = ConfigDict(extra="forbid")

    debit: OffsetAmount
    credit: OffsetAmount


class WriteResult(BaseModel):
    document_type: str
    organization_id: UUID
    id: UUID
    number: str
    posted: bool
    marked_for_deletion: bool = False
    correction_number: int | None = Field(default=None, exclude_if=lambda value: value is None)
    regulated_report: Literal["profit_tax_return", "income_tax_6ndfl", "insurance_contributions_rsv", "efs1_accidents"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )


class SavedFile(BaseModel):
    path: str
    bytes: int
    sha256: str


class SavedReportXml(SavedFile):
    files: list[str]


class SavedPdf(SavedFile):
    document_type: str
    document_id: UUID
    form: str


class SavedPrintPack(SavedPdf):
    forms: list[str]


class PrintSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    form: str
    template_id: UUID | None = None
    label_size: Literal["58x30", "58x40", "58x60"] | None = None


class SavedDocumentRegister(SavedFile):
    document_type: str
    organization_id: UUID
    date_from: date
    date_to: date


class AccountingScope(BaseModel):
    organization_id: UUID
    date_from: date
    date_to: date
    counterparty_id: UUID | None
    next_offset: int | None


class AccountingEntry(BaseModel):
    period: str
    registrar: JsonDetails | None
    line_number: int
    debit_account: str
    credit_account: str
    amount: Decimal
    debit_quantity: Decimal | None = None
    credit_quantity: Decimal | None = None
    description: str
    debit_analytics: list[JsonValueFrom1C]
    credit_analytics: list[JsonValueFrom1C]


class AccountingEntries(AccountingScope):
    account: str
    register_name: Literal["Хозрасчетный"]
    entries: list[AccountingEntry]


class ReportCell(BaseModel):
    column: int
    text: str
    number: Decimal | None = None


class ReportRow(BaseModel):
    row: int
    cells: list[ReportCell]


AccountReportKind = Literal["trial_balance", "account_card", "account_analysis", "general_trial_balance", "cash_book",
                            "express_check", "month_close_calculation", "vat_purchase_book", "vat_sales_book",
                            "vat_reconciliation", "vat_return_draft", "profit_tax_return_draft", "income_tax_6ndfl_draft",
                            "insurance_contributions_rsv_draft", "efs1_accidents_draft", "usn_advance", "ens_reconciliation",
                            "quarter_readiness"]
YEAR_TO_DATE_RETURN_ERRORS = {
    "profit_tax_return_draft": "profit_return",
    "income_tax_6ndfl_draft": "income_tax_return",
    "insurance_contributions_rsv_draft": "insurance_return",
    "efs1_accidents_draft": "efs1_accidents",
}
REGULATED_XML_PREFIXES = {
    "profit_tax_return_draft": "profit-return",
    "income_tax_6ndfl_draft": "6ndfl",
    "insurance_contributions_rsv_draft": "rsv",
    "efs1_accidents_draft": "efs1-accidents",
}
REGULATED_RETURN_PERIOD_ERRORS = {
    "profit_tax_return": "invalid_profit_return_period",
    "income_tax_6ndfl": "invalid_income_tax_return_period",
    "insurance_contributions_rsv": "invalid_insurance_return_period",
    "efs1_accidents": "invalid_efs1_accidents_period",
}
VatBookSection = Literal["main", "additional_for_period", "additional_recorded_in_period"]
VAT_BOOKS = {"vat_purchase_book": "КнигаПокупок", "vat_sales_book": "КнигаПродаж"}


class ReportDocument(BaseModel):
    row: int
    column: int
    document_type: str
    document_id: UUID


class MonthCloseCalculation(BaseModel):
    id: str
    title: str
    available: bool
    outdated: bool


class VatReconciliationAmounts(BaseModel):
    debit_68_02: Decimal
    credit_68_02: Decimal
    settlement_debit: Decimal
    settlement_credit: Decimal
    purchase_main: Decimal
    sales_main: Decimal
    purchase_additional_for_period: Decimal
    sales_additional_for_period: Decimal
    purchase_additional_recorded_in_period: Decimal
    sales_additional_recorded_in_period: Decimal
    purchase_difference: Decimal
    sales_difference: Decimal
    pending_input_vat: Decimal


class VatSourceDocument(BaseModel):
    document_type: str
    document_id: UUID
    title: str


class VatReconciliationEntry(BaseModel):
    status: Literal["matched", "difference", "period_shift", "settlement", "pending_input"]
    registrar: VatSourceDocument | None
    source_documents: list[VatSourceDocument]
    source_documents_truncated: bool
    tax_quarters: list[date]
    amounts: VatReconciliationAmounts


class VatReconciliation(BaseModel):
    only_issues: bool
    difference_count: int
    period_shift_count: int
    pending_input_count: int
    entry_count: int
    totals: VatReconciliationAmounts
    entries: list[VatReconciliationEntry]


VatReturnSection = Literal["summary", "validation", "control_ratios", "8", "8.1", "9", "9.1", "xml"]


class VatControlIndicator(BaseModel):
    section: str
    field: str
    label: str
    value: str
    amount: Decimal | None


class VatControlIssue(BaseModel):
    number: str
    section: str
    severity: int
    description: str
    detail: str
    recommendation: str
    indicators: list[VatControlIndicator]


class VatControlRatios(BaseModel):
    report_id: UUID
    issue_count: Annotated[int, Field(ge=0)]
    issues: list[VatControlIssue]


class VatReturnSectionRelevance(BaseModel):
    section: Literal["8", "8.1", "9", "9.1"]
    code: Literal[0, 1]


class VatReturnDraft(BaseModel):
    id: UUID
    number: str
    form: str
    section: VatReturnSection
    accrued: Decimal
    deductions: Decimal
    payable: Decimal
    refundable: Decimal
    export_error_count: int | None
    correction_number: int | None = Field(default=None, exclude_if=lambda value: value is None)
    section_relevance: list[VatReturnSectionRelevance] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )


class ProfitTaxReturnDraft(BaseModel):
    id: UUID
    number: str
    form: str


class IncomeTaxReturnDraft(BaseModel):
    id: UUID
    number: str
    form: str
    calculated_tax: Decimal
    withheld_tax: Decimal


class InsuranceContributionsReturnDraft(BaseModel):
    id: UUID
    number: str
    form: str
    payments: Decimal
    taxable_base: Decimal
    calculated_contributions: Decimal
    payable_contributions: Decimal


class Efs1AccidentsDraft(BaseModel):
    id: UUID
    number: str
    form: str
    payments: Decimal
    exempt_payments: Decimal
    taxable_base: Decimal
    assessed_contributions: Decimal
    effective_rate: Decimal


class UsnAdvance(BaseModel):
    tax_object: Literal["income", "income_minus_expenses"]
    tax_period_start: date
    income: Decimal
    expenses: Decimal
    tax_base: Decimal
    rate_percent: Decimal
    gross_tax: Decimal
    deduction_applied: Decimal
    trade_levy_applied: Decimal
    cash_register_deduction: Decimal
    assessed_tax: Decimal
    previous_assessed_advances: Decimal
    net_advance: Decimal
    amount_to_pay: Decimal
    amount_to_reduce: Decimal


class AccountReport(AccountingScope):
    organization_id: UUID | None
    date_from: date | None
    date_to: date | None
    account: str | None
    report: AccountReportKind
    report_name: str
    row_count: int
    column_count: int
    rows: list[ReportRow]
    summary: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    documents: list[ReportDocument] | None = Field(default=None, exclude_if=lambda value: value is None)
    only_issues: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    calculations: list[MonthCloseCalculation] | None = Field(default=None, exclude_if=lambda value: value is None)
    calculation: MonthCloseCalculation | None = Field(default=None, exclude_if=lambda value: value is None)
    vat_book_section: VatBookSection | None = Field(default=None, exclude_if=lambda value: value is None)
    vat_reconciliation: VatReconciliation | None = Field(default=None, exclude_if=lambda value: value is None)
    vat_return: VatReturnDraft | None = Field(default=None, exclude_if=lambda value: value is None)
    profit_tax_return: ProfitTaxReturnDraft | None = Field(default=None, exclude_if=lambda value: value is None)
    income_tax_6ndfl: IncomeTaxReturnDraft | None = Field(default=None, exclude_if=lambda value: value is None)
    insurance_contributions_rsv: InsuranceContributionsReturnDraft | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    efs1_accidents: Efs1AccidentsDraft | None = Field(default=None, exclude_if=lambda value: value is None)
    usn_advance: UsnAdvance | None = Field(default=None, exclude_if=lambda value: value is None)
    ens_reconciliation: EnsReconciliation | None = Field(default=None, exclude_if=lambda value: value is None)
    quarter_readiness: QuarterReadiness | None = Field(default=None, exclude_if=lambda value: value is None)
    requirements: ReportRequirements | None = Field(default=None, exclude_if=lambda value: value is None)
    control_ratios: VatControlRatios | None = Field(default=None, exclude_if=lambda value: value is None)
    xml_package: SavedReportXml | None = Field(default=None, exclude_if=lambda value: value is None)
    export_validation: FillValidationResult | None = Field(default=None, exclude_if=lambda value: value is None)


class ReportXmlFile(BaseModel):
    name: Annotated[str, Field(pattern=(
        r"^(?:[A-Za-z0-9][A-Za-z0-9_.-]{0,199}|"
        r"СФР_(?:[0-9]{10}|[0-9]{3}-[0-9]{3}-[0-9]{6}_[0-9]{6})_ЕФС-1_[0-9]{8}_"
        r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12})\.xml$"
    ))]
    content: str


class AccountReportExport(AccountReport):
    xml_files: Annotated[list[ReportXmlFile], Field(min_length=1, max_length=8)]


class MonthCloseDocument(BaseModel):
    document_type: str
    document_id: UUID
    date: str
    number: str


class MonthCloseSequence(BaseModel):
    requires_reposting: bool
    repost_from: str | None
    document: MonthCloseDocument | None
    has_skipped_documents: bool


class SavedMonthCloseResult(BaseModel):
    month: date
    recorded_at: str
    completed: bool


class MonthCloseReadiness(BaseModel):
    organization_id: UUID
    month: date
    date_to: date
    accounting_policy_configured: bool | None
    tax_system_configured: bool | None
    changes_blocked_on_month_start: bool | None
    changes_blocked_on_month_end: bool | None
    sequence: MonthCloseSequence | None
    last_saved_close_result: SavedMonthCloseResult | None
    close_result_readable: bool
    scanned_document_types: list[str]
    restricted_document_types: list[str]
    unposted_documents: list[MonthCloseDocument]
    next_offset: int | None
    scan_limit_reached: bool


class MonthCloseOperation(BaseModel):
    operation: str
    label: str
    group: int
    state: str
    required: bool
    outdated: bool
    pending: bool
    document_id: UUID | None
    error_notes: list[str] | None


class MonthClosePlan(BaseModel):
    organization_id: UUID
    month: date
    blockers: list[str]
    repost_from: str | None
    operations: list[MonthCloseOperation]
    pending_count: int
    plan_revision: str


PeriodRunStatus = Literal["completed", "no_action", "blocked", "incomplete", "stopped"]


class MonthCloseRun(BaseModel):
    status: PeriodRunStatus
    plan: MonthClosePlan
    messages: list[str]
    attempted_operations: list[str] | None = None


class RepostingPlan(BaseModel):
    organization_id: UUID
    date_from: date
    date_to: date
    required_from: str | None
    sequence_from: str | None
    settlements_from: str | None
    blockers: list[str]
    plan_revision: str


class RepostingRun(BaseModel):
    status: PeriodRunStatus
    plan: RepostingPlan
    posted_documents: int
    posting_errors: int
    updated_contracts: int
    settlement_errors: int
    error_date: date | None
    messages: list[str]


class FixedAssetLocation(BaseModel):
    organization_id: UUID
    asset_id: UUID
    as_of: date
    department: JsonDetails | None
    responsible_person: JsonDetails | None
    registrar: JsonDetails
    effective_at: str


class InventoryBalance(BaseModel):
    organization_id: UUID
    warehouse_id: UUID
    item_id: UUID
    as_of: date
    account: Literal["41.01"]
    quantity: Decimal


SettlementDirection = Literal["receivable", "payable"]


class SettlementBalance(BaseModel):
    counterparty: JsonDetails | None
    contract: JsonDetails | None
    document: JsonDetails | None
    amount: Decimal


class SettlementDebt(SettlementBalance):
    number: str | None
    document_date: date | None
    due_on: date | None
    due_source: Literal["document", "contract_date", "contract_days", "unknown"]
    days_overdue: int | None
    reductions: JsonDetails | None = None


class Settlements(BaseModel):
    organization_id: UUID
    counterparty_id: UUID | None
    as_of: date
    direction: SettlementDirection
    debts: list[SettlementDebt]
    advances: list[SettlementBalance]
    bank_accounting: JsonDetails
    settlement_account: JsonDetails
    advance_account: JsonDetails


class OverdueReport(BaseModel):
    organization_id: UUID
    as_of: date
    direction: SettlementDirection
    counterparty_id: UUID | None
    overdue_total: Decimal
    overdue_count: int
    not_due_total: Decimal
    unknown_due_total: Decimal
    advances_total: Decimal
    debts: list[SettlementDebt]
    advances: list[SettlementBalance]
    next_offset: int | None


class BankAllocation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    contract_id: UUID
    document_id: UUID | None = None
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    vat_rate: Literal["БезНДС", "НДС0", "НДС5", "НДС7", "НДС10", "НДС20", "НДС22"]
    vat_amount: Decimal = Field(default=Decimal(0), ge=0, max_digits=14, decimal_places=2)
    cash_flow_article_id: UUID | None = None


class BankDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    row_id: UUID
    counterparty_id: UUID
    allocations: list[BankAllocation] = Field(min_length=1, max_length=10)


class BankStatementResult(BaseModel):
    organization_id: UUID
    bank_account_id: UUID
    sha256: str
    date_from: date
    date_to: date
    rows_total: int
    opening: Decimal
    closing: Decimal
    incoming: Decimal
    outgoing: Decimal
    verified_totals: bool


class BankPreview(BankStatementResult):
    rows: list[JsonDetails]
    next_offset: int | None


class BankImport(BankStatementResult):
    rows: list[JsonDetails]


class SupplierReceiptKey(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_ref: str = Field(min_length=1, max_length=128)
    supplier_id: UUID
    incoming_number: str = Field(min_length=1, max_length=32)
    incoming_date: date


class PrimaryReceipt(SupplierReceiptKey):
    amount: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    fields: dict[str, JsonValue]
    goods: list[dict[str, JsonValue]] = Field(min_length=1, max_length=100)


class PrimaryImportRow(BaseModel):
    request_id: UUID
    source_ref: str
    incoming_number: str
    amount: Decimal
    status: Literal["new", "duplicate", "existing", "conflict", "package_conflict", "created_draft", "error"]
    document_id: UUID | None = None
    posted: bool | None = None
    error: str | None = None


class PrimaryImport(BaseModel):
    organization_id: UUID
    preview_sha256: str
    preview: bool
    rows: list[PrimaryImportRow]


PrimaryCheckAmount = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
VatRateName = Annotated[str, Field(min_length=1, max_length=32)]
PrimaryCheckStatus = Literal["posted", "draft", "missing", "duplicate", "mismatch", "duplicate_expected", "unavailable"]


class ExpectedPrimaryReceipt(SupplierReceiptKey):
    contract_id: UUID | None = None
    amount: PrimaryCheckAmount | None = None
    vat_by_rate: dict[VatRateName, PrimaryCheckAmount] | None = Field(default=None, min_length=1, max_length=20)


class PrimaryCheckRow(BaseModel):
    expected: ExpectedPrimaryReceipt
    status: PrimaryCheckStatus
    document_ids: list[UUID] = Field(default_factory=list)
    posted: bool | None = None
    contract_id: UUID | None = None
    amount: Decimal | None = None
    vat_by_rate: dict[str, Decimal] | None = None
    issues: list[Literal["contract_mismatch", "amount_mismatch", "vat_mismatch", "contract_unavailable",
                         "amount_unavailable", "vat_unavailable"]] = Field(default_factory=list)
    error: str | None = None


class PrimaryCheck(BaseModel):
    organization_id: UUID
    counts: dict[PrimaryCheckStatus, int]
    rows: list[PrimaryCheckRow]


class FixedPublication(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_error(exc: HTTPError) -> ToolError:
    fallback_detail = {
        401: "1С отклонила авторизацию. Проверьте учётную запись подключения.",
        403: "1С отказала в доступе. Проверьте права учётной записи на метод HTTP-сервиса.",
    }.get(exc.code, "1С вернула ошибку без распознанной причины. Проверьте журнал 1С.")
    fallback = ToolError(f"HTTP {exc.code}. {fallback_detail}")
    if exc.headers.get_content_type() != "application/json":
        return fallback
    try:
        raw = exc.read(MAX_ERROR_JSON + 1)
        if len(raw) > MAX_ERROR_JSON:
            return fallback
        body = json.loads(raw)
    except (OSError, ValueError):
        return fallback
    if not isinstance(body, dict) or not isinstance(body.get("error"), str):
        return fallback

    code = body["error"]
    message = API_ERRORS.get((exc.code, code))
    if message is None:
        return fallback
    fields = body.get("fields")
    user_message_codes = {"validation_failed", "posting_rejected", "catalog_validation_failed",
                          "document_number_conflict", "reconciliation_fill_failed", "print_unavailable",
                          "vat_return_export_failed", "regulated_report_export_failed"}
    if code in user_message_codes and isinstance(fields, list):
        names = [name for name in fields[:10] if isinstance(name, str) and re.fullmatch(r"[\w.\[\]]{1,100}", name)]
        if names:
            message += f" Поля 1С — {', '.join(names)}."
    messages = body.get("messages")
    if code in user_message_codes and isinstance(messages, list):
        user_texts = []
        for item in messages[:6]:
            value = item.get("text") if isinstance(item, dict) else None
            if isinstance(value, str) and 0 < len(value) <= 500:
                line = " ".join(value.split())
                if line.isprintable() and line not in user_texts:
                    user_texts.append(line)
        if user_texts:
            message += " Сообщения 1С — " + " / ".join(user_texts)
    # Native user messages are separate from stack traces and arbitrary response text.
    error_id = body.get("error_id")
    if isinstance(error_id, str) and len(error_id) == 36:
        try:
            reference = UUID(error_id)
        except ValueError:
            pass
        else:
            message += f" Код диагностики 1С {reference}."
    return ToolError(f"HTTP {exc.code} [{code}] {message}")


def call_1c(path, params, mime_type="application/json", max_bytes=MAX_JSON, payload=None):
    base = os.environ.get("LEDGER_BASE_URL", "").rstrip("/")
    url = urlsplit(base)
    local_http = url.scheme == "http" and url.hostname in ("127.0.0.1", "::1")
    if (url.scheme != "https" and not local_http) or not url.hostname or url.username is not None or url.query or url.fragment:
        raise ToolError("Invalid 1C publication URL")
    headers = {"Accept": mime_type}
    encoded_payload = None
    if payload is not None:
        try:
            encoded_payload = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except ValueError:
            raise ToolError("Invalid JSON document payload") from None
        if len(encoded_payload) > MAX_JSON:
            raise ToolError("Document payload is too large")
        headers["Content-Type"] = "application/json; charset=utf-8"
    # 1C expects %20 for spaces in HTTP service query parameters.
    suffix = "?" + urlencode(params, quote_via=quote) if params else ""
    request = Request(f"{base}/hs/ledger-agent/v2/{path}{suffix}", data=encoded_payload, headers=headers)
    user = os.environ.get("LEDGER_USER", "")
    password = os.environ.get("LEDGER_PASSWORD", "")
    if not user or not password or ":" in user:
        raise ToolError("Configure a 1C user and password")
    encoded = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    request.add_header("Authorization", f"Basic {encoded}")
    opener = build_opener(ProxyHandler({}), FixedPublication())
    try:
        timeout = int(os.environ.get("LEDGER_HTTP_TIMEOUT_SECONDS", "60"))
        if not 1 <= timeout <= 300:
            raise ValueError
    except ValueError:
        raise ToolError("LEDGER_HTTP_TIMEOUT_SECONDS must be an integer from 1 to 300") from None
    try:
        with opener.open(request, timeout=timeout) as response:
            if response.status not in (200, 201) or response.headers.get_content_type() != mime_type:
                raise ToolError("Unexpected response from 1C")
            content = response.read(max_bytes + 1)
    except HTTPError as exc:
        with exc:
            raise api_error(exc) from None
    except (TimeoutError, URLError, ConnectionError):
        raise ToolError("1C connection failed") from None
    if not content or len(content) > max_bytes:
        raise ToolError("Empty or oversized 1C response")
    return content


def decode_result(model, body):
    try:
        return model.model_validate(json.loads(body, parse_float=Decimal))
    except ValueError:
        raise ToolError("1C returned invalid document data") from None


def verify_scope(document, document_type, organization_id, document_id=None):
    if document.document_type != document_type or document.organization_id != organization_id:
        raise ToolError("1C returned a document outside the requested type or organization")
    if document_id is not None and document.id != document_id:
        raise ToolError("1C returned a different document")


REPORT_ACCOUNTS = ("20", "26", "44", "50", "51", "60", "62", "76", "90", "91")
POSTING_ACCOUNTS = tuple(sorted(set(REPORT_ACCOUNTS) | {"01", "02", "08", "19", "41", "68", "69", "70", "71", "94"}))


def accounting_query(organization_id, account, date_from, date_to, counterparty_id, limit, offset, max_limit,
                     report=None):
    if report in ("general_trial_balance", "cash_book", "express_check", "month_close_calculation",
                  "vat_reconciliation", "vat_return_draft", "usn_advance") or report in VAT_BOOKS or report in YEAR_TO_DATE_RETURN_ERRORS:
        if account is not None or counterparty_id is not None:
            if report == "express_check":
                raise ToolError("Для экспресс-проверки укажите организацию и период.")
            if report == "month_close_calculation":
                raise ToolError("Для справки-расчёта укажите организацию и месяц.")
            if report in VAT_BOOKS:
                raise ToolError("Для книги покупок или продаж укажите организацию и период без счёта или контрагента.")
            if report == "vat_reconciliation":
                raise ToolError("Для сверки НДС укажите организацию и квартал без счёта или контрагента.")
            if report == "vat_return_draft":
                raise ToolError("Для черновика декларации укажите организацию, квартал и UUID документа.")
            if report in YEAR_TO_DATE_RETURN_ERRORS:
                raise ToolError(API_ERRORS[400, f"invalid_{YEAR_TO_DATE_RETURN_ERRORS[report]}_selection"])
            if report == "usn_advance":
                raise ToolError("Для расчёта аванса УСН укажите только организацию и период.")
            raise ToolError("Для общей ОСВ и кассовой книги не передавайте счёт или контрагента.")
    else:
        accounts = REPORT_ACCOUNTS if report else POSTING_ACCOUNTS
        if account is None or account[:2] not in accounts or not re.fullmatch(r"[0-9]{2}(?:\.[\w.]{1,13})?", account):
            raise ToolError(f"Укажите один из счетов {', '.join(accounts)} или субсчёт, например 62.01.")
        filter_accounts = ("60", "62") if report else ("60", "62", "76")
        if counterparty_id is not None and account[:2] not in filter_accounts:
            raise ToolError("Отбор по контрагенту доступен для отчётов по 60 и 62 и проводок по 60, 62 и 76.")
    if not 0 <= (date_to - date_from).days <= 365:
        raise ToolError("Укажите период в порядке возрастания. Максимум 366 дней включительно.")
    if not 1 <= limit <= max_limit or not 0 <= offset <= 10000:
        raise ToolError(f"Используйте limit от 1 до {max_limit} и offset от 0 до 10000.")
    params = dict(organization_id=str(organization_id), date_from=date_from.isoformat(),
                  date_to=date_to.isoformat(), limit=limit, offset=offset)
    if account is not None:
        params["account"] = account
    if counterparty_id is not None:
        params["counterparty_id"] = str(counterparty_id)
    return params


def verify_accounting_scope(result, organization_id, account, date_from, date_to, counterparty_id):
    actual = (result.organization_id, result.account, result.date_from, result.date_to, result.counterparty_id)
    if actual != (organization_id, account, date_from, date_to, counterparty_id):
        raise ToolError("1С вернула данные с другими параметрами организации, счёта, периода или контрагента.")


def is_full_quarter(date_from: date, date_to: date) -> bool:
    if date_from.day != 1 or date_from.month not in (1, 4, 7, 10):
        return False
    last_month = date_from.month + 2
    return date_to == date(date_from.year, last_month, monthrange(date_from.year, last_month)[1])


def is_year_to_date_quarter(date_from: date, date_to: date) -> bool:
    return (
        date_from == date(date_to.year, 1, 1)
        and date_to.month in (3, 6, 9, 12)
        and date_to.day == monthrange(date_to.year, date_to.month)[1]
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def list_accounting_entries(
    organization_id: UUID, account: str, date_from: date, date_to: date,
    counterparty_id: UUID | None = None, limit: int = 30, offset: int = 0,
) -> AccountingEntries:
    """Read active postings from the 1C Хозрасчетный register for accounts 01, 02, 08, 19, 20, 26, 41, 44, 50, 51, 60, 62, 68, 69, 70, 71, 76, 90, 91, 94.

    Both dates are inclusive. Includes matching subaccounts, debit/credit analytics and quantities, amount and source document UUID.
    counterparty_id is supported for accounts 60, 62 and 76 and matches the side of the requested account.
    Continue with next_offset. This tool reads existing postings and does not change the accounting register.
    """
    params = accounting_query(organization_id, account, date_from, date_to, counterparty_id, limit, offset, 100)
    result = decode_result(AccountingEntries, call_1c("accounting-entries", params, max_bytes=MAX_ACCOUNTING_JSON))
    verify_accounting_scope(result, organization_id, account, date_from, date_to, counterparty_id)
    return result


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
def generate_account_report(
    report: AccountReportKind, organization_id: UUID | None = None, date_from: date | None = None,
    date_to: date | None = None, account: str | None = None,
    counterparty_id: UUID | None = None, limit: int | None = None, offset: int = 0,
    only_issues: bool | None = None,
    calculation: Annotated[str | None, Field(min_length=1, max_length=160)] = None,
    vat_book_section: VatBookSection | None = None,
    report_document_id: UUID | None = None,
    vat_return_section: VatReturnSection | None = None,
    vat_return_correction_number: Annotated[int | None, Field(
        ge=0, le=999,
    )] = None,
    fns_filename: str | None = None,
    expected_receipts: Annotated[list[ExpectedPrimaryReceipt] | None, Field(max_length=50)] = None,
    regulated_report_section: Literal["summary", "validation", "xml"] | None = None,
    describe: bool = False,
) -> AccountReport:
    """Form a report for one organization and period. Pass describe=true to see the selected report's parameters and an example. Use next_offset for the next page."""
    if describe:
        return AccountReport(
            report=report, report_name=report, organization_id=None, date_from=None, date_to=None,
            account=None, counterparty_id=None, next_offset=None, row_count=0, column_count=0, rows=[],
            requirements=report_requirements(report),
        )
    if organization_id is None or date_from is None or date_to is None:
        raise ToolError("Для отчёта укажите organization_id, date_from и date_to. Для схемы передайте describe=true.")
    if regulated_report_section is not None and report not in REGULATED_XML_PREFIXES:
        available = ", ".join(REGULATED_XML_PREFIXES)
        raise ToolError(f"Параметр regulated_report_section доступен для следующих отчётов: {available}.")
    if report == "quarter_readiness":
        extra_filters = (account, counterparty_id, only_issues, calculation, vat_book_section, report_document_id,
                         vat_return_section, vat_return_correction_number, limit)
        if offset or any(value is not None for value in extra_filters) or not is_full_quarter(date_from, date_to):
            raise ToolError("Для готовности квартала укажите организацию и полный календарный квартал. "
                            "Дополнительно можно передать fns_filename и expected_receipts.")
        if expected_receipts and any(not date_from <= row.incoming_date <= date_to for row in expected_receipts):
            raise ToolError("В реестре первички есть документ вне квартала.")
        readiness = generate_quarter_readiness(organization_id, date_from, date_to, fns_filename, expected_receipts)
        return AccountReport(
            report=report, report_name="Готовность квартала", organization_id=organization_id,
            date_from=date_from, date_to=date_to, account=None, counterparty_id=None,
            next_offset=None, row_count=0, column_count=0, rows=[], quarter_readiness=readiness,
        )
    if expected_receipts is not None:
        raise ToolError("Параметр expected_receipts доступен для quarter_readiness.")
    if report == "ens_reconciliation":
        extra_filters = (account, counterparty_id, only_issues, calculation, vat_book_section, report_document_id,
                         vat_return_section, vat_return_correction_number)
        if fns_filename is None or any(value is not None for value in extra_filters):
            raise ToolError("Для сверки ЕНС передайте только организацию, период, fns_filename и параметры страницы.")
        reconciliation = generate_ens_reconciliation(
            organization_id, date_from, date_to, fns_filename, 10 if limit is None else limit, offset,
        )
        return AccountReport(
            report=report, report_name="Сверка ЕНС с ФНС", organization_id=organization_id,
            date_from=date_from, date_to=date_to, account="68.90", counterparty_id=None,
            next_offset=reconciliation.next_offset, row_count=reconciliation.difference_count,
            column_count=0, rows=[], ens_reconciliation=reconciliation,
        )
    if fns_filename is not None:
        raise ToolError("Параметр fns_filename доступен для ens_reconciliation и quarter_readiness.")
    limit = 30 if limit is None else limit
    params = accounting_query(organization_id, account, date_from, date_to, counterparty_id, limit, offset, 50, report)
    params["report"] = report
    if regulated_report_section is not None:
        params["regulated_report_section"] = regulated_report_section
    if report == "month_close_calculation":
        if date_from.day != 1 or date_to != date_from.replace(day=monthrange(date_from.year, date_from.month)[1]):
            raise ToolError(API_ERRORS[400, "invalid_calculation_period"])
        if calculation is not None:
            params["calculation"] = calculation
    elif calculation is not None:
        raise ToolError("Параметр calculation доступен для справок-расчётов закрытия месяца.")
    if report in VAT_BOOKS:
        params["vat_book_section"] = vat_book_section or "main"
    elif vat_book_section is not None:
        raise ToolError("Параметр vat_book_section доступен для книг покупок и продаж.")
    if report == "vat_reconciliation" and not is_full_quarter(date_from, date_to):
        raise ToolError(API_ERRORS[400, "invalid_vat_reconciliation_period"])
    if report == "usn_advance" and (date_to.month == 12 or not is_year_to_date_quarter(date_from, date_to)):
        raise ToolError(API_ERRORS[400, "invalid_usn_advance_period"])
    if report == "vat_return_draft":
        if (report_document_id is None) == (vat_return_correction_number is None) or not is_full_quarter(date_from, date_to):
            raise ToolError(API_ERRORS[400, "invalid_vat_return_selection"])
        if report_document_id is not None:
            params["report_document_id"] = str(report_document_id)
        else:
            params["vat_return_correction_number"] = str(vat_return_correction_number)
        params["vat_return_section"] = "summary" if vat_return_section == "control_ratios" else vat_return_section or "summary"
    elif report in YEAR_TO_DATE_RETURN_ERRORS:
        error_prefix = YEAR_TO_DATE_RETURN_ERRORS[report]
        if report_document_id is None or vat_return_section is not None or vat_return_correction_number is not None:
            raise ToolError(API_ERRORS[400, f"invalid_{error_prefix}_selection"])
        if not is_year_to_date_quarter(date_from, date_to):
            raise ToolError(API_ERRORS[400, f"invalid_{error_prefix}_period"])
        params["report_document_id"] = str(report_document_id)
    elif report_document_id is not None or vat_return_section is not None or vat_return_correction_number is not None:
        raise ToolError("Параметры выбора декларации и её раздела доступны для отчёта vat_return_draft.")
    if only_issues is not None:
        if report not in ("express_check", "vat_reconciliation"):
            raise ToolError("Параметр only_issues доступен для экспресс-проверки и сверки НДС.")
        params["only_issues"] = "true" if only_issues else "false"
    export_xml = vat_return_section == "xml" or regulated_report_section == "xml"
    if export_xml:
        directory = print_directory()
        payload = call_1c("account-report", params, max_bytes=4 * ((MAX_REPORT_XML + 2) // 3) + MAX_ACCOUNTING_JSON)
        export = decode_result(AccountReportExport, payload)
        result = AccountReport.model_validate(export.model_dump(exclude={"xml_files", "xml_package"}))
    else:
        result = decode_result(AccountReport, call_1c("account-report", params, max_bytes=MAX_ACCOUNTING_JSON))
    verify_accounting_scope(result, organization_id, account, date_from, date_to, counterparty_id)
    if result.report != report:
        raise ToolError("1С вернула другой отчёт.")
    if report == "usn_advance" and (result.report_name != "РасчетАвансаУСН" or result.usn_advance is None):
        raise ToolError("1С вернула данные другого отчёта по УСН.")
    if report == "express_check" and (
        result.report_name != "ЭкспрессПроверкаВеденияУчета" or result.only_issues != bool(only_issues)
        or result.summary is None or result.documents is None
    ):
        raise ToolError("1С вернула некорректный результат экспресс-проверки.")
    if report == "month_close_calculation" and (
        (calculation is None and result.calculations is None)
        or (calculation is not None and (result.calculation is None or result.calculation.id != calculation))
    ):
        raise ToolError("1С вернула другие данные по справкам-расчётам.")
    if report in VAT_BOOKS and (
        result.report_name != VAT_BOOKS[report] or result.vat_book_section != params["vat_book_section"]
        or result.summary is None or result.documents is None
    ):
        raise ToolError("1С вернула другие данные по книге НДС.")
    if report == "vat_reconciliation" and (
        result.report_name != "СверкаНДС" or result.vat_reconciliation is None
        or result.vat_reconciliation.only_issues != bool(only_issues)
    ):
        raise ToolError("1С вернула другие данные по сверке НДС.")
    if report == "profit_tax_return_draft" and (
        result.report_name != "РегламентированныйОтчетПрибыль" or result.profit_tax_return is None
        or result.profit_tax_return.id != report_document_id
    ):
        raise ToolError("1С вернула данные другой декларации по налогу на прибыль.")
    if report == "income_tax_6ndfl_draft" and (
        result.report_name != "РегламентированныйОтчет6_НДФЛ" or result.income_tax_6ndfl is None
        or result.income_tax_6ndfl.id != report_document_id
    ):
        raise ToolError("1С вернула данные другого расчёта 6-НДФЛ.")
    if report == "insurance_contributions_rsv_draft" and (
        result.report_name != "РегламентированныйОтчетРасчетПоСтраховымВзносам"
        or result.insurance_contributions_rsv is None or result.insurance_contributions_rsv.id != report_document_id
    ):
        raise ToolError("1С вернула данные другого расчёта РСВ.")
    if report == "efs1_accidents_draft" and (
        result.report_name != "РегламентированныйОтчетЕФС1ОСС"
        or result.efs1_accidents is None or result.efs1_accidents.id != report_document_id
    ):
        raise ToolError("1С вернула данные другого расчёта ЕФС-1.")
    if regulated_report_section in ("validation", "xml"):
        validation = result.export_validation
        if validation is None or validation.issue_count < len(validation.issues):
            raise ToolError("1С не вернула корректный протокол проверки выгрузки.")
        if export_xml:
            if not validation.passed or len(export.xml_files) != 1:
                raise ToolError("1С не подтвердила выгрузку одного XML-файла регламентированного отчёта.")
            result.xml_package = save_report_xml_package(
                directory, report_document_id, export.xml_files, REGULATED_XML_PREFIXES[report],
            )
    if report == "vat_return_draft":
        vat_return = result.vat_return
        if (
            result.report_name != "РегламентированныйОтчетНДС" or vat_return is None
            or vat_return.section != params["vat_return_section"]
            or (report_document_id is not None and vat_return.id != report_document_id)
            or (vat_return_correction_number is not None and vat_return.correction_number != vat_return_correction_number)
        ):
            raise ToolError("1С вернула данные другой декларации по НДС.")
        if export_xml:
            result.xml_package = save_report_xml_package(directory, vat_return.id, export.xml_files, "vat-return")
        if vat_return_section == "control_ratios":
            protocol = run_vat_control_ratios(organization_id, vat_return.id, offset, limit)
            vat_return.section = "control_ratios"
            result.control_ratios = protocol
            result.row_count, result.column_count = protocol.issue_count, 4
            result.next_offset = offset + len(protocol.issues) if offset + len(protocol.issues) < protocol.issue_count else None
            result.rows = [
                ReportRow(row=index, cells=[
                    ReportCell(column=column, text=value)
                    for column, value in enumerate((issue.number, issue.section, issue.description, issue.detail), 1)
                ])
                for index, issue in enumerate(protocol.issues, offset + 1)
            ]
    return result


def generate_ens_reconciliation(
    organization_id: UUID, date_from: date, date_to: date, filename: str, limit: int, offset: int,
) -> EnsReconciliation:
    if not FNS_DATE <= date_from <= date_to or (date_to - date_from).days > 365 or not 1 <= limit <= 50 or not 0 <= offset <= 10_000:
        raise ToolError("Для сверки ЕНС укажите период до 366 дней начиная с 2024 года и limit от 1 до 50.")
    try:
        fns = read_fns_statement(filename)
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    if (fns.date_from, fns.date_to) != (date_from, date_to):
        raise ToolError("Период выгрузки ФНС не совпадает с периодом сверки.")
    params = dict(report="ens_ledger", organization_id=str(organization_id),
                  date_from=date_from.isoformat(), date_to=date_to.isoformat())
    book = decode_result(BookStatement, call_1c("account-report", params, max_bytes=MAX_ACCOUNTING_JSON))
    if (book.organization_id, book.date_from, book.date_to) != (organization_id, date_from, date_to):
        raise ToolError("1С вернула данные другой организации или периода.")
    if book.inn != fns.inn:
        raise ToolError("ИНН в выгрузке ФНС не совпадает с ИНН выбранной организации.")
    return reconcile_ens(book, fns, limit, offset)


def quarter_check_unavailable(code: str, exc: ToolError) -> QuarterCheck:
    return QuarterCheck(code=code, status="unavailable", message=str(exc),
                        next_step="Устраните причину и повторите проверку.")


def quarter_primary(organization_id: UUID, expected: list[ExpectedPrimaryReceipt] | None) -> QuarterCheck:
    if expected is None:
        return QuarterCheck(code="primary", status="review", message="Реестр ожидаемой первички не передан.",
                            next_step="Передайте expected_receipts за квартал.")
    if not expected:
        return QuarterCheck(code="primary", status="passed", message="Передан пустой реестр ожидаемой первички.")
    try:
        return summarize_primary(check_primary_documents(organization_id, expected))
    except ToolError as exc:
        return quarter_check_unavailable("primary", exc)


def quarter_ens(organization_id: UUID, start: date, end: date, filename: str | None) -> QuarterCheck:
    if filename is None:
        return QuarterCheck(code="ens", status="review", message="Для сверки ЕНС нужна выписка ФНС.",
                            next_step="Передайте файл ФНС за квартал в fns_filename.")
    try:
        data = generate_ens_reconciliation(organization_id, start, end, filename, 5, 0)
    except ToolError as exc:
        return quarter_check_unavailable("ens", exc)
    issues = [QuarterIssue(
        code=f"ens_{row.direction}", message="Разница между движениями в 1С и ФНС.", date=row.date,
        amount=row.difference, source_ref=", ".join(row.fns_ids) or None,
        document_ids=[row.book_sources[0].document.id] if row.book_sources else [],
        document_type=row.book_sources[0].document.type.removeprefix("Документ.") if row.book_sources else None,
    ) for row in data.differences]
    for code, amount in (("ens_opening", data.opening_difference), ("ens_closing", data.closing_difference)):
        if amount:
            issues.append(QuarterIssue(code=code, message="Сальдо 1С и ФНС расходится.", amount=amount))
    return QuarterCheck(code="ens", status="blocked" if issues else "passed",
                        message=f"Сальдо на конец в 1С {data.book.closing} ₽, по ФНС {data.fns.closing} ₽. "
                                f"Дней и направлений с расхождениями — {data.difference_count}.",
                        next_step="Откройте ens_reconciliation и разберите строки сверки." if issues else None,
                        issues=issues)


def generate_quarter_readiness(organization_id, start, end, fns_filename, expected_receipts) -> QuarterReadiness:
    scope = dict(organization_id=organization_id, date_from=start, date_to=end)
    params = dict(report="quarter_readiness_facts", organization_id=str(organization_id),
                  date_from=start.isoformat(), date_to=end.isoformat())
    facts = decode_result(QuarterFacts, call_1c("account-report", params))
    if (facts.organization_id, facts.date_from, facts.date_to) != (organization_id, start, end):
        raise ToolError("1С вернула данные другой организации или квартала.")
    year_start = start.replace(month=1)
    months = []
    for month_number in range(start.month, end.month + 1):
        month = start.replace(month=month_number)
        try:
            months.append(summarize_month(get_month_close_plan(organization_id, month),
                                          check_month_close(organization_id, month, limit=5)))
        except ToolError as exc:
            months.append(QuarterMonth(month=month, check=quarter_check_unavailable("month_close", exc)))

    checks = [
        quarter_primary(organization_id, expected_receipts),
        quarter_ens(organization_id, start, end, fns_filename),
    ]
    forms = []
    if facts.tax_profile == "osno_vat":
        try:
            vat = generate_account_report("vat_reconciliation", **scope, only_issues=True, limit=5).vat_reconciliation
            checks.append(summarize_vat(vat))
        except ToolError as exc:
            checks.append(quarter_check_unavailable("vat", exc))
        vat_form = summarize_saved_form("vat_return", start, end, facts.forms.get("vat_return"), required=True)
        forms.extend((vat_form, summarize_saved_form("profit_tax_return", year_start, end,
                                                     facts.forms.get("profit_tax_return"), required=True)))
        if vat_form.status == "saved":
            draft = vat_form.documents[0]
            try:
                details = generate_account_report("vat_return_draft", **scope, report_document_id=draft.document_id,
                                                  limit=1).vat_return
                draft.amount = details.payable - details.refundable
                errors = details.export_error_count
                status = "blocked" if errors else "review"
                message = f"В сохранённой проверке выгрузки ошибок — {errors}." if errors is not None else (
                    "В форме нет сохранённого протокола проверки выгрузки."
                )
                checks.append(QuarterCheck(
                    code="vat_form", status=status, message=message,
                    next_step="Откройте сохранённый протокол и проверьте контрольные соотношения декларации.",
                    issues=[QuarterIssue(code="vat_form", message=message, amount=draft.amount,
                                         document_type="РегламентированныйОтчет", document_ids=[draft.document_id])],
                ))
            except ToolError as exc:
                checks.append(quarter_check_unavailable("vat_form", exc))
    elif facts.tax_profile == "usn":
        checks.append(QuarterCheck(code="vat", status="not_applicable", message="Для выбранного профиля БП нет квартальной сверки НДС."))
        if end.month == 12:
            forms.append(quarter_form("usn_annual", year_start, end, "review", "Нужна проверка годовой декларации УСН.",
                                      next_step="Подготовьте и проверьте годовую форму в БП."))
        else:
            try:
                advance = generate_account_report("usn_advance", organization_id, year_start, end, limit=1).usn_advance
                forms.append(summarize_usn_notice(start, end, facts.usn_notifications, advance.net_advance))
            except ToolError as exc:
                checks.append(quarter_check_unavailable("usn_advance", exc))
                forms.append(quarter_form("usn_notification", start, end, "review", "Текущий аванс не подтверждён.",
                                          documents=facts.usn_notifications or (), next_step="Перечитайте расчёт аванса в БП."))
    else:
        message = "УСН с НДС требует отдельного профиля проверок." if facts.tax_profile == "usn_vat" else (
            "Профиль налогообложения не подтверждён или выходит за рамки проверки."
        )
        checks.append(QuarterCheck(code="tax_profile", status="review", message=message,
                                   next_step="Сверьте учётную политику и применимость форм за период."))

    for code in ("income_tax_6ndfl", "insurance_contributions_rsv", "efs1_accidents"):
        forms.append(summarize_saved_form(code, year_start, end, facts.forms.get(code), required=facts.payroll_activity))
    check_statuses = [item.status for item in checks] + [item.check.status for item in months]
    blocked = check_statuses.count("blocked") + sum(form.status in {"missing", "multiple", "mismatch"} for form in forms)
    review = sum(status in ("review", "unavailable") for status in check_statuses) + sum(
        form.status in {"saved", "review", "unavailable"} for form in forms
    )
    return QuarterReadiness(
        tax_profile=facts.tax_profile, payroll_activity=facts.payroll_activity,
        status="blocked" if blocked else "needs_review" if review else "checks_passed",
        blocking_items=blocked, review_items=review, months=months, checks=checks, forms=forms,
    )


def run_vat_control_ratios(organization_id: UUID, report_id: UUID, offset: int, limit: int) -> VatControlRatios:
    client = Path(os.environ.get("LEDGER_VAT_CONTROL_CLIENT", ""))
    if not client.is_absolute() or not client.is_file():
        raise ToolError("Для проверки контрольных соотношений укажите путь к тонкому клиенту 1С в LEDGER_VAT_CONTROL_CLIENT.")
    nonce = uuid4()
    output = Path(tempfile.gettempdir()) / f"ledger-vat-{nonce}.log"
    parameter = f"LedgerAgent.VATControl|{report_id}|{organization_id}|{nonce}|{offset}|{limit}"
    command = [
        str(client), "ENTERPRISE", "/WS" + os.environ["LEDGER_BASE_URL"].rstrip("/"),
        "/N" + os.environ["LEDGER_USER"], "/P" + os.environ["LEDGER_PASSWORD"],
        "/DisableStartupDialogs", "/DisableStartupMessages", "/Out" + str(output), "/C" + parameter,
    ]
    startup = None
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    try:
        subprocess.run(command, check=True, timeout=150, startupinfo=startup, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with output.open("rb") as handle:
            data = handle.read(2 * MAX_ACCOUNTING_JSON + 1)
        if len(data) > 2 * MAX_ACCOUNTING_JSON:
            raise ToolError("Протокол контрольных соотношений превышает допустимый размер.")
        prefix = f"LedgerAgent.VATControl|{nonce}|"
        parts: list[str] = []
        part_count = 0
        for line in data.decode("utf-8-sig", errors="replace").splitlines():
            if not line.startswith(prefix):
                continue
            match = re.fullmatch(r"(\d{1,6})/(\d{1,6})\|([A-Za-z0-9+/=]+)", line[len(prefix):])
            if match is None:
                raise ValueError
            index, total = int(match[1]), int(match[2])
            if index != len(parts) + 1 or (part_count and total != part_count):
                raise ValueError
            part_count = total
            parts.append(match[3])
        if not parts or len(parts) != part_count:
            raise ValueError
        body = base64.b64decode("".join(parts), validate=True)
        payload = json.loads(body)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ToolError("Тонкий клиент 1С не вернул протокол контрольных соотношений.") from None
    finally:
        output.unlink(missing_ok=True)
    if isinstance(payload, dict) and payload.get("error") == "vat_control_unavailable":
        raise ToolError("1С не смогла выполнить контрольные соотношения. Подробности в журнале «LedgerAgent.КонтрольНДС».")
    protocol = decode_result(VatControlRatios, body)
    if protocol.report_id != report_id or len(protocol.issues) != min(limit, max(0, protocol.issue_count - offset)):
        raise ToolError("1С вернула неполный протокол или протокол другой декларации по НДС.")
    return protocol


def save_report_xml_package(directory: Path, report_id: UUID, files: list[ReportXmlFile], prefix: str) -> SavedReportXml:
    output = BytesIO()
    names = []
    seen = set()
    size = 0
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for file in files:
            normal_name = file.name.casefold()
            if normal_name in seen:
                raise ToolError("1С вернула два XML-файла декларации с одинаковым именем.")
            encoded = file.content.replace("\r", "").replace("\n", "")
            try:
                content = base64.b64decode(encoded, validate=True)
            except ValueError:
                raise ToolError("1С вернула нераспознанное содержимое файла декларации.") from None
            if not content.startswith(b"<?xml"):
                raise ToolError("1С вернула файл декларации без XML-заголовка.")
            size += len(content)
            if size > MAX_REPORT_XML:
                raise ToolError("XML-файлы декларации превышают 16 МБ.")
            seen.add(normal_name)
            names.append(file.name)
            archive.writestr(file.name, content)
    return SavedReportXml(files=names, **save_output_file(directory, f"{prefix}-{report_id}-", output.getvalue(), ".zip"))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
def check_month_close(organization_id: UUID, month: date, limit: int = 30, offset: int = 0) -> MonthCloseReadiness:
    """Review one month before closing it. Pass the first calendar day in month, e.g. 2026-12-01.

    Returns configuration checks, edit restrictions, the native reposting boundary where available,
    the last saved close result, and unposted documents in the scanned types. Use the document type and
    UUID with find_documents to review a document. Null flags mean unavailable. No overall close verdict
    is inferred from an empty page. Continue with next_offset on unchanged data.
    scan_limit_reached is true when additional documents remain beyond the paging limit. This tool is read-only.
    """
    if month.day != 1 or not 1 <= limit <= 100 or not 0 <= offset <= 10000:
        raise ToolError("Укажите первое число месяца, limit от 1 до 100 и offset от 0 до 10000.")
    params = dict(organization_id=str(organization_id), month=month.isoformat(), limit=limit, offset=offset)
    result = decode_result(MonthCloseReadiness, call_1c("month-close-readiness", params, max_bytes=MAX_ACCOUNTING_JSON))
    if (result.organization_id, result.month) != (organization_id, month):
        raise ToolError("1С вернула проверку для другой организации или месяца.")
    return result


def month_close_query(organization_id: UUID, month: date) -> dict[str, str]:
    if month.day != 1:
        raise ToolError("Укажите первое число месяца.")
    return {"organization_id": str(organization_id), "month": month.isoformat()}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
def get_month_close_plan(organization_id: UUID, month: date) -> MonthClosePlan:
    """Read the native 1C month-close stages, pending work and blockers for one organization.

    Pass the first calendar day in month. The revision is tied to the returned plan.
    Re-read the plan after an interrupted request to see the states saved by 1C.
    """
    params = month_close_query(organization_id, month)
    result = decode_result(MonthClosePlan, call_1c("month-close", params, max_bytes=MAX_ACCOUNTING_JSON))
    if (result.organization_id, result.month) != (organization_id, month):
        raise ToolError("1С вернула план для другой организации или месяца.")
    return result


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False))
def close_month(
    organization_id: UUID, month: date, expected_plan_revision: str, confirm: bool, operations: list[str] | None = None,
) -> MonthCloseRun:
    """Run native 1C month close for an explicitly confirmed organization, month and plan.

    Show get_month_close_plan to the accountant and obtain confirmation before calling this tool.
    Pass its exact plan_revision and confirm=true. Omit operations for the full close. To repeat selected
    stages after corrections, include their exact operation codes from the plan in the confirmation and in
    operations. 1C skips current operations and checks dependencies. The result lists attempted operations
    and the full updated plan. For a selected run, completed refers to the requested stages.
    If reposting is required, review its plan separately. After a timeout, read the close plan before retrying.
    """
    if operations is not None and (
        not 1 <= len(operations) <= 64 or len(set(operations)) != len(operations)
        or any(not operation.strip() or len(operation) > 160 for operation in operations)
    ):
        raise ToolError(API_ERRORS[400, "invalid_month_close_operations"])
    params = month_close_query(organization_id, month)
    if not confirm or len(expected_plan_revision) != 44:
        raise ToolError("Подтвердите запуск и передайте plan_revision из get_month_close_plan.")
    payload = {"expected_plan_revision": expected_plan_revision, "confirm": True}
    if operations is not None:
        payload["operations"] = operations
    result = decode_result(
        MonthCloseRun, call_1c("month-close", params, max_bytes=MAX_ACCOUNTING_JSON, payload=payload)
    )
    if (result.plan.organization_id, result.plan.month) != (organization_id, month):
        raise ToolError("1С вернула результат для другой организации или месяца.")
    return result


def reposting_query(organization_id: UUID, date_from: date, date_to: date) -> dict[str, str]:
    if not date.min < date_from <= date_to:
        raise ToolError(API_ERRORS[400, "invalid_repost_period"])
    return {"organization_id": str(organization_id), "date_from": date_from.isoformat(), "date_to": date_to.isoformat()}


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
def get_reposting_plan(organization_id: UUID, date_from: date, date_to: date) -> RepostingPlan:
    """Read the native reposting and settlement boundaries for one inclusive date range.

    If 1C needs an earlier date, the plan includes earlier_reposting_required. Show the planned
    range to the accountant before requesting confirmation. Null required_from means no work is due.
    """
    query = reposting_query(organization_id, date_from, date_to)
    result = decode_result(RepostingPlan, call_1c("repost-period", query))
    if (result.organization_id, result.date_from, result.date_to) != (organization_id, date_from, date_to):
        raise ToolError("1С вернула план для другой организации или периода.")
    return result


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False))
def repost_documents(
    organization_id: UUID, date_from: date, date_to: date, expected_plan_revision: str, confirm: bool,
) -> RepostingRun:
    """Run native group reposting for the inclusive range explicitly confirmed by the accountant.

    Use the current get_reposting_plan revision and confirm=true. 1C starts at its native boundary
    within the range and stops on a posting error. Existing close operations can become outdated.
    After a timeout, reread the reposting and month-close plans before any retry.
    """
    query = reposting_query(organization_id, date_from, date_to)
    if not confirm or len(expected_plan_revision) != 44:
        raise ToolError("Подтвердите перепроведение и передайте plan_revision из get_reposting_plan.")
    payload = {"expected_plan_revision": expected_plan_revision, "confirm": True}
    result = decode_result(RepostingRun, call_1c("repost-period", query, payload=payload))
    if (result.plan.organization_id, result.plan.date_from, result.plan.date_to) != (organization_id, date_from, date_to):
        raise ToolError("1С вернула результат для другой организации или периода.")
    return result


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
def get_fixed_asset_location(organization_id: UUID, asset_id: UUID, as_of: date) -> FixedAssetLocation:
    """Read the recorded department and materially responsible person for one fixed asset at the end of a date.

    Returns the 1C register record and the document that recorded it. Draft transfers do not change this result.
    """
    params = dict(organization_id=str(organization_id), asset_id=str(asset_id), as_of=as_of.isoformat())
    result = decode_result(FixedAssetLocation, call_1c("fixed-asset-location", params))
    if (result.organization_id, result.asset_id, result.as_of) != (organization_id, asset_id, as_of):
        raise ToolError("1С вернула местонахождение другого ОС, организации или на другую дату.")
    return result


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
def get_inventory_balance(organization_id: UUID, warehouse_id: UUID, item_id: UUID, as_of: date) -> InventoryBalance:
    """Read the end-of-day quantity on 41.01 for one item and warehouse, in its accounting unit.

    Requires quantitative warehouse analytics on 41.01 in 1C. Use find_references to resolve warehouses and items.
    """
    params = dict(organization_id=str(organization_id), warehouse_id=str(warehouse_id),
                  item_id=str(item_id), as_of=as_of.isoformat())
    result = decode_result(InventoryBalance, call_1c("inventory-balance", params))
    if (result.organization_id, result.warehouse_id, result.item_id, result.as_of) != (
        organization_id, warehouse_id, item_id, as_of
    ):
        raise ToolError("1С вернула остаток по другому товару, складу, организации или дате.")
    return result


def open_settlements(organization_id: UUID, as_of: date, direction: SettlementDirection,
                     counterparty_id: UUID | None, include_reductions: bool = False) -> Settlements:
    params = dict(organization_id=str(organization_id), as_of=as_of.isoformat(), direction=direction)
    if counterparty_id is not None:
        params["counterparty_id"] = str(counterparty_id)
    if include_reductions:
        params["include_reductions"] = "true"
    result = decode_result(Settlements, call_1c("open-settlements", params, max_bytes=MAX_ACCOUNTING_JSON))
    if (result.organization_id, result.as_of, result.direction, result.counterparty_id) != (
        organization_id, as_of, direction, counterparty_id
    ):
        raise ToolError("1С вернула взаиморасчёты за другой период или по другой организации.")
    return result


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_overdue_settlements(
    organization_id: UUID, as_of: date, direction: SettlementDirection = "receivable",
    counterparty_id: UUID | None = None, limit: int = 20, offset: int = 0,
) -> OverdueReport:
    """Outstanding domestic customer or supplier settlements as of the end of the selected day.

    Uses 62.01/62.02 or 60.01/60.02. Debt is ordered by overdue status and amount. Each row has contract,
    document, payment due source and linked postings reducing that document's balance. Advances and debts
    without known due dates are distinct totals. Totals cover all returned-scope balances, not just this page.
    """
    if not 1 <= limit <= 50 or not 0 <= offset <= 500:
        raise ToolError("Используйте limit от 1 до 50 и offset от 0 до 500.")
    report = open_settlements(organization_id, as_of, direction, counterparty_id, include_reductions=True)
    overdue = [row for row in report.debts if row.days_overdue is not None and row.days_overdue > 0]
    debts = sorted(report.debts, key=lambda row: ((row.days_overdue or 0) <= 0, -row.amount))
    return OverdueReport(
        organization_id=organization_id, as_of=as_of, direction=direction, counterparty_id=counterparty_id,
        overdue_total=sum((row.amount for row in overdue), Decimal(0)), overdue_count=len(overdue),
        not_due_total=sum((row.amount for row in report.debts if row.days_overdue == 0), Decimal(0)),
        unknown_due_total=sum((row.amount for row in report.debts if row.days_overdue is None), Decimal(0)),
        advances_total=sum((row.amount for row in report.advances), Decimal(0)),
        debts=debts[offset:offset + limit], advances=report.advances[offset:offset + limit],
        next_offset=offset + limit if offset + limit < max(len(debts), len(report.advances)) else None,
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def list_document_types(document_type: str | None = None, include_schema: bool | None = None) -> DocumentTypes:
    """List supported document types and allowed actions. Pass document_type to get its editable fields, creation modes and examples."""
    include_schema = (document_type is not None) if include_schema is None else include_schema
    if document_type == "РегламентированныйОтчет" and include_schema:
        return DocumentTypes(document_types=[], workflows=regulated_workflows())
    params = {} if document_type is None else {"document_type": document_type}
    if not include_schema:
        params["include_schema"] = "false"
    result = decode_result(DocumentTypes, call_1c("document-types", params, max_bytes=MAX_CATALOG_JSON))
    if document_type is not None and include_schema:
        for item in result.document_types:
            if item.document_type != document_type:
                raise ToolError("1С вернула схему другого типа документа.")
            item.workflows = document_workflows(document_type, item.can_create, item.can_update,
                                                item.can_fill_from_accounting, item.base_document_types)
    return result


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def find_references(
    catalog_type: str, query: str | None = None, code: str | None = None,
    reference_id: UUID | None = None, limit: int = 20, offset: int = 0,
    include_details: bool = False, include_marked: bool = False,
    owner_type: Literal["Организации", "Контрагенты"] | None = None, owner_id: UUID | None = None,
    inn: str | None = None, kpp: str | None = None,
) -> ReferencePage:
    """Find visible 1C references by name, code, ID or supported filters. Omit the Справочник. prefix. For bank accounts and payroll projects pass owner_type and owner_id. Read a single ID with include_details for editable values and revision."""
    if not 1 <= limit <= 100 or not 0 <= offset <= 10000:
        raise ToolError("Use limit 1–100 and offset 0–10000")
    if query is not None and (not query.strip() or len(query) > 120):
        raise ToolError("Name query must contain 1–120 characters")
    if code is not None and (not code.strip() or len(code) > 32):
        raise ToolError("Code must contain 1–32 characters")
    if (include_details or include_marked) and (reference_id is None or offset or
                                                 any(value is not None for value in (query, code, owner_id, inn, kpp))):
        raise ToolError("To read catalog details or marked entries, pass only the exact reference_id")
    if (owner_id is None) != (owner_type is None) or (catalog_type in {"БанковскиеСчета", "ЗарплатныеПроекты"} and owner_id is None):
        raise ToolError("Передайте тип и UUID владельца.")
    if owner_id is not None and not (catalog_type == "БанковскиеСчета" or
                                    (catalog_type == "ДоговорыКонтрагентов" and owner_type == "Контрагенты") or
                                    (catalog_type in {"ПодразделенияОрганизаций", "ЗарплатныеПроекты"}
                                     and owner_type == "Организации")):
        raise ToolError("Этот справочник не поддерживает указанный отбор по владельцу.")
    if (inn is not None or kpp is not None) and catalog_type not in ("Организации", "Контрагенты"):
        raise ToolError("Отбор по ИНН и КПП доступен для организаций и контрагентов.")
    if (inn is not None and not re.fullmatch(r"[0-9]{10}|[0-9]{12}", inn)) or (
        kpp is not None and not re.fullmatch(r"[0-9]{4}[0-9A-Z]{2}[0-9]{3}", kpp)
    ):
        raise ToolError("Передайте ИНН из 10 или 12 цифр и КПП из 9 знаков в верхнем регистре.")
    params = dict(catalog_type=catalog_type, query=query, code=code, reference_id=reference_id, limit=limit,
                  offset=offset, owner_type=owner_type, owner_id=owner_id, inn=inn, kpp=kpp)
    if include_details:
        params["include_details"] = "true"
    if include_marked:
        params["include_marked"] = "true"
    body = call_1c("references", {key: str(value) for key, value in params.items() if value is not None})
    page = decode_result(ReferencePage, body)
    if page.catalog_type != catalog_type or (reference_id is not None and any(item.id != reference_id for item in page.items)):
        raise ToolError("1C returned an entry outside the requested catalog or ID")
    if owner_id is not None:
        owner = {"type": f"Справочник.{owner_type}", "id": str(owner_id)}
        owner_field = "Организация" if catalog_type == "ЗарплатныеПроекты" else "Владелец"
        if any((item.fields or {}).get(owner_field) != owner for item in page.items):
            raise ToolError("1С вернула запись с другим владельцем.")
    return page


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def list_catalog_types(catalog_type: str | None = None) -> CatalogTypes:
    """List supported catalog types for managing entries, their field schemas and the current account's rights."""
    params = {} if catalog_type is None else {"catalog_type": catalog_type}
    return decode_result(CatalogTypes, call_1c("catalog-types", params))


def write_reference(path, catalog_type, reference_id, payload):
    result = decode_result(ReferenceWrite, call_1c(path, {"catalog_type": catalog_type}, payload=payload))
    if result.catalog_type != catalog_type or result.id != reference_id:
        raise ToolError("1C returned an entry outside the requested catalog or ID")
    return result


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
def create_reference(catalog_type: str, reference_id: UUID, fields: dict[str, JsonValue]) -> ReferenceWrite:
    """Create one entry, for example a product in Номенклатура or a counterparty in Контрагенты.

    Get the supported fields from list_catalog_types and pick linked entries with find_references.
    Pick a fresh UUID for the new entry. Reuse it after an uncertain result to prevent duplicate creation.
    """
    if not fields:
        raise ToolError("Pass at least one field from list_catalog_types")
    return write_reference("references", catalog_type, reference_id, {"reference_id": str(reference_id), "fields": fields})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True))
def update_reference(
    catalog_type: str, reference_id: UUID, expected_revision: str, fields: dict[str, JsonValue],
) -> ReferenceWrite:
    """Update writable fields on one entry. Read fields and revision with find_references and include_details=true first."""
    if not fields or not expected_revision.strip() or len(expected_revision) > 256:
        raise ToolError("Pass changed fields and the current revision from find_references")
    return write_reference(f"references/{reference_id}/update", catalog_type, reference_id,
                           {"expected_revision": expected_revision, "fields": fields})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True))
def change_reference_state(
    catalog_type: str, reference_id: UUID, expected_revision: str,
    action: Literal["mark_for_deletion", "restore"],
) -> ReferenceWrite:
    """Mark one entry for deletion or restore it in 1C. Use include_marked=true to find it by UUID before restore."""
    if not expected_revision.strip() or len(expected_revision) > 256:
        raise ToolError("Pass the current revision from find_references")
    return write_reference(f"references/{reference_id}/state", catalog_type, reference_id,
                           {"expected_revision": expected_revision, "action": action})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def find_documents(
    document_type: str, organization_id: UUID, document_id: UUID | None = None,
    number: str | None = None, date_from: date | None = None, date_to: date | None = None,
    posted: bool | None = None, limit: int = 20, offset: int = 0, include_details: bool = False,
    include_marked: bool = False,
    supplier_id: UUID | None = None, incoming_number: str | None = None, incoming_date: date | None = None,
    validate: bool = False,
) -> DocumentPage:
    """Find accessible documents of a selected type. To read fields, rows and revision, pass one document_id and include_details=true. Use validate=true with a saved ЕФС-1 subsection 1.1 or 1.2 to check its contents. Use all three supplier receipt filters together."""
    if not 1 <= limit <= 100 or not 0 <= offset <= 10000:
        raise ToolError("Use limit 1–100 and offset 0–10000")
    if number is not None and (not number.strip() or len(number) > 32):
        raise ToolError("Use an exact nonempty document number of up to 32 characters")
    if date_from is not None and date_to is not None and date_from > date_to:
        raise ToolError("date_from must not be later than date_to")
    if validate and (document_id is None or document_type not in (EFS1_EMPLOYMENT, EFS1_SERVICE)):
        raise ToolError("Для проверки заполнения укажите тип подраздела 1.1 или 1.2 ЕФС-1 и UUID одного документа.")
    if (include_details or include_marked) and document_id is None:
        raise ToolError("Pass document_id to read details or a document marked for deletion")
    if any(value is not None for value in (supplier_id, incoming_number, incoming_date)) and (
        document_type != PRIMARY_RECEIPT or supplier_id is None or incoming_date is None
        or incoming_number is None or not incoming_number.strip() or len(incoming_number) > 32
    ):
        raise ToolError("Pass all three supplier receipt filters together")
    params = dict(document_type=document_type, organization_id=organization_id, document_id=document_id,
                  number=number, date_from=date_from, date_to=date_to, limit=limit, offset=offset,
                  supplier_id=supplier_id, incoming_number=incoming_number, incoming_date=incoming_date)
    if posted is not None:
        params["posted"] = "true" if posted else "false"
    if include_details:
        params["include_details"] = "true"
    if include_marked:
        params["include_marked"] = "true"
    if validate:
        params["validate"] = "true"
    max_bytes = MAX_CATALOG_JSON if document_type == STOCKTAKE and include_details else MAX_JSON
    body = call_1c("documents", {key: str(value) for key, value in params.items() if value is not None}, max_bytes=max_bytes)
    page = decode_result(DocumentPage, body)
    for document in page.documents:
        verify_scope(document, document_type, organization_id, document_id)
        if validate and (document.validation is None or document.validation.issue_count < len(document.validation.issues)):
            raise ToolError("1С не вернула корректный протокол проверки заполнения.")
    return page


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def list_print_forms(document_type: str, organization_id: UUID, document_id: UUID) -> DocumentPrintForms:
    """List selectable print forms for one saved document. can_request checks prerequisite links and access.

    Some forms also depend on the operation, tax settings or tabular data; 1C validates these when printing.
    Use the selected id as form in get_print_form. A blocked form includes a reason and a message.
    """
    params = dict(document_type=document_type, organization_id=str(organization_id))
    result = decode_result(DocumentPrintForms, call_1c(f"documents/{document_id}/print", params))
    verify_scope(result, document_type, organization_id, document_id)
    return result


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
def get_print_form(
    document_type: str, organization_id: UUID, document_id: UUID, form: str,
    template_id: UUID | None = None, label_size: Literal["58x30", "58x40", "58x60"] | None = None,
) -> SavedPdf:
    """Save a selected 1C print form as a local PDF. Get the form ID, additional parameters and prerequisites from list_print_forms."""
    directory = print_directory()
    content = fetch_print_pdf(document_type, organization_id, document_id,
                             PrintSelection(form=form, template_id=template_id, label_size=label_size))
    return SavedPdf(document_type=document_type, document_id=document_id, form=form,
                    **save_pdf(directory, f"document-{document_id}-", content))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
def get_print_pack(
    document_type: str, organization_id: UUID, document_id: UUID, forms: list[str | PrintSelection],
) -> SavedPrintPack:
    """Save selected native print forms for one document in a single PDF, in the requested order.

    Choose 2 to 10 form IDs from list_print_forms. Use an object with form and options where required.
    Repeat the same selection for an extra copy.
    No PDF is saved if any of the forms fails in 1C.
    """
    if not 2 <= len(forms) <= 10:
        raise ToolError("Для комплекта выберите от 2 до 10 форм с учётом копий.")
    directory = print_directory()
    writer = PdfWriter()
    source_bytes = 0
    sources: dict[PrintSelection, PdfReader] = {}
    selections = [PrintSelection(form=form) if isinstance(form, str) else form for form in forms]
    for selection in selections:
        if selection not in sources:
            content = fetch_print_pdf(document_type, organization_id, document_id, selection)
            source_bytes += len(content)
            if source_bytes > MAX_PDF:
                raise ToolError(API_ERRORS[422, "print_too_large"])
            try:
                sources[selection] = PdfReader(BytesIO(content))
            except PyPdfError:
                raise ToolError(f"1С вернула повреждённый PDF для формы {selection.form}.") from None
        try:
            writer.append(sources[selection], import_outline=False)
        except PyPdfError:
            raise ToolError(f"Не удалось добавить форму {selection.form} в комплект.") from None
    output = BytesIO()
    writer.write(output)
    content = output.getvalue()
    if len(content) > MAX_PDF:
        raise ToolError(API_ERRORS[422, "print_too_large"])
    return SavedPrintPack(document_type=document_type, document_id=document_id, form="print_pack",
                          forms=[selection.form for selection in selections],
                          **save_pdf(directory, f"print-pack-{document_id}-", content))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
def print_document_register(
    document_type: str, organization_id: UUID, date_from: date, date_to: date,
) -> SavedDocumentRegister:
    """Save a PDF register for one document type and organization, with both dates included.

    The register includes each document's date, number, amount, currency and posting status.
    Marked-for-deletion documents are omitted. Use a range up to 366 days and 500 documents.
    """
    if not 0 <= (date_to - date_from).days <= 365:
        raise ToolError(API_ERRORS[400, "invalid_document_register_period"])
    directory = print_directory()
    params = dict(document_type=document_type, organization_id=str(organization_id),
                  date_from=date_from.isoformat(), date_to=date_to.isoformat())
    content = fetch_pdf("document-register", params)
    return SavedDocumentRegister(document_type=document_type, organization_id=organization_id,
                                 date_from=date_from, date_to=date_to,
                                 **save_pdf(directory, "document-register-", content))


def print_directory():
    directory = Path(os.environ.get("LEDGER_OUTPUT_DIR", ""))
    if not directory.is_absolute() or not directory.is_dir():
        raise ToolError("Configure an existing absolute output directory")
    return directory


def fetch_print_pdf(document_type, organization_id, document_id, selection):
    params = dict(document_type=document_type, organization_id=str(organization_id),
                  **selection.model_dump(mode="json", exclude_none=True))
    path = f"documents/{document_id}/print"
    if selection.form == "contract_text":
        html = call_1c(path, params, "text/html", MAX_PDF)
        return validate_pdf(render_contract_pdf(html))
    return fetch_pdf(path, params)


def fetch_pdf(path, params):
    return validate_pdf(call_1c(path, params, "application/pdf", MAX_PDF))


def validate_pdf(content):
    if not content.startswith(b"%PDF-") or b"%%EOF" not in content[-1024:]:
        raise ToolError("Incomplete PDF returned by 1C")
    return content


def render_contract_pdf(html):
    browser = os.environ.get("LEDGER_CHROMIUM_PATH")
    if browser is None:
        browser = shutil.which("chromium") or shutil.which("google-chrome") or shutil.which("msedge")
        if browser is None and os.name == "nt":
            base = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
            browser = str(base / "Microsoft/Edge/Application/msedge.exe")
    if not browser or not Path(browser).is_file():
        raise ToolError("Для печати договора укажите путь к Chromium, Chrome или Edge в LEDGER_CHROMIUM_PATH.")

    try:
        html = html.decode("utf-8-sig")
    except UnicodeError:
        raise ToolError("1С вернула текст договора в неподдерживаемой кодировке.") from None
    html = re.sub(r"<(?:meta|base)\b[^>]*>", "", html, flags=re.IGNORECASE)
    preamble = (
        '<!doctype html><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        'img-src data:; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">'
    )
    with tempfile.TemporaryDirectory(prefix="contract-render-", dir=print_directory()) as temp:
        directory = Path(temp)
        source = directory / "contract.html"
        target = directory / "contract.pdf"
        source.write_text(preamble + html, encoding="utf-8")
        command = [
            browser, "--headless", "--no-first-run", "--disable-extensions", "--disable-background-networking",
            "--host-resolver-rules=MAP * ~NOTFOUND", "--no-pdf-header-footer",
            f"--user-data-dir={directory / 'profile'}", f"--print-to-pdf={target}", source.as_uri(),
        ]
        try:
            subprocess.run(command, check=True, timeout=30, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except (OSError, subprocess.SubprocessError):
            raise ToolError("Браузер не смог сохранить текст договора в PDF.") from None
        if not target.is_file():
            raise ToolError("Браузер не вернул PDF договора.")
        if target.stat().st_size > MAX_PDF:
            raise ToolError(API_ERRORS[422, "print_too_large"])
        return target.read_bytes()


def save_pdf(directory, prefix, content):
    return save_output_file(directory, prefix, content, ".pdf")


def save_output_file(directory, prefix, content, extension):
    target = tempfile.NamedTemporaryFile(dir=directory, prefix=prefix, suffix=".part", delete=False)
    partial = Path(target.name)
    final = partial.with_suffix(extension)
    try:
        with target:
            target.write(content)
        partial.rename(final)
    finally:
        partial.unlink(missing_ok=True)
    return dict(path=str(final), bytes=len(content), sha256=hashlib.sha256(content).hexdigest())


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
def create_document(
    document_type: str, organization_id: UUID, document_id: UUID,
    fields: dict[str, JsonValue] | None = None, table_parts: dict[str, list[dict[str, JsonValue]]] | None = None,
    base_document: BaseDocument | None = None, fill_from_accounting: bool = False,
    adjustment_mode: Literal["agreed_change", "error_correction"] | None = None,
    debt_offset: DebtOffset | None = None,
    vat_return_correction_number: Annotated[int | None, Field(
        ge=0, le=999, description="For РегламентированныйОтчет only. Omit or pass 0 for the primary VAT return.",
    )] = None,
    regulated_report: Literal[
        "vat_return", "profit_tax_return", "income_tax_6ndfl", "insurance_contributions_rsv", "efs1_accidents",
    ] | None = None,
) -> WriteResult:
    """Save a draft from explicit fields, accounting data or a source document. Read the selected type's fields and workflows via list_document_types. Use the same document_id to retry."""
    params = dict(document_type=document_type, organization_id=str(organization_id))
    if regulated_report is not None and (
        document_type != "РегламентированныйОтчет"
        or (regulated_report != "vat_return" and vat_return_correction_number is not None)
    ):
        raise ToolError(API_ERRORS[400, "invalid_regulated_report"])
    if document_type in STOCKTAKE_ADJUSTMENTS and (base_document is None or base_document.document_type != STOCKTAKE):
        raise ToolError(API_ERRORS[400, "stocktake_basis_required"])
    if adjustment_mode is not None and (
        document_type not in {"КорректировкаРеализации", "КорректировкаПоступления"}
        or base_document is None or fill_from_accounting
    ):
        raise ToolError(API_ERRORS[400, "invalid_adjustment_mode"])
    if vat_return_correction_number is not None and document_type != "РегламентированныйОтчет":
        raise ToolError("Параметр vat_return_correction_number доступен для декларации по НДС.")
    if debt_offset is not None:
        if (document_type != "КорректировкаДолга" or base_document is not None or fields is not None
                or table_parts is not None or fill_from_accounting or adjustment_mode is not None):
            raise ToolError(API_ERRORS[400, "invalid_debt_offset"])
        offset = debt_offset.model_dump(mode="json")
        offset["amount"] = float(debt_offset.amount)
        offset["debit"]["expected_balance"] = float(debt_offset.debit.expected_balance)
        offset["credit"]["expected_balance"] = float(debt_offset.credit.expected_balance)
        payload = dict(document_id=str(document_id), debt_offset=offset)
    elif document_type == "РегламентированныйОтчет":
        if not fill_from_accounting or fields is None or table_parts is not None or base_document is not None:
            code = REGULATED_RETURN_PERIOD_ERRORS.get(regulated_report, "invalid_vat_return_draft")
            raise ToolError(API_ERRORS[400, code])
        payload = dict(document_id=str(document_id), fields=fields, fill_from_accounting=True)
        if regulated_report in REGULATED_RETURN_PERIOD_ERRORS:
            payload["regulated_report"] = regulated_report
        if vat_return_correction_number is not None:
            payload["vat_return_correction_number"] = vat_return_correction_number
    elif document_type in REQUIRED_ACCOUNTING_FILL:
        if not fill_from_accounting or fields is None or table_parts or base_document is not None:
            raise ToolError(API_ERRORS[400, REQUIRED_ACCOUNTING_FILL[document_type]])
        payload = dict(document_id=str(document_id), fields=fields, fill_from_accounting=True)
    elif fill_from_accounting:
        if (document_type not in {"АктСверкиВзаиморасчетов", "НачислениеЗарплаты", "Увольнение", "ПлатежноеПоручение"}
                or fields is None or table_parts or base_document is not None):
            code = {
                "НачислениеЗарплаты": "invalid_payroll_fill",
                "Увольнение": "dismissal_payroll_mode_required",
                "ПлатежноеПоручение": "invalid_enp_payment",
            }.get(document_type, "invalid_reconciliation_fill")
            raise ToolError(API_ERRORS[400, code])
        payload = dict(document_id=str(document_id), fields=fields, fill_from_accounting=True)
    elif base_document is None:
        if fields is None or table_parts is None:
            raise ToolError("Pass fields and table_parts or supply base_document")
        payload = dict(document_id=str(document_id), fields=fields, table_parts=table_parts)
    else:
        if fields or table_parts:
            raise ToolError("Pass base_document by itself, then edit the created draft with update_document")
        payload = dict(document_id=str(document_id), base_document=base_document.model_dump(mode="json"))
        if adjustment_mode is not None:
            payload["adjustment_mode"] = adjustment_mode
    result = decode_result(WriteResult, call_1c("documents", params, payload=payload))
    verify_scope(result, document_type, organization_id, document_id)
    if regulated_report in REGULATED_RETURN_PERIOD_ERRORS and result.regulated_report != regulated_report:
        raise ToolError("1С вернула другой вид регламентированного отчёта.")
    if vat_return_correction_number not in (None, 0) and result.correction_number != vat_return_correction_number:
        raise ToolError("1С вернула декларацию с другим номером корректировки.")
    return result


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True))
def update_document(
    document_type: str, organization_id: UUID, document_id: UUID,
    fields: dict[str, JsonValue] | None = None, expected_fields: dict[str, JsonValue] | None = None,
    table_parts: dict[str, list[dict[str, JsonValue]]] | None = None,
    expected_revision: str | None = None,
) -> WriteResult:
    """Edit a document using its schema and current revision from find_documents. Pass changed fields and/or add, update or remove operations on table rows."""
    params = dict(document_type=document_type, organization_id=str(organization_id))
    if not fields and not table_parts:
        raise ToolError("Include at least one field or tabular part to update")
    if expected_revision is None:
        if table_parts or set(fields or {}) != {"comment"} or set(expected_fields or {}) != {"comment"}:
            raise ToolError("Read the current document with include_details, then pass its expected_revision")
    elif not expected_revision.strip() or len(expected_revision) > 256 or expected_fields is not None:
        raise ToolError("Pass the revision from find_documents without expected_fields")
    payload = {}
    if fields:
        payload["fields"] = fields
    if table_parts:
        payload["table_parts"] = table_parts
    if expected_revision is None:
        payload["expected_fields"] = expected_fields
    else:
        payload["expected_revision"] = expected_revision
    body = call_1c(f"documents/{document_id}/update", params, payload=payload)
    result = decode_result(WriteResult, body)
    target_organization = (fields or {}).get("Организация")
    if isinstance(target_organization, dict) and isinstance(target_organization.get("id"), str):
        organization_id = UUID(target_organization["id"])
    verify_scope(result, document_type, organization_id, document_id)
    return result


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True))
def change_document_state(
    document_type: str, organization_id: UUID, document_id: UUID, expected_revision: str,
    action: Literal["post", "unpost", "mark_for_deletion", "restore"],
    expected_offset_balances: OffsetBalances | None = None,
) -> WriteResult:
    """Apply an explicit state action allowed by list_document_types. Pass the revision from find_documents. For restore, read the marked document with include_marked=true."""
    if not expected_revision.strip() or len(expected_revision) > 256:
        raise ToolError("Pass the revision from find_documents")
    params = dict(document_type=document_type, organization_id=str(organization_id))
    payload = dict(action=action, expected_revision=expected_revision)
    if expected_offset_balances is not None:
        if document_type != "КорректировкаДолга" or action != "post":
            raise ToolError(API_ERRORS[400, "invalid_debt_offset"])
        payload["expected_offset_balances"] = {
            "debit": float(expected_offset_balances.debit), "credit": float(expected_offset_balances.credit),
        }
    body = call_1c(f"documents/{document_id}/state", params, payload=payload)
    result = decode_result(WriteResult, body)
    verify_scope(result, document_type, organization_id, document_id)
    return result


BANK_DOCUMENTS = {"incoming": "ПоступлениеНаРасчетныйСчет", "outgoing": "СписаниеСРасчетногоСчета"}
SETTLEMENT_DIRECTIONS = {"incoming": "receivable", "outgoing": "payable"}
MARKER_PREFIX = "LedgerBank1:"


def bank_reference(kind: str, identifier: UUID) -> dict[str, str]:
    return {"type": f"Справочник.{kind}", "id": str(identifier)}


def bank_enum(kind: str, value: str) -> dict[str, str]:
    return {"type": f"Перечисление.{kind}", "value": value}


def read_bank_file(filename: str, organization_id: UUID, bank_account_id: UUID) -> tuple[Statement, dict]:
    try:
        statement = parse_statement(local_file(filename))
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    accounts = find_references("БанковскиеСчета", reference_id=bank_account_id, owner_type="Организации",
                               owner_id=organization_id).items
    if len(accounts) != 1:
        raise ToolError("Банковский счёт не найден у выбранной организации.")
    fields = accounts[0].fields or {}
    currency = fields.get("ВалютаДенежныхСредств")
    if fields.get("НомерСчета") != statement.account or not isinstance(currency, dict):
        raise ToolError("Расчётный счёт выписки не совпадает с выбранным счётом 1С.")
    closed = fields.get("ДатаЗакрытия")
    if isinstance(closed, str) and closed[:10] > "0001-01-01" and closed[:10] <= statement.end.isoformat():
        raise ToolError("Выписка включает период после закрытия счёта в 1С.")
    if not find_references("Валюты", code="643", reference_id=UUID(currency["id"])).items:
        raise ToolError("Этот импорт поддерживает рублёвый расчётный счёт.")
    return statement, currency


def bank_party(row: BankRow) -> Reference | None:
    if not re.fullmatch(r"[0-9]{10}|[0-9]{12}", row.inn):
        return None
    if row.kpp not in ("", "0") and not re.fullmatch(r"[0-9]{4}[0-9A-Z]{2}[0-9]{3}", row.kpp):
        return None
    candidates = find_references("Контрагенты", inn=row.inn, kpp=row.kpp if row.kpp not in ("", "0") else None, limit=2)
    return candidates.items[0] if len(candidates.items) == 1 and candidates.next_offset is None else None


def bank_document(organization_id: UUID, row: BankRow, document_id: UUID) -> Document | None:
    page = find_documents(BANK_DOCUMENTS[row.direction], organization_id, document_id=document_id,
                          include_details=True, include_marked=True)
    if len(page.documents) > 1:
        raise ToolError("1С вернула несколько документов для одной строки выписки.")
    return next(iter(page.documents), None)


def existing_bank_payment(organization_id: UUID, bank_account_id: UUID, row: BankRow, party: Reference | None):
    row_id = row.document_id(organization_id, bank_account_id)
    record = bank_document(organization_id, row, row_id)
    if record is not None:
        fields = record.fields or {}
        actual = (fields.get("СчетОрганизации"), fields.get("НомерВходящегоДокумента"),
                  str(fields.get("ДатаВходящегоДокумента", ""))[:10], str(record.date)[:10],
                  fields.get("НазначениеПлатежа") or "", record.amount)
        expected = (bank_reference("БанковскиеСчета", bank_account_id), normalize_number(row.number),
                    row.document_date.isoformat(), row.booking_date.isoformat(), row.purpose, row.amount)
        if record.marked_for_deletion or actual != expected or not record.comment.startswith(MARKER_PREFIX + row.fingerprint + ":"):
            return "conflict", record
        return "duplicate" if record.posted else "draft_exists", record
    candidates = {}
    kind = BANK_DOCUMENTS[row.direction]
    for number in dict.fromkeys((row.number, normalize_number(row.number))):
        params = dict(document_type=kind, organization_id=str(organization_id), bank_account_id=str(bank_account_id),
                      bank_number=number, bank_document_date=row.document_date.isoformat(), limit=8)
        page = decode_result(DocumentPage, call_1c("documents", params))
        if page.next_offset is not None:
            return "conflict", None
        for document in page.documents:
            verify_scope(document, kind, organization_id, None)
            candidates[document.id] = document
    if not candidates:
        return "new", None
    if len(candidates) != 1:
        return "conflict", None
    record = bank_document(organization_id, row, next(iter(candidates)))
    if record is None:
        return "conflict", None
    if (party is not None and record.amount == row.amount and not record.marked_for_deletion
            and (record.fields or {}).get("Контрагент") == bank_reference("Контрагенты", party.id)):
        return "existing", record
    return "conflict", record


def proposed_allocations(row: BankRow, settlement: Settlements) -> list[dict]:
    expected_type = "Документ." + ("РеализацияТоваровУслуг" if row.direction == "incoming" else "ПоступлениеТоваровУслуг")
    debts = [debt for debt in settlement.debts if debt.number and debt.document and debt.contract
             and debt.document["type"] == expected_type]
    exact = [debt for debt in debts if re.search(r"(?<![\w-])" + re.escape(debt.number) + r"(?![\w-])", row.purpose, re.I)]
    return [dict(document_id=debt.document["id"], contract_id=debt.contract["id"], number=debt.number,
                 balance=str(debt.amount), exact_number=debt in exact)
            for debt in (exact or debts)[:8]]


def statement_scope(statement: Statement, organization_id: UUID, bank_account_id: UUID) -> dict:
    return dict(organization_id=str(organization_id), bank_account_id=str(bank_account_id),
                sha256=statement.sha256, date_from=statement.start.isoformat(), date_to=statement.end.isoformat(),
                rows_total=len(statement.rows), opening=str(statement.opening), closing=str(statement.closing),
                incoming=str(statement.incoming), outgoing=str(statement.outgoing), verified_totals=statement.verified_totals)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True))
def preview_bank_statement(
    organization_id: UUID, bank_account_id: UUID, filename: str, limit: int = 20, offset: int = 0,
) -> BankPreview:
    """Preview a TXT 1C Client Bank statement from the configured local input directory. No documents are saved.

    Check file totals, existing documents and selected account. Read all pages with next_offset. Ordinary payment orders
    show possible settlements for the counterparty selected by INN/KPP. Confirm split amounts and VAT before import.
    """
    if not 1 <= limit <= 25 or not 0 <= offset <= MAX_ROWS:
        raise ToolError(f"Используйте limit от 1 до 25 и offset от 0 до {MAX_ROWS}.")
    statement, _ = read_bank_file(filename, organization_id, bank_account_id)
    counts = Counter(row.document_id(organization_id, bank_account_id) for row in statement.rows)
    results = []
    parties = {}
    balances = {}
    for row in statement.rows[offset:offset + limit]:
        row_id = row.document_id(organization_id, bank_account_id)
        item = dict(row_id=str(row_id), direction=row.direction, date=row.booking_date.isoformat(),
                    number=row.number, amount=str(row.amount), purpose=row.purpose, inn=row.inn, kpp=row.kpp)
        results.append(item)
        if counts[row_id] > 1 or row.document_kind.casefold() != "платежное поручение":
            item["status"] = "file_conflict" if counts[row_id] > 1 else "unsupported"
            continue
        if (row.inn, row.kpp) not in parties:
            parties[row.inn, row.kpp] = bank_party(row)
        party = parties[row.inn, row.kpp]
        status, existing = existing_bank_payment(organization_id, bank_account_id, row, party)
        item.update(status=status, document_id=str(existing.id) if existing else None,
                    counterparty_id=str(party.id) if party else None)
        if status != "new":
            continue
        if party is None:
            item["status"] = "counterparty_review"
            continue
        key = (row.booking_date, SETTLEMENT_DIRECTIONS[row.direction], party.id)
        if key not in balances:
            balances[key] = open_settlements(organization_id, *key)
        candidates = proposed_allocations(row, balances[key])
        item.update(status="match" if len([candidate for candidate in candidates if candidate["exact_number"]]) == 1
                    and Decimal(candidates[0]["balance"]) >= row.amount else "allocation_review",
                    candidates=candidates)
    return BankPreview(**statement_scope(statement, organization_id, bank_account_id), rows=results,
                       next_offset=offset + limit if offset + limit < len(statement.rows) else None)


def bank_decision_marker(row: BankRow, decision: BankDecision) -> str:
    data = decision.model_dump(mode="json")
    for allocation in data["allocations"]:
        for field in ("amount", "vat_amount"):
            allocation[field] = format(Decimal(allocation[field]), ".2f")
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return MARKER_PREFIX + row.fingerprint + ":" + digest


def chart_reference(account: JsonDetails) -> dict:
    return {"type": account["type"], "id": account["id"]}


def payment_fields(organization_id: UUID, bank_account_id: UUID, currency: dict,
                   row: BankRow, decision: BankDecision) -> tuple[dict, list[dict]]:
    if sum(allocation.amount for allocation in decision.allocations) != row.amount:
        raise ToolError("Сумма распределения должна совпадать с суммой строки выписки.")
    incoming = row.direction == "incoming"
    balances = open_settlements(organization_id, row.booking_date, SETTLEMENT_DIRECTIONS[row.direction],
                               decision.counterparty_id)
    settlement_account = chart_reference(balances.settlement_account)
    advance_account = chart_reference(balances.advance_account)
    bank_accounting = chart_reference(balances.bank_accounting)
    party = bank_reference("Контрагенты", decision.counterparty_id)
    available = {(row.contract["id"], row.document["id"]): row for row in balances.debts if row.contract and row.document}
    expected_type = "Документ." + ("РеализацияТоваровУслуг" if incoming else "ПоступлениеТоваровУслуг")
    rows = []
    checked_contracts = set()
    used = Counter()
    for allocation in decision.allocations:
        contract = bank_reference("ДоговорыКонтрагентов", allocation.contract_id)
        if allocation.contract_id not in checked_contracts:
            agreements = find_references("ДоговорыКонтрагентов", reference_id=allocation.contract_id, include_details=True).items
            details = agreements[0].fields if len(agreements) == 1 else None
            required_kind = bank_enum("ВидыДоговоровКонтрагентов", "СПокупателем" if incoming else "СПоставщиком")
            if (not details or details.get("Владелец") != party or details.get("Организация") != bank_reference("Организации", organization_id)
                    or details.get("ВидДоговора") != required_kind or details.get("ВалютаВзаиморасчетов") != currency
                    or details.get("ДоговорЗакрыт")):
                raise ToolError("Договор не относится к этой организации, контрагенту или направлению платежа либо закрыт.")
            checked_contracts.add(allocation.contract_id)
        zero_vat = allocation.vat_rate in ("БезНДС", "НДС0")
        if allocation.vat_amount > allocation.amount or zero_vat != (allocation.vat_amount == 0):
            raise ToolError("Сумма НДС должна соответствовать выбранной ставке и сумме распределения.")
        if re.search(r"\bбез\s+ндс\b", row.purpose, re.I) and not zero_vat:
            raise ToolError("В назначении указано «без НДС». Проверьте ставку в распределении.")
        line = {"ДоговорКонтрагента": contract, "СуммаПлатежа": float(allocation.amount),
                "СуммаВзаиморасчетов": float(allocation.amount), "КурсВзаиморасчетов": 1, "КратностьВзаиморасчетов": 1,
                "СтавкаНДС": bank_enum("СтавкиНДС", allocation.vat_rate), "СуммаНДС": float(allocation.vat_amount),
                "СчетУчетаРасчетовСКонтрагентом": settlement_account, "СчетУчетаРасчетовПоАвансам": advance_account}
        if allocation.document_id is None:
            mode = "НеПогашать"
        else:
            key = str(allocation.contract_id), str(allocation.document_id)
            debt = available.get(key)
            used[key] += allocation.amount
            if debt is None or debt.document["type"] != expected_type or used[key] > debt.amount:
                raise ToolError("Документ не найден среди открытых долгов по договору или сумма превышает остаток.")
            line["Сделка"] = {"type": expected_type, "id": key[1]}
            mode = "ПоДокументу"
        line["СпособПогашенияЗадолженности"] = bank_enum("СпособыПогашенияЗадолженности", mode)
        if allocation.cash_flow_article_id is not None:
            line["СтатьяДвиженияДенежныхСредств"] = bank_reference(
                "СтатьиДвиженияДенежныхСредств", allocation.cash_flow_article_id)
        rows.append(line)
    fields = {
        "Дата": row.booking_date.isoformat() + "T23:59:59", "НомерВходящегоДокумента": normalize_number(row.number),
        "ДатаВходящегоДокумента": row.document_date.isoformat() + "T00:00:00", "Контрагент": party,
        "СчетОрганизации": bank_reference("БанковскиеСчета", bank_account_id), "ВалютаДокумента": currency,
        "СуммаДокумента": float(row.amount), "НазначениеПлатежа": row.purpose,
        "СчетБанк": bank_accounting, "СчетУчетаРасчетовСКонтрагентом": settlement_account,
        "ДоговорКонтрагента": rows[0]["ДоговорКонтрагента"], "Комментарий": bank_decision_marker(row, decision),
        "ВидОперации": bank_enum("ВидыОперацийПоступлениеДенежныхСредств" if incoming
                                 else "ВидыОперацийСписаниеДенежныхСредств",
                                 "ОплатаПокупателя" if incoming else "ОплатаПоставщику"),
    }
    return fields, rows


def apply_bank_row(organization_id: UUID, bank_account_id: UUID, currency: dict, row: BankRow,
                   decision: BankDecision, post: bool) -> dict:
    party = bank_party(row)
    status, record = existing_bank_payment(organization_id, bank_account_id, row, party)
    if status in ("duplicate", "existing", "conflict"):
        return dict(status=status, document_id=str(record.id) if record else None, posted=record.posted if record else None)
    if party is None or party.id != decision.counterparty_id:
        raise ToolError("Утверждённый контрагент не совпадает с однозначным поиском по ИНН и КПП выписки.")
    if status == "new":
        fields, lines = payment_fields(organization_id, bank_account_id, currency, row, decision)
        try:
            create_document(BANK_DOCUMENTS[row.direction], organization_id, decision.row_id,
                            fields=fields, table_parts={"РасшифровкаПлатежа": lines})
        except ToolError as exc:
            if "HTTP 409 [document_id_exists]" not in str(exc):
                raise
        current_status, record = existing_bank_payment(organization_id, bank_account_id, row, party)
        if current_status not in ("draft_exists", "duplicate") or record is None:
            raise ToolError("Документ создан или изменён, но сверка с выпиской не прошла. Проверьте UUID строки.")
        if record.posted:
            return dict(status="duplicate", document_id=str(record.id), posted=True)
    if record.comment != bank_decision_marker(row, decision):
        return dict(status="conflict", document_id=str(record.id), posted=False)
    if not post:
        return dict(status="created_draft" if status == "new" else "draft_exists", document_id=str(record.id), posted=False)
    # A previous attempt may have saved the draft. Recheck debt and the saved breakdown before posting it.
    fields, lines = payment_fields(organization_id, bank_account_id, currency, row, decision)
    stored = (record.table_parts or {}).get("РасшифровкаПлатежа", [])
    significant = ("ДоговорКонтрагента", "СуммаПлатежа", "СуммаВзаиморасчетов", "Сделка",
                   "СтавкаНДС", "СуммаНДС", "СпособПогашенияЗадолженности", "СчетУчетаРасчетовСКонтрагентом",
                   "СчетУчетаРасчетовПоАвансам", "СтатьяДвиженияДенежныхСредств")
    if len(stored) != len(lines) or any(candidate["fields"].get(key) != planned.get(key)
                                      for candidate, planned in zip(stored, lines) for key in significant):
        return dict(status="conflict", document_id=str(record.id), posted=False)
    if not record.revision or (record.fields or {}).get("Контрагент") != fields["Контрагент"]:
        raise ToolError("Текущая версия документа или его контрагент не совпадают с утверждёнными данными.")
    try:
        result = change_document_state(BANK_DOCUMENTS[row.direction], organization_id, record.id, record.revision, "post")
    except ToolError as exc:
        if "HTTP 409 [document_changed]" not in str(exc):
            raise
        current_status, current = existing_bank_payment(organization_id, bank_account_id, row, party)
        if current_status != "duplicate" or current.comment != bank_decision_marker(row, decision):
            raise
        return dict(status="duplicate", document_id=str(current.id), posted=True)
    if not result.posted:
        raise ToolError("1С не подтвердила проведение. Проверьте документ перед повтором.")
    return dict(status="posted", document_id=str(result.id), posted=True)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True))
def import_bank_statement(
    organization_id: UUID, bank_account_id: UUID, filename: str, sha256: str,
    decisions: list[BankDecision] = Field(min_length=1, max_length=20), post: bool = False,
) -> BankImport:
    """Write approved payment rows from the exact file shown by preview_bank_statement.

    Supply the preview SHA-256 and explicit allocations. Set document_id to the original sale or receipt;
    omit it to approve an advance. A retry or overlapping statement reuses the same payment UUID. Documents are
    written one by one. Use the per-row status after a partial run. Set post=true only to post the approved drafts.
    """
    statement, currency = read_bank_file(filename, organization_id, bank_account_id)
    if statement.sha256 != sha256:
        raise ToolError("Файл изменился после предпросмотра. Повторите предпросмотр.")
    keyed_rows = [(row.document_id(organization_id, bank_account_id), row) for row in statement.rows]
    duplicates = Counter(row_id for row_id, _ in keyed_rows)
    selections = {decision.row_id: decision for decision in decisions}
    if len(selections) != len(decisions) or selections.keys() - duplicates.keys():
        raise ToolError("Утверждённые UUID строк должны быть уникальны и присутствовать в выписке.")
    results = []
    for row_id, row in sorted(dict(keyed_rows).items(), key=lambda item: item[1].booking_date):
        if row_id not in selections:
            continue
        item = {"row_id": str(row_id), "number": row.number, "amount": str(row.amount)}
        if duplicates[row_id] > 1 or row.document_kind.casefold() != "платежное поручение":
            item["status"] = "file_conflict" if duplicates[row_id] > 1 else "unsupported"
        else:
            try:
                item.update(apply_bank_row(organization_id, bank_account_id, currency, row, selections[row_id], post))
            except ToolError as exc:
                item.update(status="error", error=str(exc))
        results.append(item)
    return BankImport(**statement_scope(statement, organization_id, bank_account_id), rows=results)


def primary_digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                                    allow_nan=False).encode("utf-8")).hexdigest()


def primary_receipt_data(receipt):
    data = receipt.model_dump(mode="json")
    data["amount"] = format(receipt.amount, ".2f")
    return data


def primary_request_id(organization_id, receipt):
    identity = [str(organization_id), str(receipt.supplier_id), receipt.incoming_number.upper(),
                receipt.incoming_date.isoformat()]
    return uuid5(NAMESPACE_URL, "urn:ledger-agent:primary-receipt:" + primary_digest(identity))


def primary_payload(receipt):
    reserved = {"Организация", "Номер", "Контрагент", "ВидОперации", "НомерВходящегоДокумента",
                "ДатаВходящегоДокумента", "Комментарий"}
    if reserved & receipt.fields.keys() or not isinstance(receipt.fields.get("Дата"), str):
        raise ToolError("Укажите дату учёта в fields. Передайте реквизиты источника отдельно от fields.")
    if not receipt.source_ref.isprintable() or not receipt.incoming_number.isprintable():
        raise ToolError("Идентификатор источника и входящий номер должны быть одной строкой.")
    fields = {
        **receipt.fields,
        "Контрагент": bank_reference("Контрагенты", receipt.supplier_id),
        "ВидОперации": bank_enum("ВидыОперацийПоступлениеТоваровУслуг", "Товары"),
        "НомерВходящегоДокумента": receipt.incoming_number,
        "ДатаВходящегоДокумента": receipt.incoming_date.isoformat() + "T00:00:00",
    }
    return fields, {"Товары": receipt.goods}


def primary_matches(organization_id, receipt, document_id=None):
    return find_documents(PRIMARY_RECEIPT, organization_id, document_id=document_id, limit=2,
                          supplier_id=receipt.supplier_id, incoming_number=receipt.incoming_number,
                          incoming_date=receipt.incoming_date, include_details=document_id is not None).documents


def primary_status(organization_id, receipt, request_id, marker):
    page = find_documents(PRIMARY_RECEIPT, organization_id, document_id=request_id, include_marked=True)
    if page.documents:
        record = page.documents[0]
    else:
        possible = primary_matches(organization_id, receipt)
        if len(possible) > 1:
            return "conflict", None
        if not possible:
            return "new", None
        record = possible[0]
    if record.id != request_id:
        return "existing", record
    matched = record.comment == marker and not record.marked_for_deletion
    return "duplicate" if matched else "conflict", record


def primary_result(organization_id, receipt, request_id, write):
    fields, parts = primary_payload(receipt)
    marker = f"[LedgerAgent {primary_digest(primary_receipt_data(receipt))}] {receipt.source_ref}"
    status, record = primary_status(organization_id, receipt, request_id, marker)
    if not write or status != "new":
        return dict(status=status, document_id=record.id if record else None, posted=record.posted if record else None)
    fields["Комментарий"] = marker
    payload = dict(document_id=str(request_id), fields=fields, table_parts=parts, primary_total=float(receipt.amount))
    params = dict(document_type=PRIMARY_RECEIPT, organization_id=str(organization_id))
    try:
        result = decode_result(WriteResult, call_1c("documents", params, payload=payload))
    except ToolError as exc:
        if not any(code in str(exc) for code in ("HTTP 409 [document_id_exists]",
                                                "HTTP 409 [duplicate_supplier_document]")):
            raise
        status, record = primary_status(organization_id, receipt, request_id, marker)
        if status == "new":
            raise
        return dict(status=status, document_id=record.id if record else None, posted=record.posted if record else None)
    verify_scope(result, PRIMARY_RECEIPT, organization_id, request_id)
    if result.posted or result.marked_for_deletion:
        raise ToolError("1С вернула неожиданный статус документа. Проверьте UUID строки перед повтором.")
    return dict(status="created_draft", document_id=result.id, posted=False)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
def import_primary_documents(
    organization_id: UUID, receipts: list[PrimaryReceipt] = Field(min_length=1, max_length=20),
    expected_sha256: str | None = None, approved_ids: list[UUID] = Field(default_factory=list, max_length=20),
) -> PrimaryImport:
    """Preview digitized supplier goods receipts or write selected receipts as unposted 1C drafts.

    Resolve supplier, item and accounting references first. Use the regular receipt metadata fields in fields
    and goods. For preview omit expected_sha256 and approved_ids. Approval requires the preview hash, the
    same package and selected request_id values. A retry or overlapping package never updates an existing draft.
    """
    try:
        digest = primary_digest([str(organization_id), [primary_receipt_data(receipt) for receipt in receipts]])
    except ValueError:
        raise ToolError("Используйте конечные числа в реквизитах и строках.") from None
    write = expected_sha256 is not None
    approved = set(approved_ids)
    keyed = [(primary_request_id(organization_id, receipt), receipt) for receipt in receipts]
    counts = Counter(request_id for request_id, _ in keyed)
    if write and digest != expected_sha256:
        raise ToolError("Пакет изменился после предпросмотра. Повторите предпросмотр.")
    if write != bool(approved) or len(approved) != len(approved_ids) or approved - counts.keys():
        raise ToolError("Для записи передайте хеш предпросмотра и уникальные UUID выбранных строк.")
    rows = []
    for request_id, receipt in keyed:
        if write and request_id not in approved:
            continue
        if counts[request_id] > 1:
            result = dict(status="package_conflict")
        else:
            try:
                result = primary_result(organization_id, receipt, request_id, write)
            except ToolError as exc:
                result = dict(status="error", error=str(exc))
        rows.append(PrimaryImportRow(request_id=request_id, source_ref=receipt.source_ref,
                                     incoming_number=receipt.incoming_number, amount=receipt.amount, **result))
    return PrimaryImport(organization_id=organization_id, preview_sha256=digest, preview=not write, rows=rows)


def receipt_goods_vat(document):
    parts = document.table_parts or {}
    if (document.fields or {}).get("ВидОперации") != bank_enum("ВидыОперацийПоступлениеТоваровУслуг", "Товары"):
        return None
    goods = parts.get("Товары")
    if not goods or any(parts.get(name) for name in ("Услуги", "АгентскиеУслуги", "Оборудование",
                                                    "ОбъектыСтроительства", "ВозвратнаяТара")):
        return None
    amounts = {}
    for row in goods:
        fields = row.get("fields")
        if not isinstance(fields, dict):
            return None
        rate = fields.get("СтавкаНДС")
        amount = fields.get("СуммаНДС")
        if (not isinstance(rate, dict) or rate.get("type") != "Перечисление.СтавкиНДС"
                or not isinstance(rate.get("value"), str) or type(amount) not in (str, int, float)):
            return None
        name = rate["value"]
        try:
            value = Decimal(str(amount))
        except InvalidOperation:
            return None
        if not value.is_finite():
            return None
        amounts[name] = amounts.get(name, Decimal(0)) + value
    return amounts


def primary_check_row(organization_id, expected):
    documents = primary_matches(organization_id, expected)
    ids = [row.id for row in documents]
    if not documents:
        return PrimaryCheckRow(expected=expected, status="missing")
    if len(documents) > 1:
        return PrimaryCheckRow(expected=expected, status="duplicate", document_ids=ids)

    document = documents[0]
    if expected.contract_id is not None or expected.vat_by_rate is not None:
        try:
            details = primary_matches(organization_id, expected, document_id=document.id)
        except ToolError as exc:
            return PrimaryCheckRow(expected=expected, status="unavailable", document_ids=ids,
                                   posted=document.posted, amount=document.amount, error=str(exc))
        if not details:
            return PrimaryCheckRow(expected=expected, status="unavailable", document_ids=ids,
                                   error="Документ изменился во время проверки. Повторите сверку.")
        document = details[0]
    fields = document.fields or {}
    contract = fields.get("ДоговорКонтрагента")
    contract_id = contract.get("id") if isinstance(contract, dict) else None
    vat = receipt_goods_vat(document) if expected.vat_by_rate is not None else None

    issues = []
    if expected.contract_id is not None:
        if "ДоговорКонтрагента" not in fields:
            issues.append("contract_unavailable")
        elif contract_id != str(expected.contract_id):
            issues.append("contract_mismatch")
    if expected.amount is not None:
        if document.amount is None:
            issues.append("amount_unavailable")
        elif document.amount != expected.amount:
            issues.append("amount_mismatch")
    if expected.vat_by_rate is not None:
        if vat is None:
            issues.append("vat_unavailable")
        elif vat != expected.vat_by_rate:
            issues.append("vat_mismatch")

    status = "posted" if document.posted else "draft"
    if any(issue.endswith("_unavailable") for issue in issues):
        status = "unavailable"
    elif issues:
        status = "mismatch"
    return PrimaryCheckRow(expected=expected, status=status, document_ids=ids, posted=document.posted,
                           contract_id=contract_id, amount=document.amount, vat_by_rate=vat, issues=issues)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
def check_primary_documents(
    organization_id: UUID, expected_receipts: list[ExpectedPrimaryReceipt] = Field(min_length=1, max_length=50),
) -> PrimaryCheck:
    """Compare an explicit manifest of expected supplier receipts with records visible in 1C.

    Match on supplier, incoming number and incoming date within the selected organization. Optionally compare
    contract, total and the goods VAT amounts grouped by 1C rate names, e.g. {"НДС20": "200.50"}.
    Rows with the same key in the manifest are flagged separately from duplicates in 1C.
    """
    if any(not row.source_ref.isprintable() or not row.incoming_number.isprintable() for row in expected_receipts):
        raise ToolError("Идентификатор источника и входящий номер должны быть одной строкой.")
    if not find_references("Организации", reference_id=organization_id).items:
        raise ToolError("Организация не найдена или недоступна для чтения.")
    keys = [primary_request_id(organization_id, row) for row in expected_receipts]
    occurrences = Counter(keys)
    rows = []
    for key, expected in zip(keys, expected_receipts):
        if occurrences[key] > 1:
            rows.append(PrimaryCheckRow(expected=expected, status="duplicate_expected"))
            continue
        try:
            rows.append(primary_check_row(organization_id, expected))
        except ToolError as exc:
            rows.append(PrimaryCheckRow(expected=expected, status="unavailable", error=str(exc)))
    return PrimaryCheck(organization_id=organization_id, counts=dict(Counter(row.status for row in rows)), rows=rows)


if __name__ == "__main__":
    mcp.run(transport="stdio")

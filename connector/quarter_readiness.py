"""Summaries for a read-only review of one accounting quarter."""

from __future__ import annotations

from datetime import date as Date
from decimal import Decimal
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from server import MonthClosePlan, MonthCloseReadiness, PrimaryCheck, VatReconciliation


Profile = Literal["osno_vat", "usn", "usn_vat", "other", "unknown"]
CheckStatus = Literal["passed", "blocked", "review", "unavailable", "not_applicable"]
FormStatus = Literal["missing", "saved", "multiple", "review", "unavailable", "mismatch", "not_applicable"]
FORM_TITLES = {
    "vat_return": "Декларация по НДС",
    "profit_tax_return": "Декларация по налогу на прибыль",
    "income_tax_6ndfl": "6-НДФЛ",
    "insurance_contributions_rsv": "РСВ",
    "efs1_accidents": "Раздел 2 ЕФС-1",
    "usn_notification": "Уведомление об авансе УСН",
    "usn_annual": "Годовая декларация УСН",
}


class SavedQuarterForm(BaseModel):
    document_id: UUID
    correction_number: int | None = None
    amount: Decimal | None = None


class QuarterFacts(BaseModel):
    organization_id: UUID
    date_from: Date
    date_to: Date
    tax_profile: Profile
    payroll_activity: bool
    forms: dict[str, list[SavedQuarterForm] | None]
    usn_notifications: list[SavedQuarterForm] | None


class QuarterIssue(BaseModel):
    code: str
    message: str
    document_ids: list[UUID] = Field(default_factory=list, exclude_if=lambda value: not value)
    document_type: str | None = Field(default=None, exclude_if=lambda value: value is None)
    date: Date | None = Field(default=None, exclude_if=lambda value: value is None)
    amount: Decimal | None = Field(default=None, exclude_if=lambda value: value is None)
    expected_amount: Decimal | None = Field(default=None, exclude_if=lambda value: value is None)
    source_ref: str | None = Field(default=None, exclude_if=lambda value: value is None)


class QuarterCheck(BaseModel):
    code: str
    status: CheckStatus
    message: str
    next_step: str | None = Field(default=None, exclude_if=lambda value: value is None)
    issues: list[QuarterIssue] = Field(default_factory=list, exclude_if=lambda value: not value)


class QuarterMonth(BaseModel):
    month: Date
    check: QuarterCheck
    pending_operations: int | None = None
    unposted_visible: int | None = None
    more_unposted: bool = False


class QuarterForm(BaseModel):
    code: str
    title: str
    date_from: Date
    date_to: Date
    status: FormStatus
    message: str
    next_step: str | None = Field(default=None, exclude_if=lambda value: value is None)
    documents: list[SavedQuarterForm] = Field(default_factory=list, exclude_if=lambda value: not value)
    expected_amount: Decimal | None = Field(default=None, exclude_if=lambda value: value is None)


class QuarterReadiness(BaseModel):
    tax_profile: Profile
    payroll_activity: bool
    status: Literal["blocked", "needs_review", "checks_passed"]
    blocking_items: int
    review_items: int
    months: list[QuarterMonth]
    checks: list[QuarterCheck]
    forms: list[QuarterForm]


MONTH_BLOCKERS = {
    "accounting_policy_unavailable": "Проверьте учётную политику.",
    "tax_system_unavailable": "Проверьте настройки налогообложения.",
    "future_month": "Месяц ещё не наступил по дате сеанса 1С.",
    "reposting_required": "Проверьте границу перепроведения.",
    "separate_units_present": "Закрытие включает обособленные подразделения.",
}


def summarize_month(plan: MonthClosePlan, readiness: MonthCloseReadiness) -> QuarterMonth:
    issues = [QuarterIssue(
        code=code, message=MONTH_BLOCKERS.get(code, code),
        document_ids=[readiness.sequence.document.document_id]
        if code == "reposting_required" and readiness.sequence and readiness.sequence.document else [],
        document_type=readiness.sequence.document.document_type
        if code == "reposting_required" and readiness.sequence and readiness.sequence.document else None,
    ) for code in plan.blockers if code != "period_locked_or_unavailable"]
    issues.extend(QuarterIssue(
        code="pending_operation", message=operation.label,
        document_ids=[operation.document_id] if operation.document_id else [], document_type="РегламентнаяОперация",
    ) for operation in [step for step in plan.operations if step.pending][:5])
    issues.extend(QuarterIssue(
        code="unposted_document", message=f"Документ № {document.number.strip()} не проведён."
        if document.number.strip() else "Документ без номера не проведён.",
        document_type=document.document_type, document_ids=[document.document_id],
        date=Date.fromisoformat(document.date[:10]),
    ) for document in readiness.unposted_documents)
    more_unposted = readiness.next_offset is not None or readiness.scan_limit_reached
    saved = readiness.last_saved_close_result
    completed = any(step.required and not step.pending for step in plan.operations) or (
        saved is not None and saved.month == plan.month and saved.completed
    )
    if issues or plan.pending_count or more_unposted:
        check = QuarterCheck(code="month_close", status="blocked", message="Проверка месяца выявила блокеры.",
                             next_step="Откройте указанные документы и перечитайте get_month_close_plan.", issues=issues)
    elif readiness.sequence is None or readiness.restricted_document_types or not completed:
        check = QuarterCheck(code="month_close", status="review", message="Полноту закрытия 1С не подтвердила.",
                             next_step="Проверьте доступ и состояние закрытия месяца.")
    else:
        check = QuarterCheck(code="month_close", status="passed", message="По прочитанному плану работы завершены.")
    return QuarterMonth(month=plan.month, check=check, pending_operations=plan.pending_count,
                        unposted_visible=len(readiness.unposted_documents), more_unposted=more_unposted)


PRIMARY_MESSAGES = {
    "draft": "Документ найден в черновиках.",
    "missing": "По реестру ожидается документ, которого нет в 1С.",
    "duplicate": "В 1С найдено несколько подходящих документов.",
    "mismatch": "Сумма, НДС или договор расходятся с реестром.",
    "duplicate_expected": "В реестре повторяется ключ документа.",
    "unavailable": "Запись не удалось проверить.",
}


def summarize_primary(result: PrimaryCheck) -> QuarterCheck:
    attention = [row for row in result.rows if row.status != "posted"]
    if not attention:
        return QuarterCheck(code="primary", status="passed", message=f"Все {len(result.rows)} документов из реестра проведены.")
    issues = [QuarterIssue(
        code=row.status, message=f"Входящий № {row.expected.incoming_number}. {PRIMARY_MESSAGES[row.status]}",
        document_type="ПоступлениеТоваровУслуг", document_ids=row.document_ids,
        date=row.expected.incoming_date, amount=row.amount, expected_amount=row.expected.amount,
        source_ref=row.expected.source_ref,
    ) for row in attention[:10]]
    status = "blocked" if any(row.status != "unavailable" for row in attention) else "unavailable"
    return QuarterCheck(code="primary", status=status, message=f"Требуют проверки {len(attention)} из {len(result.rows)} строк реестра.",
                        next_step="Сверьте документы и источники из списка. Полный список даёт check_primary_documents.", issues=issues)


def summarize_vat(data: VatReconciliation) -> QuarterCheck:
    issues = []
    for row in data.entries:
        if row.status == "difference":
            amounts = (("vat_purchases", "Расхождение по покупкам", row.amounts.purchase_difference),
                       ("vat_sales", "Расхождение по продажам", row.amounts.sales_difference))
        elif row.status == "pending_input":
            amounts = (("vat_pending_input", "Предъявленный НДС к проверке", row.amounts.pending_input_vat),)
        else:
            amounts = ()
        document = row.registrar or next(iter(row.source_documents), None)
        issues.extend(QuarterIssue(
            code=code, message=label, amount=amount,
            document_ids=[document.document_id] if document else [],
            document_type=document.document_type if document else None,
        ) for code, label, amount in amounts if amount)
    status = "blocked" if data.difference_count else "review" if data.pending_input_count else "passed"
    action = "Откройте сверку vat_reconciliation и разберите суммы по регистраторам." if status != "passed" else None
    return QuarterCheck(
        code="vat", status=status,
        message=f"Расхождений по НДС — {data.difference_count}. Записей с НДС к проверке — {data.pending_input_count}. "
                f"Записей с переносом между кварталами — {data.period_shift_count}.",
        next_step=action, issues=issues[:10],
    )


def quarter_form(code, start, end, status, message, *, documents=(), expected_amount=None, next_step=None):
    return QuarterForm(code=code, title=FORM_TITLES[code], date_from=start, date_to=end, status=status,
                       message=message, documents=list(documents), expected_amount=expected_amount, next_step=next_step)


def summarize_saved_form(code, start, end, documents, *, required):
    if documents is None:
        return quarter_form(code, start, end, "unavailable", "Статус формы недоступен для текущей роли.",
                            next_step="Проверьте доступ к регламентированной отчётности.")
    if not documents:
        if not required:
            return quarter_form(code, start, end, "review", "Обязанность по форме нужно подтвердить.",
                                next_step="Уточните применимость формы, в том числе при учёте зарплаты в другой базе.")
        return quarter_form(code, start, end, "missing", "Форма за период отсутствует в доступных отчётах.",
                            next_step="Подготовьте черновик через create_document.")
    if len(documents) > 1 and documents[0].correction_number == documents[1].correction_number:
        return quarter_form(code, start, end, "multiple", "Найдено несколько форм с одним номером корректировки.",
                            documents=documents, next_step="Уточните, какую форму использовать.")
    return quarter_form(code, start, end, "saved", "Форма сохранена в 1С.",
                        documents=documents[:1], next_step="Проверьте актуальность и контрольные соотношения формы.")


def summarize_usn_notice(start, end, documents, amount):
    if amount == 0 and not documents:
        return quarter_form("usn_notification", start, end, "not_applicable", "По данным 1С аванс за период равен нулю.",
                            expected_amount=amount)
    form = summarize_saved_form("usn_notification", start, end, documents, required=True)
    form.expected_amount = amount
    if form.status == "saved" and form.documents[0].amount != amount:
        form.status = "mismatch"
        form.message = "Сумма сохранённого уведомления расходится с текущим расчётом аванса."
        form.next_step = "Сверьте текущий расчёт и сохранённое уведомление."
    return form

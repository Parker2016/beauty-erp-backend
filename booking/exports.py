import csv
from datetime import datetime
from io import BytesIO, StringIO
from typing import Iterable, Optional

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

from .managers import TAIPEI
from .models import Appointment, ServiceItem


EXPORT_CONTENT_TYPES = {
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'csv': 'text/csv; charset=utf-8',
}
EXPORT_HEADERS = (
    '預約編號', '預約日期', '預約時段', '預約開始時間', '預約結束時間', '預約工時（分鐘）', '預約狀態',
    '店家', '負責設計師', '設計師編號', '顧客姓名', 'LINE 暱稱', '顧客編號', '顧客電話', '顧客電子郵件',
    '顧客建檔時間', '服務分類', '服務項目明細', '加購項目明細', '實收金額', '支付方式', '顧客備註',
    '施作紀錄編號', '材料／色號筆記', '施作照片連結', '施作紀錄建立時間', '預約建立時間', '預約最後更新時間',
    '結帳單編號', '結帳單建立時間', '結帳小計', '預收定金', '優惠折扣', '應付尾款', '結帳項目快照', '結帳明細文字',
)
XLSX_CELL_LIMIT = 32767
CSV_FORMULA_PREFIXES = ('=', '+', '-', '@', '＝', '＋', '－', '＠', '\ufeff')
SERVICE_CATEGORIES = dict(ServiceItem.CATEGORY_CHOICES)
PRICE_TYPES = dict(ServiceItem.PRICE_TYPE_CHOICES)


class AppointmentExportError(ValueError):
    pass


def _taipei_timestamp(value: Optional[datetime]) -> str:
    return timezone.localtime(value, TAIPEI).isoformat(sep=' ', timespec='seconds') if value else ''


def _service_details(items: Iterable[ServiceItem]) -> str:
    return '\n'.join(
        f'{item.name}〔{SERVICE_CATEGORIES.get(item.category, item.category)}｜'
        f'{PRICE_TYPES.get(item.price_type, item.price_type)} {item.price} 元｜{item.duration_minutes} 分鐘〕'
        for item in items
    )


def _service_category(appointment: Appointment, items: Iterable[ServiceItem]) -> str:
    kinds = {item.category == 'EAR' for item in items}
    if len(kinds) == 2:
        return '混合'
    if True in kinds:
        return '采耳'
    return '美甲' if kinds or appointment.final_price is not None else ''


def _appointment_row(appointment: Appointment) -> tuple:
    customer = appointment.customer
    start = timezone.localtime(appointment.start_time, TAIPEI)
    end = timezone.localtime(appointment.end_time, TAIPEI)
    end_label = end.strftime('%H:%M' if start.date() == end.date() else '%Y-%m-%d %H:%M')
    minutes = (appointment.end_time - appointment.start_time).total_seconds() / 60
    services = list(appointment.services.all())
    addons = list(appointment.addons.all())
    record = getattr(appointment, 'record', None)
    if record is not None and record.shop_id != appointment.shop_id:
        record = None
    quote = getattr(appointment, 'design_quote', None)
    if quote is not None and quote.shop_id != appointment.shop_id:
        quote = None
    quote_items = '\n'.join(
        f'{item.item_name}〔{item.get_category_display()}｜單價 {item.unit_price} 元 × {item.quantity}'
        f'{"｜臨時項目" if item.is_custom else ""}〕'
        for item in quote.items.all()
    ) if quote is not None else ''

    return (
        appointment.pk, start.date().isoformat(), f'{start:%H:%M} ～ {end_label}',
        _taipei_timestamp(appointment.start_time), _taipei_timestamp(appointment.end_time),
        int(minutes) if minutes.is_integer() else minutes, appointment.get_status_display(),
        appointment.shop.name, appointment.provider.name, appointment.provider_id,
        customer.name, customer.line_display_name, customer.pk, customer.phone, customer.email,
        _taipei_timestamp(customer.created_at), _service_category(appointment, [*services, *addons]),
        _service_details(services), _service_details(addons), appointment.final_price,
        appointment.get_payment_method_display() if appointment.payment_method in Appointment.PaymentMethod.values else '未分類',
        appointment.memo,
        getattr(record, 'pk', None), getattr(record, 'materials_note', None), getattr(record, 'image_url', None),
        _taipei_timestamp(getattr(record, 'created_at', None)),
        _taipei_timestamp(appointment.created_at), _taipei_timestamp(appointment.updated_at),
        getattr(quote, 'pk', None), _taipei_timestamp(getattr(quote, 'created_at', None)),
        getattr(quote, 'subtotal', None), getattr(quote, 'deposit', None), getattr(quote, 'discount', None),
        getattr(quote, 'total_amount', None), quote_items, getattr(quote, 'formatted_receipt', None),
    )


def _csv_value(header: str, value: object) -> object:
    if isinstance(value, str) and value and (
        header == '顧客電話' or value[0].isspace() or ord(value[0]) < 32 or value.startswith(CSV_FORMULA_PREFIXES)
    ):
        return "'" + value
    return value


def _csv_export(appointments: Iterable[Appointment]) -> bytes:
    output = StringIO(newline='')
    writer = csv.writer(output, quoting=csv.QUOTE_NONNUMERIC)
    writer.writerow(EXPORT_HEADERS)
    for appointment in appointments:
        writer.writerow(_csv_value(header, value) for header, value in zip(EXPORT_HEADERS, _appointment_row(appointment)))
    return output.getvalue().encode('utf-8-sig')


def _xlsx_export(appointments: Iterable[Appointment]) -> bytes:
    rows = []
    for appointment in appointments:
        row = _appointment_row(appointment)
        for header, value in zip(EXPORT_HEADERS, row):
            if not isinstance(value, str):
                continue
            if len(value.encode('utf-16-le')) // 2 > XLSX_CELL_LIMIT:
                raise AppointmentExportError(f'預約 #{appointment.pk} 的「{header}」超過 Excel 單格字數上限，請改用 CSV 匯出。')
            if ILLEGAL_CHARACTERS_RE.search(value):
                raise AppointmentExportError(f'預約 #{appointment.pk} 的「{header}」含 Excel 不支援的字元，請改用 CSV 匯出。')
        rows.append(row)

    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet('預約總表')
    sheet.append(EXPORT_HEADERS)
    for row in rows:
        cells = []
        for value in row:
            if isinstance(value, str):
                cell = WriteOnlyCell(sheet, value=value)
                cell.data_type = 's'
                cells.append(cell)
            else:
                cells.append(value)
        sheet.append(cells)
    with BytesIO() as output:
        workbook.save(output)
        return output.getvalue()


def export_appointments(appointments: Iterable[Appointment], file_format: str) -> bytes:
    if file_format == 'csv':
        return _csv_export(appointments)
    if file_format == 'xlsx':
        return _xlsx_export(appointments)
    raise AppointmentExportError('file_format 請使用 xlsx 或 csv。')

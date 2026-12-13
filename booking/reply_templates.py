import re
from typing import NamedTuple


class ReplyTemplateDefinition(NamedTuple):
    label: str
    default_content: str
    variables: dict[str, str]


REPLY_TEMPLATE_VARIABLE_PATTERN = re.compile(r'(?<!\{)\{\{([a-z][a-z0-9_]*)\}\}(?!\})')

REPLY_TEMPLATE_DEFINITIONS = {
    'appointment_confirmation': ReplyTemplateDefinition(
        label='顧客確認回覆範本',
        default_content=(
            '您好，已為您確認並保留預約時段\n\n'
            '📅 預約時間：{{appointment_datetime}}\n'
            '👤 服務人員：{{provider_name}}\n'
            '💅 施作項目：{{service_items}}\n\n'
            '📍 工作室地址：\n臺南市東區林森路一段145號\n\n'
            '【交通與停車資訊】\n'
            '🛵 機車：可停在店前騎樓，不擋到出入口有位子即可停放\n'
            '🚗 汽車：附近有兩個收費停車場\n'
            '🅿️ https://maps.app.goo.gl/kZbFrpWMhmABUMKa8?g_st=ic\n'
            '🅿️ https://maps.app.goo.gl/XcofuVypc1USiZeb8?g_st=ic\n\n'
            '⚠️ 溫馨提醒：\n'
            '・當日預約保留 10 分鐘，若超時將自動取消\n'
            '・若需更改時間請提前 2–3 天告知\n\n'
            '期待當天為您服務 ♡'
        ),
        variables={
            'customer_name': '顧客姓名',
            'appointment_datetime': '預約日期與時間',
            'appointment_date': '預約日期',
            'appointment_time': '預約時間',
            'provider_name': '服務人員',
            'service_items': '施作項目及加購',
            'final_price': '實收金額',
            'shop_name': '店家名稱',
            'customer_note': '顧客預約備註',
        },
    ),
}

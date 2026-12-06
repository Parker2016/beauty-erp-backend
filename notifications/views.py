import base64
import hmac
import json
import logging

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.views.decorators.csrf import csrf_exempt


logger = logging.getLogger(__name__)
LOGGED_EVENT_TYPES = {
    'message', 'unsend', 'follow', 'unfollow', 'join', 'leave', 'memberJoined',
    'memberLeft', 'postback', 'videoPlayComplete', 'beacon', 'accountLink',
}


@csrf_exempt
def line_webhook(request: HttpRequest) -> HttpResponse:
    if request.method != 'POST':
        return HttpResponse('LINE Webhook OK')

    secret = getattr(settings, 'LINE_CHANNEL_SECRET', '')
    if not secret:
        logger.warning('LINE Webhook 拒絕：未設定 Channel Secret')
        return HttpResponse('LINE webhook is not configured', status=403)

    signature = request.headers.get('X-Line-Signature')
    if not signature:
        logger.warning('LINE Webhook 拒絕：缺少簽章')
        return HttpResponse('Missing LINE signature', status=400)

    body = request.body
    expected = base64.b64encode(hmac.digest(secret.encode('utf-8'), body, 'sha256'))
    if not hmac.compare_digest(expected, signature.encode('utf-8')):
        logger.warning('LINE Webhook 拒絕：簽章不符')
        return HttpResponse('Invalid LINE signature', status=403)

    try:
        payload = json.loads(body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        logger.warning('LINE Webhook 拒絕：無效的 JSON')
        return HttpResponse('Invalid LINE webhook payload', status=400)

    events = payload.get('events') if isinstance(payload, dict) else None
    if not isinstance(events, list) or any(not isinstance(event, dict) for event in events):
        logger.warning('LINE Webhook 拒絕：無效的事件資料')
        return HttpResponse('Invalid LINE webhook payload', status=400)

    event_types = set()
    for event in events:
        event_type = event.get('type')
        if isinstance(event_type, str) and event_type in LOGGED_EVENT_TYPES:
            event_types.add(event_type)
        else:
            event_types.add('other')
    logger.info('LINE Webhook 已驗證，事件數=%d，事件類型=%s', len(events), ','.join(sorted(event_types)))
    return HttpResponse('OK')

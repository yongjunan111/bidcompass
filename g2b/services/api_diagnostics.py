"""Bounded response metadata; never persist URLs, credentials or response text."""
import hashlib
import json
import re
import xml.etree.ElementTree as ET

ERROR_CODES = {str(i).zfill(2) for i in range(36)} | {"0", "99"}
# 요청 조건 자체를 거부한 코드(날짜 형식·입력 범위·필수값·파라미터). 재시도로 풀리지 않는다.
REQUEST_ERROR_CODES = {"06", "07", "08", "10", "11"}
# 응답 본문 대신 남기는 고정 설명(공공데이터 제공 표준·조달청 오류 코드).
ERROR_LABELS = {
    "01": "어플리케이션 에러", "02": "DB 에러", "03": "데이터 없음", "04": "HTTP 에러",
    "05": "서비스 연결 실패", "06": "날짜 형식 에러", "07": "입력범위값 초과", "08": "필수값 누락",
    "10": "잘못된 요청 파라미터", "11": "필수 요청 파라미터 없음", "12": "서비스 없음 또는 폐기",
    "20": "서비스 접근 거부", "21": "일시 사용 불가 서비스 키", "22": "요청 한도 초과",
    "30": "등록되지 않은 서비스 키", "31": "기한 만료 서비스 키", "32": "등록되지 않은 IP",
    "33": "서명되지 않은 호출", "99": "기타 에러",
}
# 표준 성공 응답(response) 외에 조달청·공공데이터포털이 쓰는 오류 봉투.
ERROR_ENVELOPES = ("response", "nkoneps.com.response.ResponseError", "OpenAPI_ServiceResponse")


def error_header(data):
    """표준 response.header가 없을 때도 알려진 오류 봉투의 header를 찾는다."""
    if not isinstance(data, dict):
        return {}
    for key in ERROR_ENVELOPES:
        envelope = data.get(key)
        if isinstance(envelope, dict):
            for name in ("header", "cmmMsgHeader"):
                if isinstance(envelope.get(name), dict):
                    return envelope[name]
    return data["header"] if isinstance(data.get("header"), dict) else {}


def response_diagnostic(response, operation, *, malformed=False):
    body = response.content
    sample = body[:65536]
    text = sample.decode('utf-8', 'replace')
    code = ''
    message = ''
    shape = 'empty' if not body else 'other'
    if text.lstrip().startswith(('<',)):
        shape = 'html' if re.search(r'<(?:!doctype\s+html|html)\b', text, re.I) else 'xml'
        if shape == 'xml' and len(body) <= 65536 and not re.search(r'<!DOCTYPE|<!ENTITY', text, re.I):
            try:
                for node in ET.fromstring(text).iter():
                    tag = node.tag.rsplit('}', 1)[-1].lower()
                    if tag in {'returnreasoncode', 'resultcode'}:
                        value = (node.text or '').strip()
                        if value in ERROR_CODES:
                            code = value
                    elif tag in {'returnauthmsg', 'errmsg', 'resultmsg'}:
                        message += ' ' + (node.text or '')[:512]
            except ET.ParseError:
                pass
    else:
        try:
            data = response.json()
            shape = 'json'
            header = error_header(data)
            if isinstance(header, dict):
                value = str(header.get('resultCode', header.get('returnReasonCode', ''))).strip()
                code = value if value in ERROR_CODES else ''
                message = str(header.get('resultMsg', header.get('returnAuthMsg', '')))[:512]
        except (ValueError, TypeError, AttributeError):
            pass
    status = response.status_code
    signals = (message + ' ' + text[:8192] if shape in {'html', 'xml'} else message).lower()
    if status == 429 or code in {'22', 'LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR'} or 'limit' in message.lower() and 'exceed' in message.lower():
        category = 'quota'
    elif status in {401, 403} or code in {'20', '21', '30', '31', '32', '33'} or any(s in message.lower() for s in ('service_key', 'access_denied', 'unregistered_ip')):
        category = 'auth'
    elif any(s in signals for s in ('시스템 점검', '서비스 점검', 'maintenance', '작업으로 인한 서비스 중단')):
        category = 'maintenance'
    elif status in {408, 425} or status >= 500 or code in {'01', '02', '04', '05'} or not body:
        category = 'transient'
    elif code in REQUEST_ERROR_CODES:
        category = 'request'
    else:
        category = 'schema'
    return {'category': category, 'operation': operation, 'http_status': status,
            'content_type': response.headers.get('content-type', '').split(';', 1)[0].lower()
            if response.headers.get('content-type', '').split(';', 1)[0].lower() in {'application/json', 'text/html', 'text/xml', 'application/xml', 'text/plain'} else 'other',
            'body_bytes': len(body), 'body_sha256': hashlib.sha256(body).hexdigest(),
            'shape': shape, 'error_code': code, 'error_label': ERROR_LABELS.get(code, '')}


def diagnostic_message(response, operation, *, malformed=False):
    record = response_diagnostic(response, operation, malformed=malformed)
    return '[API_DIAGNOSTIC category=' + record['category'] + '] ' + json.dumps(record, sort_keys=True)

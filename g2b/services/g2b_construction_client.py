from __future__ import annotations

import os
import time
from typing import Any

import httpx

from g2b.services.api_diagnostics import diagnostic_message, response_diagnostic

from g2b.services.api_control import (
    ApiRateLimitError,
    ApiRequestError,
    DailyApiCallBudget,
    backoff_after_rate_limit,
    get_api_budget,
    mask_sensitive_text,
    response_error_details,
    response_has_rate_limit,
)

BID_INFO_BASE = 'https://apis.data.go.kr/1230000/ad/BidPublicInfoService'
AWARD_INFO_BASE = 'https://apis.data.go.kr/1230000/as/ScsbidInfoService'
GENERIC_BASE = 'https://apis.data.go.kr/1230000/ao/PubDataOpnStdService'
DEFAULT_PAGE_SIZE = 100
REQUEST_DELAY = 0.2


def get_api_key() -> str:
    api_key = os.getenv('API_KEY', '').strip()
    if not api_key:
        raise RuntimeError('API_KEY 환경변수가 설정되지 않았습니다.')
    return api_key


def extract_items(data: dict[str, Any]) -> list[dict[str, Any]]:
    response_data = data.get('response', data)
    body = response_data.get('body', {})
    items = body.get('items', [])
    if isinstance(items, dict) and 'item' in items:
        item_value = items['item']
        return item_value if isinstance(item_value, list) else [item_value]
    return items if isinstance(items, list) else []


def get_total_count(data: dict[str, Any]) -> int:
    response_data = data.get('response', data)
    body = response_data.get('body', {})
    if not isinstance(body, dict) or 'totalCount' not in body:
        raise ApiRequestError('API 응답에 totalCount가 없어요.')
    raw_total = body['totalCount']
    if isinstance(raw_total, bool) or raw_total is None:
        raise ApiRequestError('API 응답의 totalCount가 올바르지 않아요.')
    if isinstance(raw_total, int):
        total_count = raw_total
    elif isinstance(raw_total, str) and raw_total.strip().isdigit():
        total_count = int(raw_total.strip())
    else:
        raise ApiRequestError('API 응답의 totalCount가 올바르지 않아요.')
    if total_count < 0:
        raise ApiRequestError('API 응답의 totalCount가 올바르지 않아요.')
    return total_count


def validate_exact_key_items(
    items: list[dict[str, Any]],
    *,
    operation: str,
    bid_ntce_no: str,
    bid_ntce_ord: str | None,
) -> None:
    """정확 조회 응답에 다른 공고나 차수가 섞이면 실패시킨다."""
    expected_no = str(bid_ntce_no or '')
    expected_ord = None if bid_ntce_ord is None else str(bid_ntce_ord or '')
    for item in items:
        item_no = str(item.get('bidNtceNo') or '')
        item_ord = str(item.get('bidNtceOrd') or '')
        if item_no != expected_no or (
            expected_ord is not None and item_ord != expected_ord
        ):
            raise ApiRequestError(
                f'{operation} API 정확 조회 응답의 공고 키가 달라요.'
            )


def request_json(
    *,
    base_url: str,
    operation: str,
    params: dict[str, Any],
    client: httpx.Client,
    api_budget: DailyApiCallBudget | None = None,
) -> dict[str, Any]:
    url = f'{base_url}/{operation}'
    api_key = get_api_key()
    safe_params = {
        key: value
        for key, value in params.items()
        if key.casefold().replace('_', '').replace('-', '') not in {
            'servicekey',
            'apikey',
        }
    }
    budget = api_budget or get_api_budget()
    reservation = budget.reserve(base_url=base_url, operation=operation)

    try:
        response = client.get(
            url,
            params={
                'ServiceKey': api_key,
                'type': 'json',
                **safe_params,
            },
        )
    except httpx.HTTPError as exc:
        raise ApiRequestError(
            f'{operation} 요청 실패 ({type(exc).__name__}) [API_DIAGNOSTIC category=transient]'
        ) from None

    if response.status_code == 429:
        reason = f'HTTP 429 ({operation})'
        budget.mark_rate_limited(reservation, reason)
        waited = backoff_after_rate_limit(response.headers.get('Retry-After'))
        raise ApiRateLimitError(
            f'{reason}: {waited}초 백오프 후 오늘 호출을 중단해요. ' + diagnostic_message(response, operation)
        )

    if not 200 <= response.status_code < 300:
        raise ApiRequestError(
            f'{operation} 요청 실패 (HTTP {response.status_code}) ' + diagnostic_message(response, operation)
        )

    try:
        data = response.json()
    except (ValueError, TypeError) as exc:
        if response_diagnostic(response, operation)['category'] == 'quota':
            budget.mark_rate_limited(reservation, f'API quota ({operation})')
            backoff_after_rate_limit(response.headers.get('Retry-After'))
            raise ApiRateLimitError(diagnostic_message(response, operation)) from None
        raise ApiRequestError(f'{operation} 응답 JSON을 읽을 수 없어요. ' + diagnostic_message(response, operation, malformed=True)) from None

    if not isinstance(data, dict):
        raise ApiRequestError(f'{operation} 응답 형식이 올바르지 않아요. ' + diagnostic_message(response, operation))
    response_data = data.get('response')
    header = (
        response_data.get('header')
        if isinstance(response_data, dict)
        else None
    )
    if not isinstance(header, dict) or 'resultCode' not in header:
        record = response_diagnostic(response, operation)
        if record['error_code']:
            # 조달청 오류 봉투(nkoneps.com.response.ResponseError 등)는 표준 header 없이
            # 오류 코드를 준다. '형식 오류'로 뭉뚱그리지 않고 코드와 의미를 남긴다.
            if record['category'] == 'quota':
                reason = f'API 한도 초과 ({operation})'
                budget.mark_rate_limited(reservation, reason)
                waited = backoff_after_rate_limit(response.headers.get('Retry-After'))
                raise ApiRateLimitError(
                    f'{operation} API 한도 초과: {reason} '
                    f'({waited}초 백오프 후 오늘 호출을 중단해요.) ' + diagnostic_message(response, operation)
                )
            raise ApiRequestError(
                f'{operation} API 응답 오류 ({record["error_code"]} {record["error_label"]}) '
                + diagnostic_message(response, operation)
            )
        # HTTP 200이어도 프록시/장애 페이지나 잘린 JSON이면 빈 수집으로
        # 인정하지 않는다. 공공데이터 표준 성공 응답의 header가 필수다.
        raise ApiRequestError(
            f'{operation} API 응답 형식 오류 (resultCode 없음) ' + diagnostic_message(response, operation)
        )

    limited, result_message = response_has_rate_limit(data)
    if limited:
        reason = f'API 한도 초과 ({operation})'
        budget.mark_rate_limited(reservation, reason)
        waited = backoff_after_rate_limit(response.headers.get('Retry-After'))
        raise ApiRateLimitError(
            f'{operation} API 한도 초과: {reason} '
            f'({waited}초 백오프 후 오늘 호출을 중단해요.) ' + diagnostic_message(response, operation)
        )

    result_code, result_message = response_error_details(data)
    # 키가 존재한다는 것만으로는 성공이 아니다. 장애 응답에서 null/빈 문자열이
    # 내려와도 0건 수집으로 굳지 않게, 정규화한 값이 0/00일 때만 성공시킨다.
    if result_code not in {'0', '00'}:
        raise ApiRequestError(
            f'{operation} API 응답 오류 ({response_diagnostic(response, operation)["error_code"] or "미확인 resultCode"}) ' + diagnostic_message(response, operation)
        )
    return data


def fetch_paged_items(
    *,
    base_url: str,
    operation: str,
    params: dict[str, Any],
    callback=None,
    page_callback=None,
    limit: int | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    start_page: int = 1,
    initial_items: list[dict[str, Any]] | None = None,
    initial_total_count: int = 0,
) -> list[dict[str, Any]]:
    items = list(initial_items or [])
    page_no = max(start_page, 1)
    try:
        normalized_initial_total = int(initial_total_count)
    except (TypeError, ValueError, OverflowError):
        raise ApiRequestError(
            f'{operation} API 재개 상태의 전체 건수가 올바르지 않아요.'
        ) from None
    if normalized_initial_total < 0 or (
        normalized_initial_total
        and normalized_initial_total < len(items)
    ):
        raise ApiRequestError(
            f'{operation} API 재개 상태의 전체 건수가 올바르지 않아요.'
        )
    total_count = normalized_initial_total

    if limit and len(items) >= limit:
        return items[:limit]

    with httpx.Client(timeout=30.0) as client:
        while True:
            data = request_json(
                base_url=base_url,
                operation=operation,
                params={
                    **params,
                    'numOfRows': page_size,
                    'pageNo': page_no,
                },
                client=client,
            )
            page_items = extract_items(data)
            page_total_count = get_total_count(data)
            if page_items and page_total_count <= 0:
                raise ApiRequestError(
                    f'{operation} API 응답 형식 오류 '
                    '(items가 있지만 totalCount가 없거나 0이에요.)'
                )
            total_count = max(total_count, page_total_count)
            if not page_items:
                if items and page_no > 1 and total_count <= 0:
                    raise ApiRequestError(
                        f'{operation} API 재개 응답의 전체 건수를 '
                        '확인할 수 없어요.'
                    )
                if total_count > len(items):
                    raise ApiRequestError(
                        f'{operation} API 응답이 전체 건수보다 먼저 끝났어요 '
                        f'({len(items)}/{total_count}).'
                    )
                break

            items.extend(page_items)
            if len(items) > total_count:
                raise ApiRequestError(
                    f'{operation} API 응답 건수가 전체 건수보다 많아요 '
                    f'({len(items)}/{total_count}).'
                )
            if page_callback:
                page_callback(page_no, page_items, len(items), total_count)
            if callback:
                callback(page_no, len(items), total_count)

            if limit and len(items) >= limit:
                return items[:limit]
            if len(items) >= total_count:
                break

            page_no += 1
            time.sleep(REQUEST_DELAY)

    return items


def fetch_construction_notices(
    *,
    start_datetime: str,
    end_datetime: str,
    limit: int | None = None,
    callback=None,
    server_filters: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    extra = {k: v for k, v in (server_filters or {}).items() if v}
    return fetch_paged_items(
        base_url=BID_INFO_BASE,
        operation='getBidPblancListInfoCnstwkPPSSrch',
        params={
            'inqryDiv': '1',
            'inqryBgnDt': start_datetime,
            'inqryEndDt': end_datetime,
            **extra,
        },
        limit=limit,
        callback=callback,
    )


def fetch_construction_successful_bids(
    *,
    start_datetime: str,
    end_datetime: str,
    limit: int | None = None,
    callback=None,
    page_callback=None,
    page_size: int = DEFAULT_PAGE_SIZE,
    start_page: int = 1,
    initial_items: list[dict[str, Any]] | None = None,
    initial_total_count: int = 0,
    server_filters: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    extra = {k: v for k, v in (server_filters or {}).items() if v}
    return fetch_paged_items(
        base_url=AWARD_INFO_BASE,
        operation='getScsbidListSttusCnstwkPPSSrch',
        params={
            'inqryDiv': '1',
            'inqryBgnDt': start_datetime,
            'inqryEndDt': end_datetime,
            **extra,
        },
        limit=limit,
        callback=callback,
        page_callback=page_callback,
        page_size=page_size,
        start_page=start_page,
        initial_items=initial_items,
        initial_total_count=initial_total_count,
    )


def fetch_construction_notices_by_no(
    bid_ntce_no: str,
    bid_ntce_ord: str = '',
    server_filters: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """공고번호 지정 조회 (inqryDiv=2). Pipeline 2b 자가복구용.

    BidAnnouncement에 없는 공고를 공고번호로 보조 조회할 때 사용한다.
    이 operation은 공식 스키마상 ``bidNtceOrd``와 업종 필터를 받지
    않는다. 공고번호로 전체 page를 받은 후 호출부가 차수를 정확히
    맞춘다. 두 인자는 기존 호출부 호환성을 위해서만 남긴다.
    """
    del bid_ntce_ord, server_filters
    return fetch_paged_items(
        base_url=BID_INFO_BASE,
        operation='getBidPblancListInfoCnstwk',
        params={
            'inqryDiv': '2',
            'bidNtceNo': bid_ntce_no,
        },
    )


def fetch_notice_license_limits(
    bid_ntce_no: str,
    bid_ntce_ord: str,
) -> list[dict[str, Any]]:
    """면허제한 전용 API에서 공고번호+차수를 정확 조회한다."""
    return fetch_paged_items(
        base_url=BID_INFO_BASE,
        operation='getBidPblancListInfoLicenseLimit',
        params={
            'inqryDiv': '2',
            'bidNtceNo': bid_ntce_no,
            'bidNtceOrd': bid_ntce_ord,
        },
    )


def fetch_construction_a_value(
    bid_ntce_no: str,
    bid_ntce_ord: str,
) -> dict[str, Any] | None:
    items = fetch_paged_items(
        base_url=BID_INFO_BASE,
        operation='getBidPblancListBidPrceCalclAInfo',
        params={
            'inqryDiv': '2',
            'bidNtceNo': bid_ntce_no,
        },
        page_size=5,
    )
    # 공식 요청 스키마에는 bidNtceOrd가 없다. 공고번호로 받은 모든
    # 차수 중 목표 차수를 로컬에서 고르되, 다른 공고번호가 섞인 응답은
    # 필터 무시/장애로 보고 계속 실패시킨다.
    validate_exact_key_items(
        items,
        operation='getBidPblancListBidPrceCalclAInfo',
        bid_ntce_no=bid_ntce_no,
        bid_ntce_ord=None,
    )
    if not items:
        return None
    if bid_ntce_ord:
        for item in items:
            if str(item.get('bidNtceOrd') or '') == str(bid_ntce_ord):
                return item
        return None
    return items[0]


def fetch_construction_base_amount(
    bid_ntce_no: str,
    bid_ntce_ord: str,
) -> dict[str, Any] | None:
    items = fetch_paged_items(
        base_url=BID_INFO_BASE,
        operation='getBidPblancListInfoCnstwkBsisAmount',
        params={
            'inqryDiv': '2',
            'bidNtceNo': bid_ntce_no,
        },
        page_size=5,
    )
    validate_exact_key_items(
        items,
        operation='getBidPblancListInfoCnstwkBsisAmount',
        bid_ntce_no=bid_ntce_no,
        bid_ntce_ord=None,
    )
    if not items:
        return None
    if bid_ntce_ord:
        for item in items:
            if str(item.get('bidNtceOrd') or '') == str(bid_ntce_ord):
                return item
        return None
    return items[0]


def fetch_construction_prelim_prices(
    bid_ntce_no: str,
    bid_ntce_ord: str,
) -> list[dict[str, Any]]:
    items = fetch_paged_items(
        base_url=AWARD_INFO_BASE,
        operation='getOpengResultListInfoCnstwkPreparPcDetail',
        params={
            'inqryDiv': '2',
            'bidNtceNo': bid_ntce_no,
            'bidNtceOrd': bid_ntce_ord,
        },
        page_size=20,
    )
    validate_exact_key_items(
        items,
        operation='getOpengResultListInfoCnstwkPreparPcDetail',
        bid_ntce_no=bid_ntce_no,
        bid_ntce_ord=bid_ntce_ord,
    )
    return items


def fetch_construction_contracts(
    *,
    start_date: str,
    end_date: str,
    limit: int | None = None,
    callback=None,
    page_callback=None,
    page_size: int = DEFAULT_PAGE_SIZE,
    start_page: int = 1,
    initial_items: list[dict[str, Any]] | None = None,
    initial_total_count: int = 0,
) -> list[dict[str, Any]]:
    return fetch_paged_items(
        base_url=GENERIC_BASE,
        operation='getDataSetOpnStdCntrctInfo',
        params={
            'inqryDiv': '1',
            'cntrctCnclsBgnDate': start_date,
            'cntrctCnclsEndDate': end_date,
        },
        limit=limit,
        callback=callback,
        page_callback=page_callback,
        page_size=page_size,
        start_page=start_page,
        initial_items=initial_items,
        initial_total_count=initial_total_count,
    )

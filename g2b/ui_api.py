from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from django.conf import settings
from django.db.models import Exists, OuterRef, Q
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from g2b.models import (
    BidAnnouncement,
    BidApiAValue,
    BidApiCollectionLog,
    BidApiPrelimPrice,
    BidContract,
)
from g2b.services.ai_report import ReportInput, generate_report
from g2b.services.bid_engine import (
    ExclusionStatus,
    TableType,
    WorkType,
    calc_price_score,
    check_net_cost_exclusion,
    get_floor_rate,
    select_table,
)
from g2b.services.market_policy import get_market_policy
from g2b.services.net_cost_estimator import estimate_net_construction_cost
from g2b.services.prebid_recommend import prebid_recommend
from g2b.services.report_stats import get_similar_bid_stats
from g2b.services.g2b_construction_sync import (
    industry_text_matches_service,
)


@dataclass
class NoticeBundle:
    announcement: BidAnnouncement
    contract: BidContract | None
    a_value_total: int
    base_amount: int
    estimated_price: int
    a_value_source: str = 'missing'       # 'confirmed' | 'missing'
    base_amount_source: str = 'missing'   # 'confirmed' | 'missing'


SUPPORTED_PRESUME_PRICE_LIMIT = 10_000_000_000


@ensure_csrf_cookie
def frontend_app(request):
    return render(request, 'frontend/app.html')


def _parse_int(value: Any, default: int = 0) -> int:
    if value in (None, ''):
        return default
    try:
        return int(str(value).replace(',', '').strip())
    except (TypeError, ValueError):
        return default


def _parse_decimal(value: Any, default: Decimal = Decimal('0')) -> Decimal:
    if value in (None, ''):
        return default
    try:
        return Decimal(str(value).replace(',', '').strip())
    except (InvalidOperation, ValueError, TypeError):
        return default


def _format_currency(amount: int | None) -> str:
    if amount is None:
        return '-'
    return f'₩ {amount:,}'


def _format_plain_currency(amount: int | None) -> str:
    if amount is None:
        return '-'
    return f'{amount:,}원'


def _format_percent(value: float | Decimal | None, digits: int = 3) -> str:
    if value is None:
        return '-'
    return f'{float(value):.{digits}f}%'


def _format_compact_date(value: str | None) -> str:
    if not value:
        return '-'
    digits = ''.join(ch for ch in value if ch.isdigit())
    if len(digits) == 8:
        return f'{digits[0:4]}.{digits[4:6]}.{digits[6:8]}'
    return value


def _format_datetime(value) -> str:
    if not value:
        return '-'
    try:
        return timezone.localtime(value).strftime('%Y.%m.%d %H:%M')
    except Exception:
        return str(value)


def _build_agency_label(ntce_org: str, demand_org: str, fallback: str = '') -> str:
    """공고기관 (발주기관) 형태로 합침. 같으면 하나만 표시."""
    ntce = ntce_org.strip()
    demand = demand_org.strip()
    if ntce and demand and ntce != demand:
        return f'{ntce} | {demand}'
    return ntce or demand or fallback or '기관 정보 없음'


def _first_text(*values: str) -> str:
    for value in values:
        if value and value.strip():
            return value.strip()
    return '-'


def _infer_work_type(announcement: BidAnnouncement | None, requested: str | None = None) -> WorkType:
    if requested == 'specialty':
        return WorkType.SPECIALTY
    if requested == 'construction':
        return WorkType.CONSTRUCTION
    if not announcement:
        return WorkType.CONSTRUCTION

    text = ' '.join(
        filter(
            None,
            [
                announcement.license_limit_list,
                announcement.bid_ntce_nm,
            ],
        )
    )
    specialty_keywords = ('전기', '통신', '소방', '국가유산', '문화재', '전문공사')
    if any(keyword in text for keyword in specialty_keywords):
        return WorkType.SPECIALTY
    return WorkType.CONSTRUCTION


def _variance_label(similar_stats: dict) -> str:
    # bid_rate는 % 단위(예: 90.12) → p90-p10 폭도 %p 단위로 판정
    width = float(similar_stats.get('p90_rate', 0) or 0) - float(similar_stats.get('p10_rate', 0) or 0)
    if width <= 2.0:
        return '낮음'
    if width <= 4.0:
        return '보통'
    return '높음'


def _competition_label(similar_stats: dict) -> str:
    bidder_cnt = float(similar_stats.get('avg_bidder_cnt', 0) or 0)
    if bidder_cnt < 20:
        return '낮음'
    if bidder_cnt < 50:
        return '보통'
    return '높음'


def _eligible_contract_queryset():
    confirmed_scope = BidAnnouncement.objects.filter(
        bid_ntce_no=OuterRef('bid_ntce_no'),
        bid_ntce_ord=OuterRef('bid_ntce_ord'),
        service_scope_confirmed=True,
    )
    return (
        BidContract.objects.filter(
            procurement_type='공사',
            win_method__icontains='적격',
            presume_price__gt=0,
            presume_price__lt=SUPPORTED_PRESUME_PRICE_LIMIT,
        )
        .exclude(bid_ntce_nm='')
        .annotate(has_confirmed_service_scope=Exists(confirmed_scope))
        .filter(
            Q(has_confirmed_service_scope=True)
            | (
                Q(license_limit_list__icontains='건축공사업')
                & (
                    ~Q(license_limit_list__icontains='실내건축공사업')
                    | Q(license_limit_list__icontains='건축공사업(0002)')
                    | Q(license_limit_list__icontains='건축공사업/0002')
                )
            )
        )
    )


REGION_SHORT_TO_FULL = {
    '서울': '서울특별시', '부산': '부산광역시', '대구': '대구광역시',
    '인천': '인천광역시', '광주': '광주광역시', '대전': '대전광역시',
    '울산': '울산광역시', '세종': '세종특별자치시', '경기': '경기도',
    '강원': '강원', '충북': '충청북도', '충남': '충청남도',
    '전북': '전북특별자치도', '전남': '전라남도', '경북': '경상북도',
    '경남': '경상남도', '제주': '제주특별자치도',
}


def _apply_notice_search_filters(contract_qs, query: str = '', region: str = ''):
    if query:
        contract_qs = contract_qs.filter(
            Q(bid_ntce_no__icontains=query)
            | Q(bid_ntce_nm__icontains=query)
            | Q(license_limit_list__icontains=query)
            | Q(restrict_area_list__icontains=query)
            | Q(demand_org__icontains=query)
            | Q(ntce_org__icontains=query)
        )

    if region:
        full_region = REGION_SHORT_TO_FULL.get(region, region)
        contract_qs = contract_qs.filter(
            Q(demand_org_area__icontains=full_region)
            | Q(restrict_area_list__icontains=full_region)
        )

    return contract_qs


def _eligible_announcement_queryset():
    eligible_contracts = _eligible_contract_queryset().filter(
        bid_ntce_no=OuterRef('bid_ntce_no'),
        bid_ntce_ord=OuterRef('bid_ntce_ord'),
    )
    return (
        BidAnnouncement.objects.exclude(bid_ntce_nm='')
        .annotate(has_eligible_contract=Exists(eligible_contracts))
        .filter(has_eligible_contract=True)
    )


def _eligible_collection_log_queryset():
    eligible_contracts = _eligible_contract_queryset().filter(
        bid_ntce_no=OuterRef('bid_ntce_no'),
        bid_ntce_ord=OuterRef('bid_ntce_ord'),
    )
    return (
        BidApiCollectionLog.objects.annotate(
            has_eligible_contract=Exists(eligible_contracts)
        )
        .filter(has_eligible_contract=True)
    )


def _is_supported_bundle(bundle: NoticeBundle) -> bool:
    contract = bundle.contract
    if not contract:
        return False
    if contract.procurement_type != '공사':
        return False
    if '적격' not in (contract.win_method or ''):
        return False
    scope_confirmed = bool(
        bundle.announcement.service_scope_confirmed
    )
    license_matches = industry_text_matches_service(
        contract.license_limit_list,
        '건축공사업',
    )
    if not scope_confirmed and not license_matches:
        return False
    if (
        bundle.estimated_price <= 0
        or bundle.estimated_price >= SUPPORTED_PRESUME_PRICE_LIMIT
    ):
        return False
    table_type = select_table(bundle.estimated_price, _infer_work_type(bundle.announcement))
    return table_type != TableType.OUT_OF_SCOPE


def _ensure_supported_bundle(bundle: NoticeBundle) -> NoticeBundle:
    if not _is_supported_bundle(bundle):
        raise Http404('건설공사 적격심사 대상 공고만 지원합니다.')
    return bundle


def _lookup_notice_bundle(bid_ntce_no: str, bid_ntce_ord: str | None = None) -> NoticeBundle:
    announcement = (
        BidAnnouncement.objects.filter(
            bid_ntce_no=bid_ntce_no,
            **({'bid_ntce_ord': bid_ntce_ord} if bid_ntce_ord else {}),
        )
        .order_by('-bid_ntce_ord')
        .first()
    )
    if not announcement:
        raise Http404(f'공고번호 {bid_ntce_no}을 찾을 수 없습니다.')

    contract = (
        BidContract.objects.filter(
            bid_ntce_no=announcement.bid_ntce_no,
            bid_ntce_ord=announcement.bid_ntce_ord,
        )
        .order_by('-created_at')
        .first()
    )
    a_value = BidApiAValue.objects.filter(
        bid_ntce_no=announcement.bid_ntce_no,
        bid_ntce_ord=announcement.bid_ntce_ord,
    ).first()
    prelim = BidApiPrelimPrice.objects.filter(
        bid_ntce_no=announcement.bid_ntce_no,
        bid_ntce_ord=announcement.bid_ntce_ord,
    ).first()

    a_value_total = 0
    if a_value:
        a_value_total = (
            a_value.national_pension
            + a_value.health_insurance
            + a_value.retirement_mutual_aid
            + a_value.long_term_care
            + a_value.occupational_safety
            + a_value.safety_management
            + a_value.quality_management
        )

    # Canonical source: record existence (NOT BidAnnouncement.a_value_status)
    # status 필드는 배치 메타데이터이며, 추천 판정에 사용하지 않음
    a_value_source = 'confirmed' if a_value else 'missing'
    base_amount_source = 'confirmed' if prelim else 'missing'

    estimated_price = announcement.presume_price or (contract.presume_price if contract else 0) or 0
    base_amount = prelim.base_amount if prelim and prelim.base_amount else estimated_price

    return NoticeBundle(
        announcement=announcement,
        contract=contract,
        a_value_total=a_value_total,
        base_amount=base_amount,
        estimated_price=estimated_price,
        a_value_source=a_value_source,
        base_amount_source=base_amount_source,
    )


def _serialize_notice_summary(bundle: NoticeBundle) -> dict[str, str]:
    announcement = bundle.announcement
    contract = bundle.contract
    return {
        'id': announcement.bid_ntce_no,
        'title': _first_text(announcement.bid_ntce_nm, '공고명 없음'),
        'agency': _build_agency_label(
            contract.ntce_org if contract else '',
            contract.demand_org if contract else '',
            announcement.ntce_dept,
        ),
        'deadline': _format_compact_date(contract.openg_date if contract else ''),
        'estimate': _format_currency(bundle.estimated_price),
        'sector': _first_text(
            (contract.license_limit_list if contract else '').split(',')[0],
            announcement.license_limit_list.split(',')[0],
            '일반',
        ),
        'region': _first_text(
            contract.demand_org_area if contract else '',
            announcement.site_area,
            announcement.restrict_area_list.split(',')[0],
            '전국',
        ),
    }


def _strategy_cards(result, bundle: NoticeBundle, similar_stats: dict) -> list[dict[str, Any]]:
    def bid_rate(amount: int) -> str:
        denominator = bundle.base_amount - bundle.a_value_total
        if denominator <= 0:
            return '-'
        rate = (amount - bundle.a_value_total) / denominator * 100
        return f'{rate:.3f}%'

    variance = _variance_label(similar_stats)
    competition = _competition_label(similar_stats)

    # base 카드 문구: 시장 반영 여부에 따라 정직하게 분기
    if result.market_based:
        base_reason = f'유사 공고 세그먼트({result.market_segment}) 중앙 투찰률을 반영한 기본안입니다.'
        base_expected_range = '시장 중앙값 기반'
    else:
        base_reason = '가격점수 만점 구간(90%) 기준의 계산식 기본안입니다.'
        base_expected_range = '90% 고정'

    return [
        {
            'key': 'safe',
            'label': '안정형 Safe',
            'rate': bid_rate(result.safe_bid),
            'risk': '매우 낮음',
            'desc': '하한율 여유를 우선 확보하는 보수적 전략입니다.',
            'reason': '하한율 미달 위험을 가장 낮게 유지할 수 있습니다.',
            'expectedRange': '보수 구간',
            'summary': [
                '하한율 방어를 먼저 보는 상황에서 가장 안정적인 안입니다.',
                f'최근 유사 공고의 투찰률 분산은 {variance}입니다.',
                '첫 보고안이나 내부 검토 초안으로 사용하기 좋습니다.',
            ],
            'amount': _format_currency(result.safe_bid),
        },
        {
            'key': 'base',
            'label': '균형형 Base',
            'rate': bid_rate(result.optimal_bid),
            'risk': '낮음',
            'desc': '안정성과 기대값의 균형이 가장 좋은 기본 전략입니다.',
            'reason': base_reason,
            'expectedRange': base_expected_range,
            'summary': [
                '기본 추천안으로 설명하기 가장 쉬운 카드입니다.',
                f'최근 유사 공고의 경쟁 강도는 {competition}입니다.',
                '실무자가 기본안과 비교안을 함께 보고 판단하기에 적합합니다.',
            ],
            'amount': _format_currency(result.optimal_bid),
        },
        {
            'key': 'aggressive',
            'label': '적극형 Aggressive',
            'rate': bid_rate(result.aggressive_bid),
            'risk': '보통',
            'desc': '상대적으로 높은 기대값을 검토하는 비교 전략입니다.',
            'reason': '기본안보다 공격적인 선택지를 비교하기 위한 카드입니다.',
            'expectedRange': '상단 구간',
            'summary': [
                '기대값을 더 높게 보고 싶을 때 비교안으로 활용할 수 있습니다.',
                '다만 변동성까지 같이 커지므로 기본안보다 설명력이 떨어질 수 있습니다.',
                '최종 제출 전에는 하한율과 내부 허용 리스크를 다시 확인해야 합니다.',
            ],
            'amount': _format_currency(result.aggressive_bid),
        },
    ]


def _build_recommendation_payload(bundle: NoticeBundle) -> dict[str, Any]:
    if bundle.estimated_price <= 0:
        raise Http404('추정가격이 없는 공고는 추천 결과를 계산할 수 없습니다.')

    work_type = _infer_work_type(bundle.announcement)
    table_type = select_table(bundle.estimated_price, work_type)
    if table_type == TableType.OUT_OF_SCOPE:
        raise Http404('적격심사 대상 외 공고입니다.')

    # A값/기초금액 공식 확정 여부 판정
    exact_inputs_ready = (
        bundle.a_value_source == 'confirmed'
        and bundle.base_amount_source == 'confirmed'
    )

    if not exact_inputs_ready:
        if bundle.a_value_source == 'missing' and bundle.base_amount_source == 'missing':
            pending_reason = 'both'
        elif bundle.a_value_source == 'missing':
            pending_reason = 'a_value'
        else:
            pending_reason = 'base_amount'

        return {
            'notice': {
                **_serialize_notice_summary(bundle),
                'noticeNo': bundle.announcement.bid_ntce_no,
            },
            'isExact': False,
            'canRecommend': False,
            'warningMessage': 'A값 또는 기초금액이 아직 공개되지 않아 정확한 추천이 불가능합니다.',
            'pendingReason': pending_reason,
            'warnings': [],
            'status': {
                'analysisStatus': 'A값 미확인',
                'updatedAt': _format_datetime(bundle.announcement.created_at),
                'reportVersion': '',
            },
            'strategies': [],
            'judgement': {},
            'similar': {'applied': False},
            'floorRate': '-',
            'floorBid': '-',
            'band': {},
            'tableLabel': '',
            'estimatedPrice': bundle.estimated_price,
            'aValueTotal': bundle.a_value_total,
            'baseAmountValue': bundle.base_amount,
            'floorRateBidValue': 0,
        }

    # 설명회 advisory warning (hard block 아님)
    warnings = []
    if getattr(bundle.announcement, 'briefing_yn', '') == 'Y':
        warnings.append({
            'type': 'briefing',
            'message': '현장설명회 실시 공고입니다. 참가 여부를 확인하세요.',
            'severity': 'info',
        })

    # 순공사원가 98% 체크 (추정값 기반)
    net_cost_info = estimate_net_construction_cost(bundle.base_amount)

    # 유사 공고 통계를 먼저 조회 (시장 정책의 경쟁강도 입력으로 사용)
    similar_stats = get_similar_bid_stats(bundle.estimated_price)

    # 시장 세그먼트 정책 (플래그 활성 시에만; 게이트 미통과 시 None → 기존 90% 기본)
    market_policy = None
    if settings.MARKET_RECOMMEND_ENABLED:
        market_policy = get_market_policy(
            table_type,
            similar_stats.get('avg_bidder_cnt') or None,
            bundle.estimated_price,
        )

    if market_policy is not None:
        recommendation = prebid_recommend(
            base_amount=bundle.base_amount,
            a_value=bundle.a_value_total,
            table_type=table_type,
            presume_price=bundle.estimated_price,
            market_center=market_policy.center,
            market_segment=market_policy.segment_id,
        )
    else:
        recommendation = prebid_recommend(
            base_amount=bundle.base_amount,
            a_value=bundle.a_value_total,
            table_type=table_type,
            presume_price=bundle.estimated_price,
        )
    strategies = _strategy_cards(recommendation, bundle, similar_stats)
    base_strategy = next(item for item in strategies if item['key'] == 'base')

    # 추천 투찰가(기준안)가 순공사원가 98% 기준을 통과하는지 확인
    net_cost_threshold = net_cost_info['threshold_98']
    base_bid_amount = recommendation.floor_rate_bid  # 하한가를 기준으로 체크 (보수적)
    net_cost_pass = base_bid_amount >= net_cost_threshold

    if not net_cost_pass:
        warnings.append({
            'type': 'net_cost',
            'message': (
                f'추천 투찰가가 순공사원가 98% 기준({_format_plain_currency(net_cost_threshold)})에 '
                '미달할 수 있습니다. 실제 순공사원가를 확인하세요.'
            ),
            'severity': 'warning',
        })

    return {
        'notice': {
            **_serialize_notice_summary(bundle),
            'noticeNo': bundle.announcement.bid_ntce_no,
        },
        'isExact': True,
        'canRecommend': True,
        'warningMessage': None,
        'pendingReason': None,
        'warnings': warnings,
        'strategies': strategies,
        'judgement': {
            'baseAmount': _format_currency(bundle.base_amount),
            'aValue': _format_currency(bundle.a_value_total),
            'priceScore': f'{recommendation.optimal_score:.2f}',
            'passResult': '통과 PASS' if recommendation.floor_rate_pass else '미달 FAIL',
            'selectedRate': base_strategy['rate'],
            'netCostThreshold': _format_plain_currency(net_cost_threshold),
            'netCostPass': net_cost_pass,
            'netCostEstimated': net_cost_info['is_estimated'],
            'marketApplied': recommendation.market_based,
            'marketSegment': recommendation.market_segment,
            'marketCenter': (
                f'{recommendation.market_center:.2f}%'
                if recommendation.market_center is not None
                else '-'
            ),
        },
        'similar': {
            'applied': recommendation.market_based,
            'count': f"{similar_stats.get('count', 0):,}건",
            'median': _format_percent(similar_stats.get('p50_rate', 0), 3),
            'variance': _variance_label(similar_stats),
            'competition': _competition_label(similar_stats),
        },
        'status': {
            'analysisStatus': '완료',
            'updatedAt': _format_datetime(bundle.announcement.created_at),
            'reportVersion': '',
        },
        'floorRate': _format_percent(recommendation.floor_rate, 3),
        'floorBid': _format_currency(recommendation.floor_rate_bid),
        'band': {
            'low': _format_currency(recommendation.band_low),
            'high': _format_currency(recommendation.band_high),
            'halfWidth': f'±{recommendation.band_half_width:.2f}%p',
        },
        'tableLabel': recommendation.table_label,
        'estimatedPrice': bundle.estimated_price,
        'aValueTotal': bundle.a_value_total,
        'baseAmountValue': bundle.base_amount,
        'floorRateBidValue': recommendation.floor_rate_bid,
    }


def _build_report_blocks(report) -> list[dict[str, Any]]:
    return [
        {
            'title': '핵심 판단',
            'body': report.summary,
            'bullets': report.evidence or ['근거 데이터가 충분하지 않습니다.'],
        },
        {
            'title': '추천 전략',
            'body': report.strategy,
            'bullets': report.action_items or ['실행 항목이 없습니다.'],
        },
        {
            'title': '리스크 포인트',
            'body': '최종 제출 전 확인해야 하는 리스크 항목입니다.',
            'bullets': report.risk_factors or ['확인된 리스크가 없습니다.'],
        },
    ]


@require_GET
def api_dashboard(request):
    today = timezone.localdate().strftime('%Y%m%d')
    display_contracts = _eligible_contract_queryset().filter(openg_date=today).order_by(
        'openg_date', 'bid_ntce_no', 'contract_no'
    )
    notice_rows = []
    seen_notice_numbers: set[str] = set()
    for contract in display_contracts:
        if contract.bid_ntce_no in seen_notice_numbers:
            continue
        seen_notice_numbers.add(contract.bid_ntce_no)
        bundle = _lookup_notice_bundle(contract.bid_ntce_no, contract.bid_ntce_ord)
        notice_rows.append(_serialize_notice_summary(bundle))
        if len(notice_rows) >= 4:
            break

    eligible_logs = _eligible_collection_log_queryset()
    collection_total = eligible_logs.count()
    collection_ok = eligible_logs.filter(
        a_value_status='ok',
        prelim_status='ok',
    ).count()
    collection_error = eligible_logs.filter(
        Q(a_value_status='error') | Q(prelim_status='error')
    ).count()
    completion_rate = (collection_ok / collection_total * 100) if collection_total else 0
    today_visible_total = display_contracts.values('bid_ntce_no').distinct().count()
    eligible_notice_total = _eligible_contract_queryset().values('bid_ntce_no').distinct().count()

    response = {
        'metrics': [
            {'label': '오늘 개찰 건설공고', 'value': f'{today_visible_total:,}건', 'tone': 'accent', 'helper': f'화면 표시 {len(notice_rows)}건'},
            {'label': '추천 가능 공고', 'value': f'{collection_ok:,}건', 'helper': '건설공사 적격심사 기준'},
            {'label': '분석 준비율', 'value': f'{completion_rate:.1f}%', 'tone': 'success', 'helper': '수집 로그 기준'},
            {'label': '건설 적격 공고', 'value': f'{eligible_notice_total:,}건', 'helper': '100억 미만 기준'},
        ],
        'todayNotices': notice_rows,
        'checklist': [
            {'label': '오늘 개찰 건설공고', 'value': f'{today_visible_total:,}건'},
            {'label': '화면 표시 공고', 'value': f'{len(notice_rows):,}건'},
            {'label': '수집 오류 건수', 'value': f'{collection_error:,}건'},
        ],
        'memos': [],
        'weeklyStats': [],
    }
    return JsonResponse(response)


@require_GET
def api_notice_search(request):
    query = request.GET.get('query', '').strip()
    region = request.GET.get('region', '').strip()
    contract_qs = _apply_notice_search_filters(
        _eligible_contract_queryset().order_by('-created_at'),
        query=query,
        region=region,
    )

    seen = set()
    results = []
    for contract in contract_qs[:24]:
        if contract.bid_ntce_no in seen:
            continue
        seen.add(contract.bid_ntce_no)
        try:
            bundle = _lookup_notice_bundle(contract.bid_ntce_no, contract.bid_ntce_ord)
        except Http404:
            continue
        results.append(_serialize_notice_summary(bundle))
        if len(results) >= 12:
            break

    recent = []
    for contract in contract_qs[:3]:
        recent.append({
            'label': contract.bid_ntce_no,
            'value': _format_datetime(contract.created_at),
        })

    response = {
        'query': query,
        'region': region,
        'count': len(results),
        'results': results,
        'recent': recent,
        'sourceStatus': [],
    }
    return JsonResponse(response)


@require_GET
def api_recommendation_result(request):
    bid_ntce_no = request.GET.get('bid_ntce_no', '').strip()
    if not bid_ntce_no:
        latest = _eligible_announcement_queryset().order_by('-created_at').first()
        if not latest:
            return JsonResponse({'error': '추천 가능한 공고가 없습니다.'}, status=404)
        bundle = _lookup_notice_bundle(latest.bid_ntce_no, latest.bid_ntce_ord)
    else:
        bundle = _lookup_notice_bundle(bid_ntce_no)

    _ensure_supported_bundle(bundle)
    return JsonResponse(_build_recommendation_payload(bundle))


@require_POST
def api_price_calculator(request):
    payload = json.loads(request.body.decode('utf-8') or '{}')
    bid_ntce_no = str(payload.get('noticeNo', '')).strip()
    bundle = _lookup_notice_bundle(bid_ntce_no) if bid_ntce_no else None
    if bundle and not _is_supported_bundle(bundle):
        return JsonResponse({'error': '건설공사 적격심사 대상 공고만 지원합니다.'}, status=400)

    estimated_price = _parse_int(payload.get('estimatedPrice')) or (bundle.estimated_price if bundle else 0)
    bid_rate = _parse_decimal(payload.get('bidRate'), Decimal('0'))
    work_type = _infer_work_type(bundle.announcement if bundle else None, str(payload.get('workType', '')).strip() or None)
    net_cost = _parse_int(payload.get('netConstructionCost'))

    # A값 결정 (4분기 규칙)
    if 'aValue' in payload and payload['aValue'] not in (None, ''):
        a_value = _parse_int(payload['aValue'])
        a_source = 'user_input'
    elif 'aValue' in payload:
        # key 존재하지만 null/빈값 — unresolved
        a_value = 0
        a_source = 'missing'
    elif bundle:
        a_value = bundle.a_value_total
        a_source = bundle.a_value_source
    else:
        a_value = 0
        a_source = 'missing'

    # 기초금액 결정 (동일 패턴)
    if 'baseAmount' in payload and payload['baseAmount'] not in (None, ''):
        base_amount = _parse_int(payload['baseAmount'])
        base_source = 'user_input'
    elif 'baseAmount' in payload:
        base_amount = 0
        base_source = 'missing'
    elif bundle:
        base_amount = bundle.base_amount
        base_source = bundle.base_amount_source
    else:
        base_amount = estimated_price
        base_source = 'missing'

    # 계산 허용 조건 체크
    can_calculate = (
        a_source in ('user_input', 'confirmed')
        and base_source in ('user_input', 'confirmed')
    )
    # HTTP 200 + canRecommend=False: 비즈니스 상태(입력 미확정)이므로 400이 아님.
    # 프론트엔드는 canRecommend 필드로 분기함.
    if not can_calculate:
        pending_parts = []
        if a_source == 'missing':
            pending_parts.append('A값')
        if base_source == 'missing':
            pending_parts.append('기초금액')
        return JsonResponse({
            'isExact': False,
            'canRecommend': False,
            'warningMessage': f'{", ".join(pending_parts)}이(가) 아직 확정되지 않아 정확한 계산이 불가능합니다.',
            'pendingReason': 'both' if len(pending_parts) > 1 else ('a_value' if 'A값' in pending_parts else 'base_amount'),
        })

    if estimated_price <= 0:
        return JsonResponse({'error': '추정가격 또는 공고번호가 필요합니다.'}, status=400)
    if base_amount <= 0:
        base_amount = estimated_price

    table_type = select_table(estimated_price, work_type)
    if table_type == TableType.OUT_OF_SCOPE:
        return JsonResponse({'error': '적격심사 대상 외 공고입니다.'}, status=400)

    denominator = base_amount - a_value
    if denominator <= 0:
        return JsonResponse({'error': 'A값이 기초금액 이상입니다.'}, status=400)

    bid_amount = math.ceil(a_value + float(bid_rate) / 100 * denominator)
    score_result = calc_price_score(
        bid_price=bid_amount,
        estimated_price=base_amount,
        a_value=a_value,
        table_type=table_type,
    )
    floor_rate = get_floor_rate(estimated_price)
    floor_bid = math.ceil(a_value + float(floor_rate) / 100 * denominator)

    final_pass = bid_amount >= floor_bid
    exclusion_message = None
    if net_cost > 0:
        exclusion = check_net_cost_exclusion(net_cost, bid_amount)
        exclusion_message = exclusion.message
        final_pass = final_pass and exclusion.status != ExclusionStatus.EXCLUDED

    response = {
        'isExact': True,
        'canRecommend': True,
        'warningMessage': None,
        'pendingReason': None,
        'form': {
            'noticeNo': bid_ntce_no,
            'baseAmount': str(base_amount),
            'aValue': str(a_value),
            'bidRate': f'{bid_rate:.3f}',
        },
        'status': {
            'tone': 'success' if final_pass else 'warning',
            'label': '통과' if final_pass else '주의',
            'text': exclusion_message or (
                '현재 입력 기준으로 하한율 미달 위험은 낮으며 가격점수는 정상 범위입니다.'
                if final_pass else
                '하한율 또는 순공사원가 기준을 다시 확인해야 합니다.'
            ),
        },
        'result': {
            'plannedPrice': _format_currency(base_amount),
            'bidAmount': _format_currency(bid_amount),
            'priceScore': f'{float(score_result.score):.2f}',
            'finalResult': '통과 PASS' if final_pass else '재검토 필요',
        },
        'checks': [
            {'label': '하한율 기준', 'value': '충족' if bid_amount >= floor_bid else '미달'},
            {'label': '순공사원가 98%', 'value': exclusion_message or '미입력'},
            {'label': '적용 별표', 'value': table_type.value},
            {'label': '추천안 연계', 'value': '연결됨' if bundle else '미연결'},
        ],
    }
    return JsonResponse(response)


@require_GET
def api_ai_report(request):
    bid_ntce_no = request.GET.get('bid_ntce_no', '').strip()
    if not bid_ntce_no:
        latest = _eligible_announcement_queryset().order_by('-created_at').first()
        if not latest:
            return JsonResponse({'error': '리포트를 생성할 공고가 없습니다.'}, status=404)
        bundle = _lookup_notice_bundle(latest.bid_ntce_no, latest.bid_ntce_ord)
        bid_ntce_no = latest.bid_ntce_no
    else:
        bundle = _lookup_notice_bundle(bid_ntce_no)
    _ensure_supported_bundle(bundle)

    # exact 판정: A값/기초금액 미확정 시 AI 리포트 생성 불가
    exact_inputs_ready = (
        bundle.a_value_source == 'confirmed'
        and bundle.base_amount_source == 'confirmed'
    )
    if not exact_inputs_ready:
        pending_reason = (
            'both' if bundle.a_value_source == 'missing' and bundle.base_amount_source == 'missing'
            else ('a_value' if bundle.a_value_source == 'missing' else 'base_amount')
        )
        return JsonResponse({
            'isExact': False,
            'canRecommend': False,
            'warningMessage': 'A값 또는 기초금액이 아직 공개되지 않아 AI 리포트를 생성할 수 없습니다.',
            'pendingReason': pending_reason,
            'warnings': [],
        })

    recommendation_payload = _build_recommendation_payload(bundle)
    similar_stats = get_similar_bid_stats(bundle.estimated_price)
    table_type = select_table(bundle.estimated_price, _infer_work_type(bundle.announcement))
    recommendation = prebid_recommend(
        base_amount=bundle.base_amount,
        a_value=bundle.a_value_total,
        table_type=table_type,
        presume_price=bundle.estimated_price,
    )
    report = generate_report(
        ReportInput(
            table_name=recommendation.table_label,
            presume_price=bundle.estimated_price,
            a_value=bundle.a_value_total,
            floor_rate=f'{recommendation.floor_rate:.2f}',
            floor_bid=recommendation.floor_rate_bid,
            band_low=recommendation.band_low,
            band_high=recommendation.band_high,
            base_bid=recommendation.optimal_bid,
            safe_bid=recommendation.safe_bid,
            aggressive_bid=recommendation.aggressive_bid,
            similar_stats=similar_stats,
        )
    )

    response = {
        'metrics': [
            {'label': '권장 기본안', 'value': recommendation_payload['strategies'][1]['label'], 'tone': 'accent', 'helper': recommendation_payload['strategies'][1]['rate']},
            {'label': '비교안', 'value': recommendation_payload['strategies'][0]['label'], 'helper': recommendation_payload['strategies'][0]['rate']},
            {'label': '표본', 'value': f"{similar_stats.get('count', 0):,}건", 'helper': '유사 공고 기준'},
            {'label': '설명력', 'value': _variance_label(similar_stats), 'tone': 'success', 'helper': f"경쟁 { _competition_label(similar_stats) }"},
        ],
        'blocks': _build_report_blocks(report),
        'quoteText': report.strategy,
        'evidenceRows': [
            {'label': '유사 공고 중앙값', 'value': _format_percent(similar_stats.get('p50_rate', 0), 3)},
            {'label': '최근 경쟁강도', 'value': _competition_label(similar_stats)},
            {'label': '리스크 수준', 'value': recommendation_payload['strategies'][1]['risk']},
            {'label': '권장 전략', 'value': recommendation_payload['strategies'][1]['label']},
        ],
        'actions': [
            {'label': '공고번호', 'value': bid_ntce_no},
            {'label': '마지막 생성', 'value': _format_datetime(timezone.now())},
        ],
    }
    return JsonResponse(response)


@require_GET
def api_history(request):
    rows = []
    announcements = _eligible_announcement_queryset().order_by('-created_at')[:8]
    for announcement in announcements:
        try:
            bundle = _lookup_notice_bundle(announcement.bid_ntce_no, announcement.bid_ntce_ord)
            payload = _build_recommendation_payload(bundle)
            # NOTE: exact_inputs_ready=False인 공고는 strategies가 빈 리스트이므로
            # next() → StopIteration → except에서 제외됨 (의도된 동작)
            strategy = next(item for item in payload['strategies'] if item['key'] == 'base')
        except Exception:
            continue

        status = '검토중'
        if bundle.contract and bundle.contract.openg_date:
            today_digits = timezone.localdate().strftime('%Y%m%d')
            status = '완료' if bundle.contract.openg_date < today_digits else '검토중'

        rows.append(
            {
                'id': announcement.bid_ntce_no,
                'noticeNo': announcement.bid_ntce_no,
                'title': _first_text(announcement.bid_ntce_nm, '공고명 없음'),
                'strategy': strategy['label'],
                'bidRate': strategy['rate'],
                'status': status,
                'updatedAt': _format_datetime(announcement.created_at),
            }
        )

    response = {
        'rows': rows,
        'summary': [
            {'label': '표시 건수', 'value': f'{len(rows):,}건'},
            {'label': '완료', 'value': f"{sum(1 for row in rows if row['status'] == '완료'):,}건"},
            {'label': '검토중', 'value': f"{sum(1 for row in rows if row['status'] == '검토중'):,}건"},
        ],
        'notes': [],
    }
    return JsonResponse(response)


@require_GET
def api_settings(request):
    response = {
        'teamDefaults': {
            'defaultStrategy': '',
            'comparisonCount': '',
            'warningLevel': '',
            'decimalDisplay': '',
        },
        'outputs': {
            'defaultFormat': '',
            'mailAlert': '',
            'savePolicy': '',
            'teamScope': '',
        },
        'audit': [],
        'environment': [],
    }
    return JsonResponse(response)

"""BC-61: A값/기초금액 미확정 공고 재확인 배치.

개찰 전이면서 A값 또는 기초금액이 pending인 공고를 재조회하여
confirmed로 전환한다. lookback 날짜에 묶이지 않고
upcoming + unresolved 조건으로 대상을 잡는다.

사용:
    python manage.py retry_pending_inputs
    python manage.py retry_pending_inputs --limit 100
    python manage.py retry_pending_inputs --dry-run
"""

from __future__ import annotations

import time
from datetime import date, datetime

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from g2b.models import BidAnnouncement, BidApiAValue, BidApiPrelimPrice, BidContract
from g2b.services.api_control import ApiControlError, mask_sensitive_text
from g2b.services.g2b_construction_client import (
    REQUEST_DELAY,
    fetch_construction_a_value,
    fetch_construction_base_amount,
)
from g2b.services.g2b_construction_sync import (
    PLACEHOLDER_CONTRACT_NO,
    PLACEHOLDER_PRELIM_SEQUENCE,
    SUPPORTED_PRESUME_PRICE_LIMIT,
    bulk_upsert,
    map_a_value_item,
    map_base_amount_to_placeholder_prelim,
)


UNRESOLVED_INPUT_STATUSES = frozenset({'pending', 'checked_missing'})


def checked_on_date(checked_at: datetime | None, local_day: date) -> bool:
    if checked_at is None:
        return False
    if timezone.is_naive(checked_at):
        checked_at = timezone.make_aware(
            checked_at,
            timezone.get_current_timezone(),
        )
    return timezone.localdate(checked_at) == local_day


def should_retry_input(
    status: str,
    checked_at: datetime | None,
    local_day: date,
) -> bool:
    """정상 빈 응답만 하루 휴지기를 두고, 통신 실패는 다시 시도한다."""
    if status == 'pending':
        return True
    if status == 'checked_missing':
        return not checked_on_date(checked_at, local_day)
    return False


class Command(BaseCommand):
    help = 'A값/기초금액 미확정 공고를 재조회하여 상태를 업데이트합니다.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=100, help='최대 재확인 건수 (기본 100)')
        parser.add_argument('--dry-run', action='store_true', help='DB 적재 없이 대상만 확인')

    def handle(self, *args, **options):
        limit = options['limit']
        dry_run = options['dry_run']
        now = timezone.localtime()
        today_key = now.strftime('%Y%m%d')
        today = now.date()

        notice_contracts = BidContract.objects.filter(
            bid_ntce_no=OuterRef('bid_ntce_no'),
            bid_ntce_ord=OuterRef('bid_ntce_ord'),
            contract_no=PLACEHOLDER_CONTRACT_NO,
            procurement_type='공사',
            win_method__icontains='적격',
        )
        existing_a_rows = BidApiAValue.objects.filter(
            bid_ntce_no=OuterRef('bid_ntce_no'),
            bid_ntce_ord=OuterRef('bid_ntce_ord'),
        )
        existing_base_rows = BidApiPrelimPrice.objects.filter(
            bid_ntce_no=OuterRef('bid_ntce_no'),
            bid_ntce_ord=OuterRef('bid_ntce_ord'),
            sequence_no=PLACEHOLDER_PRELIM_SEQUENCE,
            base_amount__gt=0,
        )

        # 이전 실행이 중간에 멈춰 실제 레코드만 저장된 경우를 먼저
        # 복구한다. 이를 만료 처리보다 먼저 해야 pending이 고정되지 않는다.
        a_reconcile_qs = BidAnnouncement.objects.exclude(
            a_value_status='confirmed',
        ).filter(Exists(existing_a_rows))
        base_reconcile_qs = BidAnnouncement.objects.exclude(
            base_amount_status='confirmed',
        ).filter(Exists(existing_base_rows))
        reconciled_a_count = a_reconcile_qs.count()
        reconciled_base_count = base_reconcile_qs.count()
        if not dry_run:
            a_reconcile_qs.update(a_value_status='confirmed')
            base_reconcile_qs.update(base_amount_status='confirmed')

        # 매일 배치에서 실제 호출 전에 종료된 공고를 정리한다.
        # 공식 레코드가 있는 쪽은 error로 내리지 않는다.
        dated_notices = notice_contracts.filter(openg_date__regex=r'^\d{8}$')
        expired_notices = dated_notices.filter(openg_date__lt=today_key)
        a_expired_qs = BidAnnouncement.objects.filter(
            a_value_status__in=UNRESOLVED_INPUT_STATUSES,
            service_scope_confirmed=True,
            presume_price__gt=0,
            presume_price__lt=SUPPORTED_PRESUME_PRICE_LIMIT,
        ).filter(
            Exists(expired_notices),
            ~Exists(existing_a_rows),
        )
        base_expired_qs = BidAnnouncement.objects.filter(
            base_amount_status__in=UNRESOLVED_INPUT_STATUSES,
            service_scope_confirmed=True,
            presume_price__gt=0,
            presume_price__lt=SUPPORTED_PRESUME_PRICE_LIMIT,
        ).filter(
            Exists(expired_notices),
            ~Exists(existing_base_rows),
        )
        expired_a_count = a_expired_qs.count()
        expired_base_count = base_expired_qs.count()
        if not dry_run:
            a_expired_qs.update(a_value_status='error')
            base_expired_qs.update(base_amount_status='error')

        # 대상: pending + 오늘 아직 확인하지 않음 + 개찰일 미경과
        # BidContract의 openg_date(YYYYMMDD)가 오늘 이후인 공고
        # openg_date가 없거나 빈값이면 upcoming으로 간주
        a_due = Q(a_value_status='pending') | (
            Q(a_value_status='checked_missing')
            & (
                Q(a_value_checked_at__isnull=True)
                | Q(a_value_checked_at__date__lt=today)
            )
        )
        base_due = Q(base_amount_status='pending') | (
            Q(base_amount_status='checked_missing')
            & (
                Q(base_amount_checked_at__isnull=True)
                | Q(base_amount_checked_at__date__lt=today)
            )
        )
        pending_announcements = (
            BidAnnouncement.objects.filter(
                a_due | base_due,
                service_scope_confirmed=True,
                presume_price__gt=0,
                presume_price__lt=SUPPORTED_PRESUME_PRICE_LIMIT,
            )
            .filter(Exists(dated_notices.filter(openg_date__gte=today_key)))
            .order_by('-created_at')[:limit * 3]  # DB 데이터 재확인분 여유
        )

        # bulk prefetch: 개찰일 판정용 계약 정보
        ann_keys = [(a.bid_ntce_no, a.bid_ntce_ord) for a in pending_announcements]
        ann_ntce_nos = sorted({k[0] for k in ann_keys})
        contract_map: dict[tuple[str, str], BidContract] = {}
        for c in BidContract.objects.filter(
            bid_ntce_no__in=ann_ntce_nos,
            contract_no=PLACEHOLDER_CONTRACT_NO,
        ).order_by('-created_at'):
            key = (c.bid_ntce_no, c.bid_ntce_ord)
            if key not in contract_map:
                contract_map[key] = c

        existing_a_keys = set(
            BidApiAValue.objects.filter(
                bid_ntce_no__in=ann_ntce_nos,
            ).values_list('bid_ntce_no', 'bid_ntce_ord')
        )
        existing_base_keys = set(
            BidApiPrelimPrice.objects.filter(
                bid_ntce_no__in=ann_ntce_nos,
                sequence_no=PLACEHOLDER_PRELIM_SEQUENCE,
                base_amount__gt=0,
            ).values_list('bid_ntce_no', 'bid_ntce_ord')
        )

        # 개찰일 필터
        targets = []
        expired_count = max(expired_a_count, expired_base_count)
        reconciled_a = reconciled_a_count
        reconciled_base = reconciled_base_count
        for ann in pending_announcements:
            key = (ann.bid_ntce_no, ann.bid_ntce_ord)
            updates = {}

            # 실제 API 테이블에 값이 있으면 상태만 되돌아간 경우다. 호출 없이 복구한다.
            if ann.a_value_status in UNRESOLVED_INPUT_STATUSES and key in existing_a_keys:
                ann.a_value_status = 'confirmed'
                ann.a_value_checked_at = now
                updates.update(
                    a_value_status='confirmed',
                    a_value_checked_at=now,
                )
                reconciled_a += 1
            if (
                ann.base_amount_status in UNRESOLVED_INPUT_STATUSES
                and key in existing_base_keys
            ):
                ann.base_amount_status = 'confirmed'
                ann.base_amount_checked_at = now
                updates.update(
                    base_amount_status='confirmed',
                    base_amount_checked_at=now,
                )
                reconciled_base += 1

            retry_a = should_retry_input(
                ann.a_value_status, ann.a_value_checked_at, today,
            )
            retry_base = should_retry_input(
                ann.base_amount_status, ann.base_amount_checked_at, today,
            )

            if updates and not dry_run:
                BidAnnouncement.objects.filter(pk=ann.pk).update(**updates)
            if not retry_a and not retry_base:
                continue

            contract = contract_map.get(key)

            # 위 Exists 필터와 현재 조회 사이에 계약행이 사라진 경우도
            # 없는 계약을 upcoming으로 간주하지 않는다.
            if contract is None:
                continue

            # 개찰일 미경과 판정
            openg_date = contract.openg_date if contract else ''
            if openg_date and openg_date < today_key:
                # 개찰일 경과 → error로 전환
                updates = {}
                if ann.a_value_status in UNRESOLVED_INPUT_STATUSES:
                    updates['a_value_status'] = 'error'
                if ann.base_amount_status in UNRESOLVED_INPUT_STATUSES:
                    updates['base_amount_status'] = 'error'
                if updates and not dry_run:
                    BidAnnouncement.objects.filter(pk=ann.pk).update(**updates)
                expired_count += 1
                continue

            targets.append((ann, retry_a, retry_base))
            if len(targets) >= limit:
                break

        self.stdout.write(
            f'재확인 대상: {len(targets)}건 (DB 값으로 복구: '
            f'A {reconciled_a} / 기초금액 {reconciled_base}, '
            f'개찰 경과 → error: {expired_count}건)'
        )

        if not targets:
            self.stdout.write('재확인 대상 없음')
            return

        if dry_run:
            self.stdout.write(self.style.WARNING('dry-run: 실제 API 호출 없이 종료'))
            for ann, retry_a, retry_base in targets[:5]:
                self.stdout.write(
                    f'  [{ann.bid_ntce_no}] A호출={retry_a} base호출={retry_base}'
                )
            return

        # 재조회 실행
        a_value_rows = []
        base_amount_rows = []
        confirmed_a = 0
        confirmed_base = 0
        errors = 0

        def persist_before_abort():
            if a_value_rows:
                bulk_upsert(
                    BidApiAValue,
                    a_value_rows,
                    unique_fields=['bid_ntce_no', 'bid_ntce_ord'],
                )
            if base_amount_rows:
                bulk_upsert(
                    BidApiPrelimPrice,
                    base_amount_rows,
                    unique_fields=[
                        'bid_ntce_no', 'bid_ntce_ord', 'sequence_no',
                    ],
                )
            a_value_rows.clear()
            base_amount_rows.clear()

        for i, (ann, retry_a, retry_base) in enumerate(targets):
            a_status = ann.a_value_status
            base_status = ann.base_amount_status
            updates = {}

            # A값 재조회 (pending 또는 checked_missing인 경우)
            if retry_a:
                a_status = 'checked_missing'
                a_check_completed = False
                try:
                    a_item = fetch_construction_a_value(
                        ann.bid_ntce_no, ann.bid_ntce_ord,
                    )
                    a_check_completed = True
                    if a_item:
                        a_value_rows.append(map_a_value_item(a_item))
                        a_status = 'confirmed'
                        confirmed_a += 1
                except ApiControlError:
                    persist_before_abort()
                    raise
                except Exception as e:
                    a_status = 'pending'
                    errors += 1
                    self.stderr.write(
                        f'  A값 에러 [{ann.bid_ntce_no}]: {mask_sensitive_text(e)}'
                    )

                # 다음 기초금액 호출이 429로 끊겨도 완료된 A 조회 결과를
                # 잃지 않도록 row와 확인 상태를 먼저 같은 transaction에 저장한다.
                a_updates = {'a_value_status': a_status}
                if a_check_completed:
                    a_updates['a_value_checked_at'] = timezone.now()
                with transaction.atomic():
                    if a_value_rows:
                        bulk_upsert(
                            BidApiAValue,
                            a_value_rows,
                            unique_fields=['bid_ntce_no', 'bid_ntce_ord'],
                        )
                    BidAnnouncement.objects.filter(pk=ann.pk).update(**a_updates)
                a_value_rows.clear()
                time.sleep(REQUEST_DELAY)

            # 기초금액 재조회 (pending 또는 checked_missing인 경우)
            if retry_base:
                base_status = 'checked_missing'
                base_check_completed = False
                try:
                    base_item = fetch_construction_base_amount(
                        ann.bid_ntce_no, ann.bid_ntce_ord,
                    )
                    base_check_completed = True
                    if base_item:
                        base_row = map_base_amount_to_placeholder_prelim(base_item)
                        if (base_row.get('base_amount') or 0) > 0:
                            base_amount_rows.append(base_row)
                            base_status = 'confirmed'
                            confirmed_base += 1
                except ApiControlError:
                    persist_before_abort()
                    raise
                except Exception as e:
                    base_status = 'pending'
                    errors += 1
                    self.stderr.write(
                        f'  기초금액 에러 [{ann.bid_ntce_no}]: {mask_sensitive_text(e)}'
                    )

                time.sleep(REQUEST_DELAY)
                updates['base_amount_status'] = base_status
                if base_check_completed:
                    updates['base_amount_checked_at'] = timezone.now()

            # 실제 레코드를 먼저 저장하고 status를 같은 transaction에서
            # 바꾼다. 끝 적재가 실패했는데 confirmed만 남는 상태를 막는다.
            with transaction.atomic():
                if a_value_rows:
                    bulk_upsert(
                        BidApiAValue,
                        a_value_rows,
                        unique_fields=['bid_ntce_no', 'bid_ntce_ord'],
                    )
                if base_amount_rows:
                    bulk_upsert(
                        BidApiPrelimPrice,
                        base_amount_rows,
                        unique_fields=[
                            'bid_ntce_no', 'bid_ntce_ord', 'sequence_no',
                        ],
                    )
                if updates:
                    BidAnnouncement.objects.filter(pk=ann.pk).update(**updates)
            a_value_rows.clear()
            base_amount_rows.clear()

            if (i + 1) % 50 == 0:
                self.stdout.write(f'  진행: {i + 1}/{len(targets)}')

        self.stdout.write(
            self.style.SUCCESS(
                f'재확인 완료: A값 {confirmed_a}건 / 기초금액 {confirmed_base}건 confirmed'
                + (f', 에러 {errors}건' if errors else '')
            )
        )

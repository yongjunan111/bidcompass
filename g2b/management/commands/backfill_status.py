"""A값/기초금액 실제 레코드와 공고 status를 맞춘다.

실제 레코드가 있으면 기존 error까지 confirmed로 복구한다. 반대로
레코드 없이 confirmed로 남은 상태는 내린다. 서비스 범위인 공사
적격심사 공고 중 이미 개찰이 지난 미확정건은 error로 정리한다.

사용:
    python manage.py backfill_status
    python manage.py backfill_status --dry-run
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef
from django.utils import timezone

from g2b.models import BidAnnouncement, BidApiAValue, BidApiPrelimPrice, BidContract
from g2b.services.g2b_construction_sync import (
    PLACEHOLDER_CONTRACT_NO,
    PLACEHOLDER_PRELIM_SEQUENCE,
    SUPPORTED_PRESUME_PRICE_LIMIT,
)


UNRESOLVED_STATUSES = ('pending', 'checked_missing')


class Command(BaseCommand):
    help = 'A값/양수 기초금액 레코드와 공고 status를 양방향으로 맞춥니다.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='실제 DB 변경 없이 대상 건수만 출력',
        )
        # 기존 운영 호출과의 호환을 유지한다. QuerySet update는 DB가
        # 직접 처리하므로 현재 구현에서는 chunk가 필요하지 않다.
        parser.add_argument('--batch-size', type=int, default=1000)

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        today_key = timezone.localdate().strftime('%Y%m%d')

        a_exists = BidApiAValue.objects.filter(
            bid_ntce_no=OuterRef('bid_ntce_no'),
            bid_ntce_ord=OuterRef('bid_ntce_ord'),
        )
        base_exists = BidApiPrelimPrice.objects.filter(
            bid_ntce_no=OuterRef('bid_ntce_no'),
            bid_ntce_ord=OuterRef('bid_ntce_ord'),
            sequence_no=PLACEHOLDER_PRELIM_SEQUENCE,
            base_amount__gt=0,
        )
        expired_service_notice = BidContract.objects.filter(
            bid_ntce_no=OuterRef('bid_ntce_no'),
            bid_ntce_ord=OuterRef('bid_ntce_ord'),
            contract_no=PLACEHOLDER_CONTRACT_NO,
            procurement_type='공사',
            win_method__icontains='적격',
            openg_date__regex=r'^\d{8}$',
            openg_date__lt=today_key,
        )
        service_scope = {
            'service_scope_confirmed': True,
            'presume_price__gt': 0,
            'presume_price__lt': SUPPORTED_PRESUME_PRICE_LIMIT,
        }

        a_to_confirm = BidAnnouncement.objects.exclude(
            a_value_status='confirmed',
        ).filter(Exists(a_exists))
        base_to_confirm = BidAnnouncement.objects.exclude(
            base_amount_status='confirmed',
        ).filter(Exists(base_exists))

        a_false_confirmed = BidAnnouncement.objects.filter(
            a_value_status='confirmed',
        ).filter(~Exists(a_exists))
        base_false_confirmed = BidAnnouncement.objects.filter(
            base_amount_status='confirmed',
        ).filter(~Exists(base_exists))

        a_false_expired = a_false_confirmed.filter(
            Exists(expired_service_notice),
            **service_scope,
        )
        base_false_expired = base_false_confirmed.filter(
            Exists(expired_service_notice),
            **service_scope,
        )
        a_false_pending = a_false_confirmed.exclude(
            Exists(expired_service_notice),
            **service_scope,
        )
        base_false_pending = base_false_confirmed.exclude(
            Exists(expired_service_notice),
            **service_scope,
        )

        # 이미 종료된 서비스 대상을 API 재시도 대기열에서 제거한다.
        a_unresolved_expired = BidAnnouncement.objects.filter(
            a_value_status__in=UNRESOLVED_STATUSES,
            **service_scope,
        ).filter(
            Exists(expired_service_notice),
            ~Exists(a_exists),
        )
        base_unresolved_expired = BidAnnouncement.objects.filter(
            base_amount_status__in=UNRESOLVED_STATUSES,
            **service_scope,
        ).filter(
            Exists(expired_service_notice),
            ~Exists(base_exists),
        )

        counts = {
            'a_confirm': a_to_confirm.count(),
            'base_confirm': base_to_confirm.count(),
            'a_false_expired': a_false_expired.count(),
            'base_false_expired': base_false_expired.count(),
            'a_false_pending': a_false_pending.count(),
            'base_false_pending': base_false_pending.count(),
            'a_unresolved_expired': a_unresolved_expired.count(),
            'base_unresolved_expired': base_unresolved_expired.count(),
        }

        self.stdout.write(
            '상태 교정 대상: '
            f"A값 confirmed {counts['a_confirm']:,}건 / "
            f"잘못된 confirmed {counts['a_false_expired'] + counts['a_false_pending']:,}건 / "
            f"만료 미확정 {counts['a_unresolved_expired']:,}건, "
            f"기초금액 confirmed {counts['base_confirm']:,}건 / "
            f"잘못된 confirmed {counts['base_false_expired'] + counts['base_false_pending']:,}건 / "
            f"만료 미확정 {counts['base_unresolved_expired']:,}건"
        )

        if dry_run:
            self.stdout.write(self.style.WARNING('dry-run: DB 변경 없이 종료합니다.'))
            return

        # 실제 레코드가 가장 센 근거다. 이 업데이트를 먼저 한다.
        a_confirmed = a_to_confirm.update(a_value_status='confirmed')
        base_confirmed = base_to_confirm.update(base_amount_status='confirmed')

        a_demoted = a_false_expired.update(
            a_value_status='error',
            a_value_checked_at=None,
        ) + a_false_pending.update(
            a_value_status='pending',
            a_value_checked_at=None,
        )
        base_demoted = base_false_expired.update(
            base_amount_status='error',
            base_amount_checked_at=None,
        ) + base_false_pending.update(
            base_amount_status='pending',
            base_amount_checked_at=None,
        )

        a_expired = a_unresolved_expired.update(a_value_status='error')
        base_expired = base_unresolved_expired.update(base_amount_status='error')

        self.stdout.write(
            self.style.SUCCESS(
                f'상태 교정 완료: A값 confirmed {a_confirmed:,}건 / '
                f'내림 {a_demoted:,}건 / 만료 {a_expired:,}건, '
                f'기초금액 confirmed {base_confirmed:,}건 / '
                f'내림 {base_demoted:,}건 / 만료 {base_expired:,}건'
            )
        )

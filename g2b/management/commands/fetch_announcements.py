"""건설공사 입찰공고 수집 (Pipeline 1).

서비스용 신규 공고를 수집하여 BidAnnouncement + BidContract(NOTICE placeholder)에 적재하고,
각 공고의 A값 + 기초금액을 사전 수집합니다.

사용:
    python manage.py fetch_announcements --days 2
    python manage.py fetch_announcements --days 1 --dry-run
"""

from __future__ import annotations

from g2b.services.sync_window import sync_dates

import time
from datetime import timedelta
from pathlib import Path

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from g2b.models import BidAnnouncement, BidApiAValue, BidApiPrelimPrice, BidContract
from g2b.services.api_control import ApiControlError, mask_sensitive_text
from g2b.services.raw_storage import write_json_atomic
from g2b.services.g2b_construction_client import (
    REQUEST_DELAY,
    fetch_construction_a_value,
    fetch_construction_base_amount,
    fetch_construction_notices,
)
from g2b.services.g2b_construction_sync import (
    PLACEHOLDER_PRELIM_SEQUENCE,
    bulk_upsert,
    industry_text_matches_service,
    is_eligible_notice_for_service,
    is_upcoming_notice,
    map_a_value_item,
    map_base_amount_to_placeholder_prelim,
    map_notice_to_announcement,
    map_notice_to_contract,
    ntce_key,
    resolve_server_filters,
)


RAW_NOTICES_DIR = Path(__file__).resolve().parents[3] / "data" / "collected" / "api_raw" / "notices"


class Command(BaseCommand):
    help = '건설공사 추천 대상 공고를 수집하고 A값/기초금액을 사전 수집합니다.'

    def add_arguments(self, parser):
        parser.add_argument('--start-date', help='복구 시작일 YYYY-MM-DD (포함)')
        parser.add_argument('--end-date', help='복구 종료일 YYYY-MM-DD (포함)')
        parser.add_argument('--days', type=int, default=1, help='최근 N일 조회 (기본 1)')
        parser.add_argument('--limit', type=int, default=0, help='최대 수집 건수')
        parser.add_argument('--dry-run', action='store_true', help='DB 적재 없이 검증만')
        parser.add_argument('--skip-detail', action='store_true', help='A값/기초금액 수집 생략')
        parser.add_argument('--no-server-filter', action='store_true', help='서버사이드 필터 비활성화 (디버깅용)')

    def handle(self, *args, **options):
        days = max(options['days'], 1)
        limit = options['limit'] or None
        dry_run = options['dry_run']
        skip_detail = options['skip_detail']
        no_server_filter = options['no_server_filter']

        server_filters = resolve_server_filters(no_server_filter, self.stdout)

        now = timezone.localtime()
        now_key = now.strftime('%Y%m%d%H%M')
        start_key, end_key = sync_dates(now, days, options.get('start_date'), options.get('end_date'))
        start_datetime = start_key + '0000'
        end_datetime = end_key + '2359'

        self.stdout.write(f'공고 수집: {start_datetime} ~ {end_datetime}')

        fetched_items = fetch_construction_notices(
            start_datetime=start_datetime,
            end_datetime=end_datetime,
            limit=limit,
            server_filters=server_filters,
            callback=lambda page_no, fetched, total: self.stdout.write(
                f'  page {page_no}: {fetched}/{total}'
            ),
        )

        start_key = start_datetime[:8]
        end_key = end_datetime[:8]
        RAW_NOTICES_DIR.mkdir(parents=True, exist_ok=True)
        raw_path = RAW_NOTICES_DIR / f"notices_{start_key}_{end_key}.json"
        if not dry_run:
            write_json_atomic(raw_path, fetched_items)
            self.stdout.write(f'  JSON 원본 저장: {raw_path}')
        else:
            self.stdout.write('  dry-run: 원본 파일은 바꾸지 않아요.')

        scope_confirmed = bool(
            server_filters and server_filters.get('indstrytyNm')
        )
        industry_keyword = str(
            (server_filters or {}).get('indstrytyNm') or ''
        ).strip()
        eligible_items = []
        announcement_rows = []
        for item in fetched_items:
            if not (
                is_eligible_notice_for_service(item)
                and is_upcoming_notice(item, now_key)
            ):
                continue
            row = map_notice_to_announcement(item)
            license_text = str(row.get('license_limit_list') or '').strip()
            if (
                industry_keyword
                and license_text
                and not industry_text_matches_service(
                    license_text,
                    industry_keyword,
                )
            ):
                continue
            eligible_items.append(item)
            # 이 목록은 서버 업종 필터+가격+적격심사 검사를 통과했다.
            if scope_confirmed:
                row['service_scope_confirmed'] = True
            announcement_rows.append(row)
        contract_rows = [map_notice_to_contract(item) for item in eligible_items]

        self.stdout.write(
            f'  원본 {len(fetched_items):,}건 / 추천 대상 {len(eligible_items):,}건'
        )

        if dry_run:
            self.stdout.write(self.style.WARNING('dry-run: DB에는 적재하지 않습니다.'))
            if announcement_rows:
                sample = announcement_rows[0]
                self.stdout.write(
                    f"  sample: [{sample['bid_ntce_no']}] {sample['bid_ntce_nm']} / {sample['presume_price']}"
                )
            return

        with transaction.atomic():
            ann_created, ann_updated = bulk_upsert(
                BidAnnouncement,
                announcement_rows,
                unique_fields=['bid_ntce_no', 'bid_ntce_ord'],
            )
            con_created, con_updated = bulk_upsert(
                BidContract,
                contract_rows,
                unique_fields=[
                    'bid_ntce_no', 'bid_ntce_ord', 'contract_no', 'contract_ord',
                ],
            )

        self.stdout.write(
            self.style.SUCCESS(
                f'  적재 완료 (공고 신규 {ann_created:,} / 갱신 {ann_updated:,}, '
                f'계약 신규 {con_created:,} / 갱신 {con_updated:,})'
            )
        )

        if not skip_detail:
            self._collect_a_values_and_base_amounts(eligible_items)

    def _collect_a_values_and_base_amounts(self, eligible_items):
        if not eligible_items:
            return

        ntce_nos = sorted({item.get('bidNtceNo', '') for item in eligible_items})
        a_collected = set(
            BidApiAValue.objects.filter(
                bid_ntce_no__in=ntce_nos,
            ).values_list('bid_ntce_no', 'bid_ntce_ord')
        )
        base_collected = set(
            BidApiPrelimPrice.objects.filter(
                bid_ntce_no__in=ntce_nos,
                sequence_no=PLACEHOLDER_PRELIM_SEQUENCE,
                base_amount__gt=0,
            ).values_list('bid_ntce_no', 'bid_ntce_ord')
        )
        fully_collected = a_collected & base_collected

        announcement_states = {
            (row['bid_ntce_no'], row['bid_ntce_ord']): row
            for row in BidAnnouncement.objects.filter(
                bid_ntce_no__in=ntce_nos,
            ).values(
                'bid_ntce_no',
                'bid_ntce_ord',
                'a_value_status',
                'base_amount_status',
                'a_value_checked_at',
                'base_amount_checked_at',
            )
        }
        today = timezone.localdate()

        targets = [
            item for item in eligible_items
            if ntce_key(item) not in fully_collected
        ]

        if not targets:
            self.stdout.write('  A값/기초금액: 전부 수집 완료 (스킵)')
            return

        self.stdout.write(
            f'  A값/기초금액 수집: {len(targets):,}건'
            f' (A값+기초금액 모두 수집 {len(fully_collected):,}건 스킵)'
        )

        a_value_rows = []
        base_amount_rows = []
        errors = 0
        a_created = 0
        a_updated = 0
        p_created = 0
        p_updated = 0

        def persist_before_abort():
            # 현재 API 예산에는 이미 포함된 성공 응답을 버리지 않는다.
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
            a_value_rows.clear()
            base_amount_rows.clear()

        for i, item in enumerate(targets):
            bid_ntce_no = item.get('bidNtceNo', '')
            bid_ntce_ord = item.get('bidNtceOrd', '')
            key = (bid_ntce_no, bid_ntce_ord)
            state = announcement_states.get(key, {})

            # A값 수집
            a_status = state.get('a_value_status', 'pending')
            a_checked_at = state.get('a_value_checked_at')
            a_cooldown = a_status == 'checked_missing' and bool(
                a_checked_at and timezone.localdate(a_checked_at) == today
            )
            a_check_completed = False
            if key in a_collected:
                a_status = 'confirmed'
            elif not a_cooldown:
                a_status = 'checked_missing'
                try:
                    a_value_item = fetch_construction_a_value(bid_ntce_no, bid_ntce_ord)
                    a_check_completed = True
                    if a_value_item:
                        a_value_rows.append(map_a_value_item(a_value_item))
                        a_status = 'confirmed'
                except ApiControlError:
                    persist_before_abort()
                    raise
                except Exception as e:
                    a_status = 'pending'
                    errors += 1
                    self.stderr.write(
                        f'  A값 에러 [{bid_ntce_no}]: {mask_sensitive_text(e)}'
                    )

                # 기초금액 호출이 429로 중단돼도 방금 끝난 A 조회를 다시
                # 호출하지 않도록 row와 확인 상태를 먼저 한 묶음으로 남긴다.
                a_updates = {'a_value_status': a_status}
                if a_check_completed:
                    a_updates['a_value_checked_at'] = timezone.now()
                with transaction.atomic():
                    current_a_created, current_a_updated = bulk_upsert(
                        BidApiAValue,
                        a_value_rows,
                        unique_fields=['bid_ntce_no', 'bid_ntce_ord'],
                    )
                    BidAnnouncement.objects.filter(
                        bid_ntce_no=bid_ntce_no,
                        bid_ntce_ord=bid_ntce_ord,
                    ).update(**a_updates)
                a_created += current_a_created
                a_updated += current_a_updated
                a_value_rows.clear()
                time.sleep(REQUEST_DELAY)

            # 기초금액 수집
            base_status = state.get('base_amount_status', 'pending')
            base_checked_at = state.get('base_amount_checked_at')
            base_cooldown = base_status == 'checked_missing' and bool(
                base_checked_at and timezone.localdate(base_checked_at) == today
            )
            base_check_completed = False
            if key in base_collected:
                base_status = 'confirmed'
            elif not base_cooldown:
                base_status = 'checked_missing'
                try:
                    base_amount_item = fetch_construction_base_amount(
                        bid_ntce_no, bid_ntce_ord,
                    )
                    base_check_completed = True
                    if base_amount_item:
                        base_row = map_base_amount_to_placeholder_prelim(
                            base_amount_item
                        )
                        if (base_row.get('base_amount') or 0) > 0:
                            base_amount_rows.append(base_row)
                            base_status = 'confirmed'
                except ApiControlError:
                    persist_before_abort()
                    raise
                except Exception as e:
                    base_status = 'pending'
                    errors += 1
                    self.stderr.write(
                        f'  기초금액 에러 [{bid_ntce_no}]: {mask_sensitive_text(e)}'
                    )

                time.sleep(REQUEST_DELAY)

            # 실제 레코드와 status를 한 묶음으로 저장한다. 어느 쪽이
            # 실패해도 confirmed만 따로 남지 않는다.
            updates = {
                'a_value_status': a_status,
                'base_amount_status': base_status,
            }
            if a_check_completed:
                updates['a_value_checked_at'] = timezone.now()
            if base_check_completed:
                updates['base_amount_checked_at'] = timezone.now()
            with transaction.atomic():
                current_a_created, current_a_updated = bulk_upsert(
                    BidApiAValue,
                    a_value_rows,
                    unique_fields=['bid_ntce_no', 'bid_ntce_ord'],
                )
                current_p_created, current_p_updated = bulk_upsert(
                    BidApiPrelimPrice,
                    base_amount_rows,
                    unique_fields=[
                        'bid_ntce_no', 'bid_ntce_ord', 'sequence_no',
                    ],
                )
                BidAnnouncement.objects.filter(
                    bid_ntce_no=bid_ntce_no,
                    bid_ntce_ord=bid_ntce_ord,
                ).update(**updates)
            a_created += current_a_created
            a_updated += current_a_updated
            p_created += current_p_created
            p_updated += current_p_updated
            a_value_rows.clear()
            base_amount_rows.clear()

            if (i + 1) % 50 == 0:
                self.stdout.write(f'    진행: {i + 1}/{len(targets)}')

        self.stdout.write(
            self.style.SUCCESS(
                f'  A값 (신규 {a_created:,} / 갱신 {a_updated:,}), '
                f'기초금액 (신규 {p_created:,} / 갱신 {p_updated:,})'
                + (f', 에러 {errors}건' if errors else '')
            )
        )

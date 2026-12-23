"""건설공사 낙찰결과 수집 (Pipeline 2a).

낙찰 결과를 수집하고, notice enrichment(presume_price, success_lowest_rate)를 위해
BidAnnouncement DB를 우선 조회한 뒤 누락건만 API로 보충합니다.

사용:
    python manage.py fetch_winning_bids --days 3
    python manage.py fetch_winning_bids --days 1 --dry-run
"""

from __future__ import annotations

from g2b.services.sync_window import sync_dates

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from g2b.models import BidAnnouncement, BidContract, BidResult
from g2b.services.g2b_construction_client import (
    DEFAULT_PAGE_SIZE,
    REQUEST_DELAY,
    fetch_construction_notices_by_no,
    fetch_construction_successful_bids,
    fetch_notice_license_limits,
)
from g2b.services.g2b_construction_sync import (
    bulk_upsert,
    classify_license_limit_scope,
    industry_text_matches_service,
    is_eligible_notice_for_service,
    license_limit_text_for_notice,
    map_notice_to_announcement,
    map_successful_bid_to_result,
    ntce_key,
    resolve_server_filters,
)
from g2b.services.raw_storage import write_json_atomic


RAW_WINNING_BIDS_DIR = Path(__file__).resolve().parents[3] / "data" / "collected" / "api_raw" / "winning_bids"
ENRICHMENT_RECHECK_DAYS = 2
LICENSE_MAX_MISSING_ATTEMPTS = 3
WINNING_FETCH_JOURNAL_VERSION = 2


RESULT_KEY_FIELDS = frozenset({
    'bid_ntce_no',
    'bid_ntce_ord',
    'company_bizno',
    'bid_class_no',
    'bid_progress_ord',
})


def winning_fetch_marker_path(start_key: str, end_key: str) -> Path:
    return RAW_WINNING_BIDS_DIR / (
        f'_fetch_incomplete_{start_key}_{end_key}.json'
    )


def winning_fetch_page_root(start_key: str, end_key: str) -> Path:
    return (
        RAW_WINNING_BIDS_DIR
        / '_pages'
        / f'winning_bids_{start_key}_{end_key}'
    )


def oldest_incomplete_winning_fetch() -> dict | None:
    """날짜가 넘어가도 가장 오래된 미완료 조회부터 이어간다."""
    markers: list[dict] = []
    for path in RAW_WINNING_BIDS_DIR.glob('_fetch_incomplete_*.json'):
        try:
            marker = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CommandError('낙찰 페이지 재개 상태를 읽을 수 없어요.') from exc
        if not isinstance(marker, dict):
            raise CommandError('낙찰 페이지 재개 상태 형식이 올바르지 않아요.')
        start_key = str(marker.get('start_key') or '')
        end_key = str(marker.get('end_key') or '')
        start_datetime = str(marker.get('start_datetime') or '')
        end_datetime = str(marker.get('end_datetime') or '')
        server_filters = marker.get('server_filters')
        try:
            parsed_start = datetime.strptime(start_datetime, '%Y%m%d%H%M')
            parsed_end = datetime.strptime(end_datetime, '%Y%m%d%H%M')
            marker_limit = int(marker.get('limit', 0))
            marker_page_size = int(marker.get('page_size', 0))
        except (TypeError, ValueError) as exc:
            raise CommandError('낙찰 페이지 재개 상태 값이 올바르지 않아요.') from exc
        if (
            marker.get('version') != WINNING_FETCH_JOURNAL_VERSION
            or parsed_start > parsed_end
            or start_key != start_datetime[:8]
            or end_key != end_datetime[:8]
            or marker_limit < 0
            or marker_page_size <= 0
            or not isinstance(server_filters, dict)
            or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in server_filters.items()
            )
            or path != winning_fetch_marker_path(start_key, end_key)
        ):
            raise CommandError('낙찰 페이지 재개 상태 값이 올바르지 않아요.')
        markers.append({**marker, '_path': path})
    if not markers:
        return None
    return min(
        markers,
        key=lambda marker: (
            str(marker.get('started_at') or ''),
            str(marker['_path']),
        ),
    )


def load_winning_fetch_journal(
    *,
    start_datetime: str,
    end_datetime: str,
    limit: int | None,
    page_size: int,
    server_filters: dict[str, str],
) -> tuple[Path, Path, dict, list[dict], int]:
    """저장된 page 원본을 검증하고 다음 API page를 계산한다."""
    start_key = start_datetime[:8]
    end_key = end_datetime[:8]
    marker_path = winning_fetch_marker_path(start_key, end_key)
    expected_limit = limit or 0
    expected = {
        'version': WINNING_FETCH_JOURNAL_VERSION,
        'start_key': start_key,
        'end_key': end_key,
        'start_datetime': start_datetime,
        'end_datetime': end_datetime,
        'limit': expected_limit,
        'page_size': page_size,
        'server_filters': server_filters,
    }
    if marker_path.exists():
        try:
            marker = json.loads(marker_path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CommandError('낙찰 페이지 재개 상태를 읽을 수 없어요.') from exc
        if not isinstance(marker, dict) or any(
            marker.get(key) != value for key, value in expected.items()
        ):
            raise CommandError(
                '미완료 낙찰 수집과 현재 조회 조건이 달라요. '
                '같은 옵션으로 먼저 재개해 주세요.'
            )
        run_id = str(marker.get('run_id') or '')
        if len(run_id) != 32 or any(
            character not in '0123456789abcdef' for character in run_id
        ):
            raise CommandError('낙찰 페이지 재개 상태의 run_id가 올바르지 않아요.')
    else:
        run_id = uuid4().hex
        marker = {
            **expected,
            'run_id': run_id,
            'next_page': 1,
            'saved_items': 0,
            'started_at': timezone.localtime().isoformat(),
        }

    page_dir = winning_fetch_page_root(start_key, end_key) / run_id
    page_numbers: list[int] = []
    resume_items: list[dict] = []
    page_total_counts: list[int] = []
    for path in sorted(page_dir.glob('page_*.json')):
        page_text = path.stem.removeprefix('page_')
        if not page_text.isdigit():
            raise CommandError(f'낙찰 페이지 원본 파일명이 올바르지 않아요: {path.name}')
        try:
            page_payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CommandError(f'낙찰 페이지 원본을 읽을 수 없어요: {path.name}') from exc
        if not isinstance(page_payload, dict):
            raise CommandError(f'낙찰 페이지 원본 형식이 올바르지 않아요: {path.name}')
        page_number = int(page_text)
        page_items = page_payload.get('items')
        try:
            page_total_count = int(page_payload.get('total_count', -1))
        except (TypeError, ValueError) as exc:
            raise CommandError(
                f'낙찰 페이지 전체 건수가 올바르지 않아요: {path.name}'
            ) from exc
        if (
            page_payload.get('version') != WINNING_FETCH_JOURNAL_VERSION
            or page_payload.get('page_no') != page_number
            or not isinstance(page_items, list)
            or not all(isinstance(item, dict) for item in page_items)
            or page_total_count < 0
            or (page_items and page_total_count <= 0)
        ):
            raise CommandError(
                f'낙찰 페이지 원본 형식이 올바르지 않아요: {path.name}'
            )
        page_numbers.append(page_number)
        resume_items.extend(page_items)
        if page_total_count < len(resume_items):
            raise CommandError(
                f'낙찰 페이지 전체 건수가 저장 건수보다 작아요: {path.name}'
            )
        page_total_counts.append(page_total_count)
    if page_numbers and page_numbers != list(range(1, page_numbers[-1] + 1)):
        raise CommandError('낙찰 페이지 원본이 중간에 비어 있어 재개할 수 없어요.')

    next_page = page_numbers[-1] + 1 if page_numbers else 1
    try:
        marker_total_count = int(marker.get('total_count', 0))
    except (TypeError, ValueError) as exc:
        raise CommandError('낙찰 페이지 전체 건수가 올바르지 않아요.') from exc
    total_count = max([marker_total_count, *page_total_counts])
    if total_count < 0 or (total_count and total_count < len(resume_items)):
        raise CommandError('낙찰 페이지 전체 건수가 저장 건수보다 작아요.')
    marker.update(
        next_page=next_page,
        saved_items=len(resume_items),
        total_count=total_count,
        updated_at=timezone.localtime().isoformat(),
    )
    write_json_atomic(marker_path, marker)
    return marker_path, page_dir, marker, resume_items, next_page


def load_completed_winning_fetch(raw_path: Path, marker: dict) -> list[dict]:
    try:
        fetched_items = json.loads(raw_path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CommandError('완료된 낙찰 API 원본을 다시 읽을 수 없어요.') from exc
    if not isinstance(fetched_items, list) or not all(
        isinstance(item, dict) for item in fetched_items
    ) or len(fetched_items) != int(marker.get('aggregate_items', -1)):
        raise CommandError('완료된 낙찰 API 원본이 marker와 달라요.')
    return fetched_items


def cleanup_winning_fetch_journal(page_dir: Path) -> None:
    try:
        for path in page_dir.glob('page_*.json'):
            path.unlink(missing_ok=True)
        page_dir.rmdir()
        page_dir.parent.rmdir()
        page_dir.parent.parent.rmdir()
    except OSError:
        pass


def sparse_result_row(row: dict) -> dict:
    """보충 API의 빈 값으로 이미 저장된 공식값을 지우지 않는다."""
    return {
        field: value
        for field, value in row.items()
        if value not in (None, '') or field in RESULT_KEY_FIELDS
    }


def enrichment_checkpoint_path(key: tuple[str, str]) -> Path:
    safe_key = ''.join(
        character
        if character.isalnum() or character in {'-', '_', '.'}
        else '_'
        for character in f'{key[0]}_{key[1] or "blank"}'
    )
    return (
        RAW_WINNING_BIDS_DIR
        / 'enrichment_checkpoints'
        / f'checkpoint_{safe_key}.json'
    )


def load_enrichment_checkpoint(key: tuple[str, str]) -> dict | None:
    path = enrichment_checkpoint_path(key)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CommandError('낙찰 공고보충 checkpoint를 읽을 수 없어요.') from exc
    if not isinstance(payload, dict) or (
        str(payload.get('bidNtceNo') or ''),
        str(payload.get('bidNtceOrd') or ''),
    ) != key:
        raise CommandError('낙찰 공고보충 checkpoint 형식이 올바르지 않아요.')
    return payload


def license_checkpoint_ready(payload: dict) -> bool:
    status = payload.get('licenseLookupStatus')
    if status == 'pending_persist':
        return True
    if status != 'pending':
        return False
    retry_after = str(payload.get('retryAfter') or '').strip()
    if not retry_after:
        return True
    try:
        retry_at = datetime.fromisoformat(retry_after)
        if timezone.is_naive(retry_at):
            retry_at = timezone.make_aware(retry_at)
    except (TypeError, ValueError):
        raise CommandError(
            '낙찰 공고보충 checkpoint 재시도 시각이 '
            '올바르지 않아요.'
        )
    return retry_at <= timezone.now()


def load_pending_enrichment_checkpoints() -> dict[tuple[str, str], dict]:
    checkpoint_dir = RAW_WINNING_BIDS_DIR / 'enrichment_checkpoints'
    if not checkpoint_dir.exists():
        return {}
    pending: dict[tuple[str, str], dict] = {}
    for path in checkpoint_dir.glob('checkpoint_*.json'):
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CommandError(
                '낙찰 공고보충 checkpoint를 읽을 수 없어요.'
            ) from exc
        if not isinstance(payload, dict):
            raise CommandError(
                '낙찰 공고보충 checkpoint 형식이 '
                '올바르지 않아요.'
            )
        key = (
            str(payload.get('bidNtceNo') or ''),
            str(payload.get('bidNtceOrd') or ''),
        )
        if not key[0] or path != enrichment_checkpoint_path(key):
            raise CommandError(
                '낙찰 공고보충 checkpoint 키가 '
                '올바르지 않아요.'
            )
        if license_checkpoint_ready(payload):
            pending[key] = payload
    return pending


class Command(BaseCommand):
    help = '건설공사 낙찰 결과를 수집하여 BidResult에 적재합니다.'

    def add_arguments(self, parser):
        parser.add_argument('--start-date', help='복구 시작일 YYYY-MM-DD (포함)')
        parser.add_argument('--end-date', help='복구 종료일 YYYY-MM-DD (포함)')
        parser.add_argument('--days', type=int, default=3, help='최근 N일 조회 (기본 3)')
        parser.add_argument('--limit', type=int, default=0, help='최대 수집 건수')
        parser.add_argument('--dry-run', action='store_true', help='DB 적재 없이 검증만')
        parser.add_argument('--no-server-filter', action='store_true', help='서버사이드 필터 비활성화 (디버깅용)')

    def handle(self, *args, **options):
        self._requested_window_deferred = False
        result = self._handle_window(*args, **options)
        if self._requested_window_deferred:
            raise CommandError('이전 checkpoint 범위는 완료했지만 요청 범위는 아직 수집하지 않았어요. 재실행이 필요해요.')
        return result

    def _handle_window(self, *args, **options):
        days = max(options['days'], 1)
        limit = options['limit'] or None
        dry_run = options['dry_run']
        no_server_filter = options['no_server_filter']

        server_filters = resolve_server_filters(no_server_filter, self.stdout)
        industry_keyword = str(
            (server_filters or {}).get('indstrytyNm') or ''
        ).strip()

        now = timezone.localtime()
        start_key, end_key = sync_dates(now, days, options.get('start_date'), options.get('end_date'))
        start_datetime = start_key + '0000'
        end_datetime = end_key + '2359'
        page_size = DEFAULT_PAGE_SIZE

        # dry-run은 운영 복구 marker를 읽지도 쓰지도 않는다.
        incomplete_fetch = (
            None if dry_run else oldest_incomplete_winning_fetch()
        )
        if incomplete_fetch:
            requested_window = (start_datetime, end_datetime)
            start_datetime = str(incomplete_fetch['start_datetime'])
            end_datetime = str(incomplete_fetch['end_datetime'])
            stored_limit = int(incomplete_fetch.get('limit', 0))
            limit = stored_limit or None
            page_size = int(incomplete_fetch['page_size'])
            server_filters = dict(incomplete_fetch['server_filters'])
            industry_keyword = str(
                server_filters.get('indstrytyNm') or ''
            ).strip()
            if requested_window != (start_datetime, end_datetime):
                self._requested_window_deferred = True
                self.stdout.write(
                    '이전 날짜의 미완료 낙찰 수집을 먼저 '
                    f'이어서 처리해요: {start_datetime} ~ {end_datetime}'
                )

        self.stdout.write(f'낙찰결과 수집: {start_datetime} ~ {end_datetime}')

        start_key = start_datetime[:8]
        end_key = end_datetime[:8]
        RAW_WINNING_BIDS_DIR.mkdir(parents=True, exist_ok=True)
        raw_path = RAW_WINNING_BIDS_DIR / f"winning_bids_{start_key}_{end_key}.json"
        fetch_marker_path: Path | None = None
        fetch_page_dir: Path | None = None
        fetch_marker: dict = {}
        partial_items: list[dict] = []
        start_page = 1
        if not dry_run:
            (
                fetch_marker_path,
                fetch_page_dir,
                fetch_marker,
                partial_items,
                start_page,
            ) = load_winning_fetch_journal(
                start_datetime=start_datetime,
                end_datetime=end_datetime,
                limit=limit,
                page_size=page_size,
                server_filters=server_filters,
            )
        if fetch_marker.get('fetched_complete'):
            self.stdout.write(
                f'  API 완료 원본 '
                f'{fetch_marker.get("aggregate_items", 0):,}건 DB 반영 재개'
            )
        elif start_page > 1:
            self.stdout.write(
                f'  저장된 {len(partial_items):,}건 '
                f'다음 page {start_page}부터 재개'
            )

        def journal_winning_page(
            page_no: int,
            page_items: list[dict],
            fetched_count: int,
            total_count: int,
        ) -> None:
            if fetch_page_dir is None or fetch_marker_path is None:
                return
            page_path = fetch_page_dir / f'page_{page_no:06d}.json'
            write_json_atomic(
                page_path,
                {
                    'version': WINNING_FETCH_JOURNAL_VERSION,
                    'page_no': page_no,
                    'total_count': total_count,
                    'items': page_items,
                },
            )
            partial_items.extend(page_items)
            fetch_marker.update(
                next_page=page_no + 1,
                saved_items=fetched_count,
                total_count=total_count,
                updated_at=timezone.localtime().isoformat(),
            )
            write_json_atomic(fetch_marker_path, fetch_marker)

        fetch_error: Exception | None = None
        if fetch_marker.get('fetched_complete'):
            result_items = load_completed_winning_fetch(
                raw_path,
                fetch_marker,
            )
        else:
            try:
                result_items = fetch_construction_successful_bids(
                    start_datetime=start_datetime,
                    end_datetime=end_datetime,
                    limit=limit,
                    server_filters=server_filters,
                    callback=lambda page_no, fetched, total: self.stdout.write(
                        f'  낙찰 page {page_no}: {fetched}/{total}'
                    ),
                    page_callback=(
                        None if dry_run else journal_winning_page
                    ),
                    page_size=page_size,
                    start_page=start_page,
                    initial_items=partial_items,
                    initial_total_count=int(
                        fetch_marker.get('total_count', 0)
                    ),
                )
            except Exception as exc:
                fetch_error = exc
                result_items = list(partial_items)
                if not dry_run and fetch_marker_path is not None:
                    fetch_marker.update(
                        next_page=(
                            start_page
                            if not result_items
                            else fetch_marker['next_page']
                        ),
                        saved_items=len(result_items),
                        failed_at=timezone.localtime().isoformat(),
                        error_type=type(exc).__name__,
                    )
                    try:
                        write_json_atomic(fetch_marker_path, fetch_marker)
                    except Exception:
                        pass

        if fetch_error is None and not dry_run:
            write_json_atomic(raw_path, result_items)
            fetch_marker.update(
                fetched_complete=True,
                aggregate_items=len(result_items),
                fetched_completed_at=timezone.localtime().isoformat(),
            )
            fetch_marker.pop('failed_at', None)
            fetch_marker.pop('error_type', None)
            if fetch_marker_path is None:
                raise CommandError('낙찰 API 완료 marker 경로가 없어요.')
            write_json_atomic(fetch_marker_path, fetch_marker)
            self.stdout.write(f'  JSON 원본 저장: {raw_path}')
        elif fetch_error is None:
            self.stdout.write(
                '  dry-run: 원본과 복구 marker는 저장하지 않아요.'
            )
        else:
            self.stdout.write(
                self.style.WARNING(
                    (
                        f'  API 중단 전 page 원본 '
                        f'{len(result_items):,}건 저장됨'
                        if not dry_run
                        else '  dry-run API 조회가 중단됐어요.'
                    )
                )
            )

        pending_checkpoint_by_key = (
            {} if dry_run else load_pending_enrichment_checkpoints()
        )
        if (
            not result_items
            and not pending_checkpoint_by_key
            and fetch_error is None
        ):
            self.stdout.write('  낙찰 결과 없음')
            if fetch_marker_path is not None:
                fetch_marker_path.unlink(missing_ok=True)
            if fetch_page_dir is not None:
                cleanup_winning_fetch_journal(fetch_page_dir)
            return
        if pending_checkpoint_by_key:
            self.stdout.write(
                f'  이전 면허 보충 미완료 '
                f'{len(pending_checkpoint_by_key)}건 우선 재개'
            )

        # Notice enrichment: DB 우선 조회 → 누락건만 API 보충
        ntce_keys = {
            ntce_key(item) for item in result_items
        } | set(pending_checkpoint_by_key)
        ntce_nos = sorted({k[0] for k in ntce_keys})

        # Step 1: DB에서 BidAnnouncement 조회
        db_notices = BidAnnouncement.objects.filter(
            bid_ntce_no__in=ntce_nos,
        ).values(
            'bid_ntce_no',
            'bid_ntce_ord',
            'presume_price',
            'success_lowest_rate',
            'license_limit_list',
            'service_scope_confirmed',
            'winning_enrichment_checked_at',
        )

        notice_index: dict[tuple[str, str], dict] = {}
        for row in db_notices:
            key = (row['bid_ntce_no'], row['bid_ntce_ord'])
            notice_index[key] = {
                'presmptPrce': row['presume_price'],
                'sucsfbidLwltRate': row['success_lowest_rate'],
                '_license_limit_text': row['license_limit_list'],
                '_service_scope_confirmed': row[
                    'service_scope_confirmed'
                ],
                '_enrichment_checked_at': row['winning_enrichment_checked_at'],
            }
        # 낙찰하한율은 적격심사 공고에서만 필수 보충 대상이다.
        # 수의시담 같은 건은 공식값이 영구히 비어 있을 수 있어
        # NULL만 보고 매일 다시 조회하면 동일 API를 반복 호출하게 된다.
        eligible_floor_keys = set(
            BidContract.objects.filter(
                bid_ntce_no__in=ntce_nos,
                contract_no='NOTICE',
                win_method__icontains='적격',
            ).values_list('bid_ntce_no', 'bid_ntce_ord')
        )

        # 공고 보충 API가 예산 소진/429로 끝나더라도 이미 받은
        # 낙찰결과는 잃지 않게 DB 문맥만으로 먼저 저장한다.
        initial_result_rows = []
        for item in result_items:
            row = map_successful_bid_to_result(
                item,
                notice_index.get(ntce_key(item)),
            )
            initial_result_rows.append(sparse_result_row(row))
        created = 0
        updated = 0
        if not dry_run:
            with transaction.atomic():
                created, updated = bulk_upsert(
                    BidResult,
                    initial_result_rows,
                    unique_fields=[
                        'bid_ntce_no', 'bid_ntce_ord', 'company_bizno',
                        'bid_class_no', 'bid_progress_ord',
                    ],
                )

        # Step 2: DB에 없거나 enrichment 값이 덜 채워진 공고만 API로 보충
        # 과거 적재분은 BidAnnouncement 행 자체가 있어도 두 값이 NULL일 수 있다.
        enrichment_fields = ('presmptPrce', 'sucsfbidLwltRate')

        def still_needs_enrichment(key):
            context = notice_index.get(key, {})
            return (
                context.get('presmptPrce') in (None, '')
                or (
                    key in eligible_floor_keys
                    and context.get('sucsfbidLwltRate') in (None, '')
                )
            )

        enrichment_recheck_before = now - timedelta(days=ENRICHMENT_RECHECK_DAYS)
        missing_keys = {
            key
            for key in ntce_keys
            if (
                key not in notice_index
                or notice_index[key].get('presmptPrce') in (None, '')
                or (
                    key in eligible_floor_keys
                    and notice_index[key].get('sucsfbidLwltRate') in (None, '')
                )
            )
            and (
                key not in notice_index
                or notice_index[key].get('_enrichment_checked_at') is None
                or notice_index[key]['_enrichment_checked_at']
                < enrichment_recheck_before
            )
        }
        checkpoint_by_key = dict(pending_checkpoint_by_key)
        if not dry_run:
            for key in ntce_keys - set(checkpoint_by_key):
                checkpoint = load_enrichment_checkpoint(key)
                if checkpoint is not None:
                    checkpoint_by_key[key] = checkpoint
        pending_license_keys = {
            key
            for key, checkpoint in checkpoint_by_key.items()
            if license_checkpoint_ready(checkpoint)
        }
        # 일반 공고값은 저장됐는데 면허 API가 429로 끝난 키는
        # 가격/하한율이 이미 채워져도 반드시 이어서 처리한다.
        missing_keys |= pending_license_keys
        if fetch_error is not None:
            # 본체 paged API가 429로 끝났는데 보충 API를 연쇄로
            # 호출하지 않는다. 이미 받은 낙찰행만 DB에 남긴다.
            missing_keys = set()
        enrichment_target_keys = set(missing_keys)
        matched_notice_by_key: dict[tuple[str, str], dict] = {}
        scope_value_by_key: dict[tuple[str, str], bool] = {}
        official_license_evidence_keys: set[tuple[str, str]] = set()
        result_items_by_key: dict[tuple[str, str], list[dict]] = {}
        for result_item in result_items:
            result_items_by_key.setdefault(ntce_key(result_item), []).append(
                result_item
            )

        def enrichment_row_for_key(key: tuple[str, str]) -> dict:
            existing_context = notice_index.setdefault(key, {})
            matched_notice = matched_notice_by_key.get(key)
            if matched_notice:
                mapped_row = map_notice_to_announcement(matched_notice)
                # 기존 stub/부분 행에도 exact가 준 공고명·URL 등을
                # 채우되, 빈 응답으로 정상값을 지우지는 않는다.
                row = {
                    field_name: value
                    for field_name, value in mapped_row.items()
                    if value not in (None, '')
                    or field_name in {'bid_ntce_no', 'bid_ntce_ord'}
                }
            else:
                row = {
                    'bid_ntce_no': key[0],
                    'bid_ntce_ord': key[1],
                }
            if existing_context.get('presmptPrce') not in (None, ''):
                row['presume_price'] = existing_context['presmptPrce']
            if existing_context.get('sucsfbidLwltRate') not in (None, ''):
                row['success_lowest_rate'] = existing_context[
                    'sucsfbidLwltRate'
                ]
            if existing_context.get('_license_limit_text'):
                row['license_limit_list'] = existing_context[
                    '_license_limit_text'
                ]
            if key in scope_value_by_key:
                row['service_scope_confirmed'] = scope_value_by_key[key]
            row['winning_enrichment_checked_at'] = now
            return row

        def persist_enrichment_key(key: tuple[str, str]) -> None:
            if dry_run:
                return
            result_rows_for_key = [
                sparse_result_row(
                    map_successful_bid_to_result(
                        item,
                        notice_index.get(key),
                    )
                )
                for item in result_items_by_key.get(key, [])
            ]
            with transaction.atomic():
                bulk_upsert(
                    BidAnnouncement,
                    [enrichment_row_for_key(key)],
                    unique_fields=['bid_ntce_no', 'bid_ntce_ord'],
                )
                if result_rows_for_key:
                    bulk_upsert(
                        BidResult,
                        result_rows_for_key,
                        unique_fields=[
                            'bid_ntce_no', 'bid_ntce_ord', 'company_bizno',
                            'bid_class_no', 'bid_progress_ord',
                        ],
                    )
                license_text = str(
                    notice_index.get(key, {}).get('_license_limit_text') or ''
                ).strip()
                if license_text:
                    contract_qs = BidContract.objects.filter(
                        bid_ntce_no=key[0],
                        bid_ntce_ord=key[1],
                    )
                    if key in official_license_evidence_keys:
                        # 전용 면허 API가 준 값은 범용 계약/일반
                        # 공고의 예전 문구보다 우선한다. 기존값에
                        # 덧붙이면 rejected인데도 건축 키워드가 남아
                        # UI에 노출될 수 있으니 전용 evidence로 교체한다.
                        contract_qs.update(
                            license_limit_list=license_text,
                        )
                    else:
                        contract_qs.filter(
                            license_limit_list='',
                        ).update(license_limit_list=license_text)
        if missing_keys:
            self.stdout.write(
                f'  notice enrichment: DB {len(notice_index)}건, '
                f'공고번호 보충 {len(missing_keys)}건'
            )
            api_notice_items = []
            # 최근 3일 공고 전체(6~20 page)를 다시 읽지 않고, 낙찰결과에
            # 실제로 필요한 소수 키만 정확 조회한다.
            for key in sorted(enrichment_target_keys):
                checkpoint_payload = checkpoint_by_key.get(key)
                resume_license_status = (
                    checkpoint_payload.get('licenseLookupStatus')
                    if checkpoint_payload
                    else ''
                )
                existing_license_checked_at = str(
                    (checkpoint_payload or {}).get('licenseCheckedAt')
                    or (checkpoint_payload or {}).get('checkedAt')
                    or ''
                )
                resume_license = bool(
                    checkpoint_payload
                    and license_checkpoint_ready(checkpoint_payload)
                )
                if resume_license:
                    exact_items = checkpoint_payload.get('noticeItems', [])
                    if not isinstance(exact_items, list):
                        raise CommandError(
                            '낙찰 공고보충 checkpoint 응답이 '
                            '올바르지 않아요.'
                        )
                else:
                    try:
                        exact_items = fetch_construction_notices_by_no(*key)
                    finally:
                        time.sleep(REQUEST_DELAY)
                matched_items = [item for item in exact_items if ntce_key(item) == key]
                context = notice_index.setdefault(key, {})
                general_license_text = ''
                if matched_items:
                    api_notice_items.extend(matched_items)
                    matched_notice_by_key[key] = matched_items[-1]
                    for item in matched_items:
                        for field_name in enrichment_fields:
                            if (
                                context.get(field_name) in (None, '')
                                and item.get(field_name) not in (None, '')
                            ):
                                context[field_name] = item[field_name]
                    general_license_text = str(
                        map_notice_to_announcement(
                            matched_items[-1]
                        ).get('license_limit_list')
                        or ''
                    ).strip()

                checkpoint_path = enrichment_checkpoint_path(key)
                checkpoint_payload = dict(checkpoint_payload or {})
                if (
                    resume_license_status in {
                        'pending_persist',
                        'matched',
                        'rejected',
                    }
                    and existing_license_checked_at
                ):
                    checkpoint_payload['licenseCheckedAt'] = (
                        existing_license_checked_at
                    )
                checkpoint_payload.update(
                    bidNtceNo=key[0],
                    bidNtceOrd=key[1],
                    checkedAt=now.isoformat(),
                    noticeItems=exact_items,
                    items=matched_items,
                )

                matched_notice = matched_notice_by_key.get(key)
                needs_license_lookup = False
                terminal_license_unavailable = (
                    resume_license_status == 'unavailable'
                )
                terminal_official_status = (
                    resume_license_status
                    if resume_license_status in {'matched', 'rejected'}
                    else ''
                )
                if matched_notice and industry_keyword:
                    license_text = general_license_text
                    if not is_eligible_notice_for_service(matched_notice):
                        scope_value_by_key[key] = False
                    elif (
                        license_text
                        and industry_text_matches_service(
                            license_text,
                            industry_keyword,
                        )
                    ):
                        scope_value_by_key[key] = True
                    else:
                        needs_license_lookup = not terminal_license_unavailable
                    # 전용 API 응답을 이미 받았거나 재시도 중인
                    # checkpoint는 일반 공고 문구가 맞더라도 완료한다.
                    # 전용 응답이 더 정확하므로 rejected를 덮어쓰면
                    # 안 된다.
                    if resume_license_status in {
                        'pending',
                        'pending_persist',
                    }:
                        needs_license_lookup = True
                    elif terminal_official_status:
                        stored_license_items = checkpoint_payload.get(
                            'licenseLimitItems'
                        )
                        if not isinstance(stored_license_items, list):
                            raise CommandError(
                                '완료된 낙찰 면허 checkpoint 응답이 '
                                '올바르지 않아요.'
                            )
                        license_evidence_text = (
                            license_limit_text_for_notice(
                                stored_license_items,
                                key[0],
                                key[1],
                            )
                        )
                        if not license_evidence_text:
                            raise CommandError(
                                '완료된 낙찰 면허 checkpoint에 '
                                '공식 근거가 없어요.'
                            )
                        needs_license_lookup = False
                        context['_license_limit_text'] = (
                            license_evidence_text
                        )
                        official_license_evidence_keys.add(key)
                        scope_value_by_key[key] = (
                            terminal_official_status == 'matched'
                        )
                        checkpoint_payload['items'] = [
                            {
                                **item,
                                'mainCnsttyNm': license_evidence_text,
                                '_officialLicenseScope': (
                                    terminal_official_status
                                ),
                            }
                            for item in matched_items
                        ]
                if (
                    general_license_text
                    and not needs_license_lookup
                    and not context.get('_license_limit_text')
                ):
                    context['_license_limit_text'] = general_license_text

                # 면허 API가 429를 줄 수 있으니 일반 공고의 가격/하한율을
                # 먼저 반영한 뒤 두 번째 호출을 한다.
                checkpoint_payload['licenseLookupStatus'] = (
                    'unavailable'
                    if terminal_license_unavailable
                    else terminal_official_status
                    if terminal_official_status
                    else resume_license_status
                    if (
                        needs_license_lookup
                        and resume_license_status == 'pending_persist'
                    )
                    else (
                        'pending'
                        if needs_license_lookup
                        else 'not_needed'
                    )
                )
                if needs_license_lookup:
                    checkpoint_payload['items'] = []
                checkpoint_payload.pop('retryAfter', None)
                if not dry_run:
                    write_json_atomic(checkpoint_path, checkpoint_payload)
                persist_enrichment_key(key)

                if needs_license_lookup:
                    stored_license_items = checkpoint_payload.get(
                        'licenseLimitItems'
                    )
                    if resume_license_status == 'pending_persist' and isinstance(
                        stored_license_items,
                        list,
                    ):
                        license_items = stored_license_items
                    else:
                        try:
                            license_items = fetch_notice_license_limits(*key)
                        finally:
                            time.sleep(REQUEST_DELAY)
                        checkpoint_payload['licenseCheckedAt'] = (
                            timezone.localtime().isoformat()
                        )
                        checkpoint_payload['licenseLimitItems'] = license_items
                        checkpoint_payload[
                            'licenseLookupStatus'
                        ] = 'pending_persist'
                        if not dry_run:
                            write_json_atomic(
                                checkpoint_path,
                                checkpoint_payload,
                            )
                    license_scope = classify_license_limit_scope(
                        license_items,
                        key[0],
                        key[1],
                        industry_keyword,
                    )
                    license_evidence_text = license_limit_text_for_notice(
                        license_items,
                        key[0],
                        key[1],
                    )
                    if license_evidence_text:
                        context['_license_limit_text'] = (
                            license_evidence_text
                        )
                        official_license_evidence_keys.add(key)
                        checkpoint_payload['items'] = [
                            {
                                **item,
                                'mainCnsttyNm': license_evidence_text,
                                '_officialLicenseScope': license_scope,
                            }
                            for item in matched_items
                        ]
                    if license_scope != 'unknown':
                        scope_value_by_key[key] = license_scope == 'matched'
                    persist_enrichment_key(key)
                    if license_scope == 'unknown':
                        try:
                            missing_attempts = int(
                                checkpoint_payload.get(
                                    'licenseMissingAttempts',
                                    0,
                                )
                            ) + 1
                        except (TypeError, ValueError) as exc:
                            raise CommandError(
                                '낙찰 공고보충 checkpoint의 '
                                '면허 빈 응답 횟수가 '
                                '올바르지 않아요.'
                            ) from exc
                        checkpoint_payload[
                            'licenseMissingAttempts'
                        ] = missing_attempts
                        if missing_attempts >= LICENSE_MAX_MISSING_ATTEMPTS:
                            checkpoint_payload[
                                'licenseLookupStatus'
                            ] = 'unavailable'
                            checkpoint_payload.pop('retryAfter', None)
                        else:
                            checkpoint_payload[
                                'licenseLookupStatus'
                            ] = 'pending'
                            checkpoint_payload['retryAfter'] = (
                                now + timedelta(
                                    days=ENRICHMENT_RECHECK_DAYS
                                )
                            ).isoformat()
                    else:
                        checkpoint_payload[
                            'licenseLookupStatus'
                        ] = license_scope
                        checkpoint_payload.pop('retryAfter', None)
                    checkpoint_payload['checkedAt'] = now.isoformat()
                    if not dry_run:
                        write_json_atomic(
                            checkpoint_path,
                            checkpoint_payload,
                        )

            if not dry_run:
                enrichment_path = RAW_WINNING_BIDS_DIR / f"notices_enrichment_{start_key}_{end_key}.json"
                write_json_atomic(enrichment_path, api_notice_items)
                self.stdout.write(f'  JSON 원본 저장: {enrichment_path}')
            unmatched_keys = enrichment_target_keys - set(matched_notice_by_key)
            still_missing_keys = {
                key for key in enrichment_target_keys
                if still_needs_enrichment(key)
            }
            if unmatched_keys or still_missing_keys:
                self.stdout.write(
                    self.style.WARNING(
                        f'  notice enrichment: 정확 조회 후 '
                        f'미조회 {len(unmatched_keys)}건 / '
                        f'공식값 빈 응답 {len(still_missing_keys)}건'
                    )
                )
        else:
            self.stdout.write(f'  notice enrichment: DB에서 전부 조회 ({len(notice_index)}건)')

        # 매핑
        result_rows = [
            sparse_result_row(
                map_successful_bid_to_result(
                    item,
                    notice_index.get(ntce_key(item)),
                )
            )
            for item in result_items
        ]

        # 정상 완주한 경우에는 마지막에 한 번 더 멱등으로 갱신한다.
        # 실제 내구성은 위 루프의 키별 transaction이 보장한다.
        enrichment_rows = [
            enrichment_row_for_key(key)
            for key in enrichment_target_keys
        ]

        self.stdout.write(f'  낙찰결과 {len(result_rows):,}건')

        if fetch_error is not None:
            # page 중간 실패는 성공처럼 보이지 않게 원래 예외를
            # 올린다. 이미 받은 page 원본과 낙찰행은 위에서 저장됐다.
            raise fetch_error

        if dry_run:
            self.stdout.write(self.style.WARNING('dry-run: DB에는 적재하지 않습니다.'))
            if result_rows:
                sample = result_rows[0]
                self.stdout.write(
                    f"  sample: [{sample['bid_ntce_no']}] "
                    f"{sample.get('company_nm', '')} / "
                    f"rate={sample.get('bid_rate', '')}"
                )
            return

        with transaction.atomic():
            if enrichment_rows:
                bulk_upsert(
                    BidAnnouncement,
                    enrichment_rows,
                    unique_fields=['bid_ntce_no', 'bid_ntce_ord'],
                )
                # 처음 저장한 낙찰행 중 보충 대상만 한 번 더 갱신한다.
                # sparse row라 정확 조회가 빈 응답이어도 기존 공식값을
                # NULL로 덮지 않는다.
                enriched_result_rows = [
                    row
                    for item, row in zip(result_items, result_rows)
                    if ntce_key(item) in enrichment_target_keys
                ]
                if enriched_result_rows:
                    bulk_upsert(
                        BidResult,
                        enriched_result_rows,
                        unique_fields=[
                            'bid_ntce_no', 'bid_ntce_ord', 'company_bizno',
                            'bid_class_no', 'bid_progress_ord',
                        ],
                    )

        self.stdout.write(
            self.style.SUCCESS(
                f'  적재 완료 (신규 {created:,} / 갱신 {updated:,})'
            )
        )
        # aggregate 원본을 enrichment/DB까지 모두 반영한
        # 다음에만 marker/page 조각을 정리한다.
        if fetch_marker_path is not None:
            fetch_marker_path.unlink(missing_ok=True)
        if fetch_page_dir is not None:
            cleanup_winning_fetch_journal(fetch_page_dir)
